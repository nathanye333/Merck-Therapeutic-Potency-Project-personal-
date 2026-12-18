"""Per-Murcko lineage rollups from successful docks (read-only)."""

from __future__ import annotations

import json
from typing import Any

DEFAULT_SCORE_THRESHOLDS = (-12.5, -13.0)
DEFAULT_TOP_K = 12
DEFAULT_STALL_ROUNDS = 3
DEFAULT_QED_WEIGHT = 10.0
TREND_SEMANTICS = (
    "Trend semantics: improving means best observed in the last completed round "
    "(first observation, tied best, or strict improvement); since_improve counts rounds "
    "since best was last observed, including ties. flat/stalled reflect that interval. "
    "These labels do not establish strict progress or parent-relative improvement. "
    "When score_metric=f2_qed_pen, best_score/n_lineages_le_* use f = dock+w*(1-QED)."
)


def _fingerprinter():
    from docking_selection.fingerprints import Fingerprinter

    return Fingerprinter()


def _scaffold(smiles: str, fingerprinter) -> str:
    try:
        return fingerprinter.scaffold(smiles, generic=True)
    except ValueError:
        return ""


def _qed(smiles: str) -> float | None:
    try:
        from rdkit.Chem import MolFromSmiles, QED

        mol = MolFromSmiles(smiles)
        return float(QED.qed(mol)) if mol is not None else None
    except Exception:
        return None


def _objective_score(
    dock: float,
    smiles: str,
    *,
    objective_kind: str | None,
    qed_weight: float,
) -> float:
    """Map raw dock → campaign scalar. Identity unless f2_qed_pen."""
    kind = (objective_kind or "docking").strip().lower()
    if kind in {"f2_qed_pen", "qed_pen"}:
        q = _qed(smiles)
        if q is None:
            return float(dock)
        return float(dock) + float(qed_weight) * (1.0 - float(q))
    return float(dock)


def _successful_docks(store: Any, *, before_round: int) -> list[dict[str, Any]]:
    """Collect completed dock attempts with scores before ``before_round``."""
    if type(before_round) is not int or before_round < 1:
        raise ValueError("before_round must be a positive integer")
    rows = store.db.execute(
        "SELECT round_id, payload FROM attempts "
        "WHERE status='completed' AND round_id < ? ORDER BY rowid",
        (before_round,),
    ).fetchall()
    docks: list[dict[str, Any]] = []
    for row in rows:
        payload = json.loads(row["payload"])
        if not isinstance(payload, dict):
            continue
        measurement = payload.get("measurement")
        if not isinstance(measurement, dict):
            continue
        score = measurement.get("score")
        if type(score) not in (int, float):
            continue
        # Prefer stored raw Vina when measurement was already transformed.
        raw = measurement.get("raw_docking_score")
        if type(raw) in (int, float):
            dock = float(raw)
        else:
            dock = float(score)
        smiles = payload.get("canonical_smiles")
        if not isinstance(smiles, str) or not smiles:
            continue
        docks.append(
            {
                "round_id": int(row["round_id"]),
                "smiles": smiles,
                "dock": dock,
                "candidate_id": payload.get("candidate_id"),
            }
        )
    return docks


def lineage_summary(
    store: Any,
    *,
    before_round: int,
    score_thresholds: tuple[float, ...] = DEFAULT_SCORE_THRESHOLDS,
    top_k: int = DEFAULT_TOP_K,
    stall_rounds: int = DEFAULT_STALL_ROUNDS,
    fingerprinter=None,
    objective_kind: str | None = None,
    qed_weight: float = DEFAULT_QED_WEIGHT,
) -> dict[str, Any]:
    """Roll up successful docks by generic Murcko scaffold.

    Returns run-level counts plus up to ``top_k`` lineage rows sorted by the
    campaign objective (minimize). When ``objective_kind='f2_qed_pen'``,
    ``best_score`` / ``n_lineages_le_*`` / improve tracking use
    f = dock + weight*(1-QED); ``best_dock`` remains raw Vina for diagnostics.
    """
    if type(top_k) is not int or top_k < 1:
        raise ValueError("top_k must be a positive integer")
    if type(stall_rounds) is not int or stall_rounds < 1:
        raise ValueError("stall_rounds must be a positive integer")
    thresholds = tuple(float(t) for t in score_thresholds)
    kind = (objective_kind or "docking").strip().lower() or "docking"
    use_f = kind in {"f2_qed_pen", "qed_pen"}
    docks = _successful_docks(store, before_round=before_round)
    fp = fingerprinter or _fingerprinter()
    total_docks = len(docks)

    by_scaf: dict[str, dict[str, Any]] = {}
    for dock in docks:
        scaf = _scaffold(dock["smiles"], fp)
        if not scaf:
            continue
        obj = _objective_score(
            dock["dock"],
            dock["smiles"],
            objective_kind=kind,
            qed_weight=qed_weight,
        )
        entry = by_scaf.get(scaf)
        if entry is None:
            entry = {
                "murcko": scaf,
                "best_dock": dock["dock"],
                "best_score": obj,
                "best_smiles": dock["smiles"],
                "best_obj_smiles": dock["smiles"],
                "n_docked": 0,
                "unique_smiles": set(),
                "first_round": dock["round_id"],
                "last_improved_round": dock["round_id"],
            }
            by_scaf[scaf] = entry
        entry["n_docked"] += 1
        entry["unique_smiles"].add(dock["smiles"])
        entry["first_round"] = min(entry["first_round"], dock["round_id"])
        # Always track raw best dock for diagnostics.
        if dock["dock"] < entry["best_dock"]:
            entry["best_dock"] = dock["dock"]
            entry["best_smiles"] = dock["smiles"]
        # Improve / trend tracking uses the campaign objective.
        if obj < entry["best_score"]:
            entry["best_score"] = obj
            entry["best_obj_smiles"] = dock["smiles"]
            entry["last_improved_round"] = dock["round_id"]
        elif obj == entry["best_score"]:
            entry["last_improved_round"] = max(
                entry["last_improved_round"], dock["round_id"]
            )

    last_completed = before_round - 1
    lineages: list[dict[str, Any]] = []
    for entry in by_scaf.values():
        rounds_since = max(0, last_completed - int(entry["last_improved_round"]))
        if rounds_since == 0:
            trend = "improving"
        elif rounds_since >= stall_rounds:
            trend = "stalled"
        else:
            trend = "flat"
        n_docked = int(entry["n_docked"])
        best_score = float(entry["best_score"])
        row = {
            "murcko": entry["murcko"],
            "best_dock": float(entry["best_dock"]),
            "best_score": best_score,
            "best_smiles": entry["best_obj_smiles"] if use_f else entry["best_smiles"],
            "n_docked": n_docked,
            "n_unique": len(entry["unique_smiles"]),
            "first_round": int(entry["first_round"]),
            "last_improved_round": int(entry["last_improved_round"]),
            "rounds_since_lineage_improve": rounds_since,
            "fraction_of_all_docks": (
                (n_docked / total_docks) if total_docks else 0.0
            ),
            "trend": trend,
        }
        if use_f:
            row["best_f"] = best_score
        lineages.append(row)

    # Sort / count on campaign objective (best_score).
    lineages.sort(key=lambda row: (row["best_score"], -row["n_docked"]))
    top = lineages[:top_k]

    n_le: dict[str, int] = {}
    for thr in thresholds:
        key = f"n_lineages_le_{abs(thr):g}".replace(".", "_")
        # Prefer stable keys for common thresholds.
        if thr == -12.5:
            key = "n_lineages_le_12_5"
        elif thr == -13.0:
            key = "n_lineages_le_13"
        n_le[key] = sum(1 for row in lineages if row["best_score"] <= thr)

    leader = top[0] if top else None
    leader_fraction = float(leader["fraction_of_all_docks"]) if leader else 0.0
    best_score = float(leader["best_score"]) if leader else None
    # Keep best_dock key as the campaign-best for strategist compatibility; also
    # expose best_raw_dock when objective-transformed.
    best_raw = float(leader["best_dock"]) if leader else None

    return {
        "before_round": before_round,
        "n_successful_docks": total_docks,
        "n_lineages": len(lineages),
        **n_le,
        "leader_murcko": leader["murcko"] if leader else None,
        "leader_dock_fraction": leader_fraction,
        "best_dock": best_score,
        "best_score": best_score,
        "best_raw_dock": best_raw if use_f else best_score,
        "score_metric": "f2_qed_pen" if use_f else "docking",
        "score_thresholds": list(thresholds),
        "lineages": top,
    }


def compact_lineage_block(summary: dict[str, Any], *, max_lineages: int = 8, full_ids: bool = False) -> str:
    """Short text block for planner prompts / trajectory notes (no SMILES flood)."""
    metric = summary.get("score_metric") or "docking"
    best_label = "best_f" if metric == "f2_qed_pen" else "best_dock"
    lines = [
        (
            f"Lineage rollup (before_round={summary.get('before_round')} "
            f"score_metric={metric}): "
            f"n_lineages={summary.get('n_lineages')} "
            f"le_-12.5={summary.get('n_lineages_le_12_5')} "
            f"le_-13={summary.get('n_lineages_le_13')} "
            f"leader_frac={summary.get('leader_dock_fraction')} "
            f"{best_label}={summary.get('best_score', summary.get('best_dock'))}"
        )
    ]
    lines.append(TREND_SEMANTICS)
    for row in (summary.get("lineages") or [])[:max_lineages]:
        murcko = str(row.get("murcko") or "")
        if full_ids and len(murcko) > 256:
            lines.append("  lineage ID unavailable (exceeds 256 characters); do not reference a prefix")
            continue
        if not full_ids:
            murcko = murcko[:48]
        score = row.get("best_score", row.get("best_dock"))
        raw = row.get("best_dock")
        extra = f" raw_dock={raw}" if metric == "f2_qed_pen" and raw is not None else ""
        lines.append(
            f"  murcko={murcko} best={score}{extra} "
            f"n={row.get('n_docked')} unique={row.get('n_unique')} "
            f"frac={row.get('fraction_of_all_docks'):.2f} "
            f"trend={row.get('trend')} "
            f"since_improve={row.get('rounds_since_lineage_improve')}"
        )
    return "\n".join(lines)
