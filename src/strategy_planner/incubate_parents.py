"""Soft-incubate promising explore docks for forced local SAR.

Scalar elites can stay empty when ``elite_score_threshold`` is stricter than
run-best (e.g. −10.5 vs −9.56). This module promotes explore near-hits that
clear a soft gate (Pareto / dock+QED / near run-best f) into the planner parent
pool and tracks a short TTL so one-shot explores get a few local rounds.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Mapping, Sequence

from strategy_planner.pareto_parents import _pareto_front, _qed_of, _raw_from_objective, _scaffold
from strategy_planner.schemas import EliteMolecule

INCUBATE_STATE_FILE = "incubate_parents.json"
INCUBATE_LABEL_PREFIX = "incubate:"

DEFAULT_DOCK_CEIL = -9.5
DEFAULT_QED_FLOOR = 0.75
DEFAULT_F_MARGIN = 0.5
DEFAULT_MAX_INCUBATE = 4
DEFAULT_RESERVED_LOCAL_SEATS = 3
DEFAULT_TTL_ROUNDS = 3
DEFAULT_QED_PEN_WEIGHT = 10.0
DEFAULT_RSI_HALF_LIFE = 8.0
DEFAULT_RSI_HARD_PATIENCE = 20
# Effort decay: half-life / hard cap on molecules docked (or unique) per Murcko.
DEFAULT_DOCK_HALF_LIFE = 24.0
DEFAULT_DOCK_HARD_CAP = 64

INCUBATE_INSTRUCTION = (
    "f2-qed-pen incubate: deepen THIS explore parent on f = F2 + 10*(1-QED). "
    "Keep the scaffold; tune substituents for stronger raw F2 while holding QED>=0.70."
)
DOCK_POLISH_INSTRUCTION = (
    "f2-qed-pen incubate:dock_polish — strong raw F2 / weaker QED. "
    "Keep the scaffold; raise QED (aza/halo/enum strip grease) without giving back dock."
)
QED_POTENCY_INSTRUCTION = (
    "f2-qed-pen incubate:qed_potency — high QED / mid dock. "
    "Keep the scaffold; deepen raw F2 with small SAR while holding QED."
)
DOCK_POLISH_LABEL = "incubate:dock_polish"
QED_POTENCY_LABEL = "incubate:qed_potency"


def is_incubate_elite(elite: EliteMolecule | Mapping[str, Any] | None) -> bool:
    if elite is None:
        return False
    if isinstance(elite, EliteMolecule):
        label = elite.short_label or ""
        mode = elite.mode
    else:
        label = str(elite.get("short_label") or "")
        mode = elite.get("mode")
    return label.startswith(INCUBATE_LABEL_PREFIX) or (
        isinstance(mode, str) and mode == "explore" and label.startswith("incubate")
    )


def lineage_rsi_weight(
    rsi: int | float | None,
    *,
    half_life: float = DEFAULT_RSI_HALF_LIFE,
    hard_patience: int = DEFAULT_RSI_HARD_PATIENCE,
) -> float:
    """Time prior: prioritize lineages that improved recently.

    Weight = exp(-ln2 * RSI / half_life): RSI=0 → 1.0 (full priority),
    RSI=half_life → 0.5, RSI≥hard_patience → 0.0 (dead).
    """
    if rsi is None:
        return 1.0
    try:
        r = max(0.0, float(rsi))
    except (TypeError, ValueError):
        return 1.0
    patience = max(1, int(hard_patience))
    if r >= patience:
        return 0.0
    hl = max(1e-6, float(half_life))
    return float(math.exp(-math.log(2.0) * r / hl))


def lineage_effort_weight(
    n_molecules: int | float | None,
    *,
    half_life: float = DEFAULT_DOCK_HALF_LIFE,
    hard_cap: int = DEFAULT_DOCK_HARD_CAP,
) -> float:
    """Effort prior: prioritize under-sampled lineages (fewer docks/uniques).

    Calendar iterations alone miss "we already sprayed this island hard."
    Weight = exp(-ln2 * n / half_life); n≥hard_cap → 0.
    """
    if half_life is None or float(half_life) <= 0:
        return 1.0
    if n_molecules is None:
        return 1.0
    try:
        n = max(0.0, float(n_molecules))
    except (TypeError, ValueError):
        return 1.0
    cap = max(1, int(hard_cap))
    if n >= cap:
        return 0.0
    hl = max(1e-6, float(half_life))
    return float(math.exp(-math.log(2.0) * n / hl))


def lineage_decay_weight(
    rsi: int | float | None,
    n_molecules: int | float | None = 0,
    *,
    rsi_half_life: float = DEFAULT_RSI_HALF_LIFE,
    rsi_hard_patience: int = DEFAULT_RSI_HARD_PATIENCE,
    dock_half_life: float | None = DEFAULT_DOCK_HALF_LIFE,
    dock_hard_cap: int = DEFAULT_DOCK_HARD_CAP,
) -> float:
    """Hybrid seat/parent prior: recent improve AND not over-sampled.

    ``weight = RSI_weight × effort_weight``. Pure RSI lets a lineage that
    ticked once keep seats after dozens of docks; pure effort ignores a
    brand-new near-hit that has been quiet for a few rounds. Product fixes both.
    """
    w_t = lineage_rsi_weight(
        rsi, half_life=rsi_half_life, hard_patience=rsi_hard_patience
    )
    if dock_half_life is None or float(dock_half_life) <= 0:
        return w_t
    w_e = lineage_effort_weight(
        n_molecules, half_life=float(dock_half_life), hard_cap=dock_hard_cap
    )
    return float(w_t * w_e)


def murcko_lineage_stats_lookup(
    lineage_summary: Mapping[str, Any] | None,
    *,
    effort_metric: str = "n_docked",
) -> dict[str, dict[str, int]]:
    """Murcko → {rsi, n_effort} from lineage_summary rows.

    ``effort_metric``: ``n_docked`` (evaluations spent) or ``n_unique``
    (distinct molecules produced). Prefer n_docked for budget-aware decay.
    """
    out: dict[str, dict[str, int]] = {}
    if not isinstance(lineage_summary, Mapping):
        return out
    metric = str(effort_metric or "n_docked").strip().lower()
    if metric not in {"n_docked", "n_unique"}:
        metric = "n_docked"
    for row in lineage_summary.get("lineages") or []:
        if not isinstance(row, Mapping):
            continue
        murcko = row.get("murcko")
        if not isinstance(murcko, str) or not murcko:
            continue
        try:
            rsi = int(row.get("rounds_since_lineage_improve") or 0)
        except (TypeError, ValueError):
            rsi = 0
        try:
            n_effort = int(row.get(metric) or 0)
        except (TypeError, ValueError):
            n_effort = 0
        out[murcko] = {"rsi": rsi, "n_effort": n_effort}
    return out


def murcko_rsi_lookup(lineage_summary: Mapping[str, Any] | None) -> dict[str, int]:
    """Backward-compatible Murcko → RSI map."""
    return {
        murcko: int(stats["rsi"])
        for murcko, stats in murcko_lineage_stats_lookup(lineage_summary).items()
    }


def _row_from_ranking(
    entry: Mapping[str, Any],
    *,
    weight: float,
) -> dict[str, Any] | None:
    smiles = entry.get("smiles")
    cid = entry.get("candidate_id")
    score = entry.get("score")
    if not isinstance(smiles, str) or not smiles or not isinstance(cid, str):
        return None
    try:
        objective = float(score)
    except (TypeError, ValueError):
        return None
    qed = entry.get("qed")
    try:
        q = float(qed) if qed is not None else None
    except (TypeError, ValueError):
        q = None
    if q is None:
        q = _qed_of(smiles)
    if q is None:
        return None
    raw = entry.get("raw_docking_score")
    if raw is None:
        raw = entry.get("docking_score")
    try:
        raw_f = float(raw) if raw is not None else None
    except (TypeError, ValueError):
        raw_f = None
    if raw_f is None:
        raw_f = _raw_from_objective(objective, q, weight=weight)
    mode = entry.get("mode")
    return {
        "seed_id": cid,
        "smiles": smiles,
        "objective": objective,
        "raw_f2": float(raw_f),
        "qed": float(q),
        "mode": str(mode) if mode else "?",
        "scaffold": _scaffold(smiles),
    }


def _passes_soft_gate(
    row: Mapping[str, Any],
    *,
    on_pareto: bool,
    run_best: float | None,
    dock_ceil: float,
    qed_floor: float,
    f_margin: float,
    anti_grease_qed: float = 0.55,
) -> bool:
    raw = float(row["raw_f2"])
    qed = float(row["qed"])
    objective = float(row["objective"])
    near_best = (
        run_best is not None and objective <= float(run_best) + float(f_margin)
    )
    strong_dock_qed = raw <= float(dock_ceil) and qed >= float(qed_floor)
    # Track A: potent but greasy-ish — still incubate for QED polish.
    dock_polish = (
        raw <= float(dock_ceil) and qed >= float(anti_grease_qed) and qed < float(qed_floor)
    )
    # Track B: high-QED mid-dock potency work (dock a bit weaker than ceil).
    qed_potency = qed >= float(qed_floor) and raw <= float(dock_ceil) + 1.5
    # Pareto alone is not enough (high-QED / weak-dock points are non-dominated);
    # require a real dock or near-best f signal as well.
    if on_pareto and (
        strong_dock_qed or near_best or raw <= float(dock_ceil) or dock_polish
    ):
        return True
    if strong_dock_qed or dock_polish or qed_potency:
        return True
    if near_best and qed >= float(anti_grease_qed):
        return True
    return False


def _track_for_row(
    row: Mapping[str, Any],
    *,
    dock_ceil: float,
    qed_floor: float,
) -> str:
    """Split incubates into dock_polish vs qed_potency tracks."""
    raw = float(row["raw_f2"])
    qed = float(row["qed"])
    # Strong dock but QED not yet elite → polish druglikeness.
    if raw <= float(dock_ceil) and qed < float(qed_floor) + 0.10:
        return DOCK_POLISH_LABEL
    # High QED with usable dock → deepen potency.
    if qed >= float(qed_floor):
        return QED_POTENCY_LABEL
    return f"{INCUBATE_LABEL_PREFIX}soft"


def select_incubate_parents(
    ranking: Sequence[Mapping[str, Any]] | None,
    *,
    run_best: float | None,
    weight: float = DEFAULT_QED_PEN_WEIGHT,
    dock_ceil: float = DEFAULT_DOCK_CEIL,
    qed_floor: float = DEFAULT_QED_FLOOR,
    f_margin: float = DEFAULT_F_MARGIN,
    max_parents: int = DEFAULT_MAX_INCUBATE,
    explore_only: bool = True,
) -> list[EliteMolecule]:
    """Soft-promote explore docks on two tracks: dock_polish + qed_potency."""
    if max_parents < 1 or not ranking:
        return []
    rows: list[dict[str, Any]] = []
    for entry in ranking:
        if not isinstance(entry, Mapping):
            continue
        row = _row_from_ranking(entry, weight=weight)
        if row is None:
            continue
        if explore_only and row["mode"] != "explore":
            continue
        rows.append(row)
    if not rows:
        return []

    front_ids = {id(r) for r in _pareto_front(rows)}
    gated = [
        r
        for r in rows
        if _passes_soft_gate(
            r,
            on_pareto=id(r) in front_ids,
            run_best=run_best,
            dock_ceil=dock_ceil,
            qed_floor=qed_floor,
            f_margin=f_margin,
        )
    ]
    if not gated:
        return []

    # Reserve roughly half the seats per track (at least 1 when max>=2).
    n_dock_track = max(1, max_parents // 2) if max_parents >= 2 else max_parents
    n_qed_track = max(1, max_parents - n_dock_track)

    def _pick(track: str, limit: int, used: set[str], used_scaf: set[str]) -> list[EliteMolecule]:
        pool = [
            r
            for r in gated
            if _track_for_row(r, dock_ceil=dock_ceil, qed_floor=qed_floor) == track
        ]
        if track == DOCK_POLISH_LABEL:
            pool.sort(key=lambda r: (r["raw_f2"], -r["qed"], r["seed_id"]))
        else:
            pool.sort(key=lambda r: (r["objective"], -r["qed"], r["raw_f2"], r["seed_id"]))
        out: list[EliteMolecule] = []
        for row in pool:
            if len(out) >= limit:
                break
            if row["smiles"] in used:
                continue
            scaf = row["scaffold"]
            if scaf in used_scaf:
                continue
            used.add(row["smiles"])
            used_scaf.add(scaf)
            out.append(
                EliteMolecule(
                    seed_id=row["seed_id"],
                    smiles=row["smiles"],
                    dock=row["objective"],
                    chemprop=None,
                    mode="explore" if row["mode"] == "explore" else None,
                    short_label=track,
                )
            )
        return out

    used_smiles: set[str] = set()
    used_scaffolds: set[str] = set()
    chosen = _pick(DOCK_POLISH_LABEL, n_dock_track, used_smiles, used_scaffolds)
    chosen.extend(_pick(QED_POTENCY_LABEL, n_qed_track, used_smiles, used_scaffolds))

    # Fill remainder from any gated row (legacy soft/pareto labels).
    if len(chosen) < max_parents:
        gated.sort(key=lambda r: (r["objective"], r["raw_f2"], -r["qed"], r["seed_id"]))
        for row in gated:
            if len(chosen) >= max_parents:
                break
            if row["smiles"] in used_smiles:
                continue
            scaf = row["scaffold"]
            if scaf in used_scaffolds:
                continue
            used_smiles.add(row["smiles"])
            used_scaffolds.add(scaf)
            reason = "pareto" if id(row) in front_ids else "soft"
            track = _track_for_row(row, dock_ceil=dock_ceil, qed_floor=qed_floor)
            label = track if track.startswith(INCUBATE_LABEL_PREFIX) else f"{INCUBATE_LABEL_PREFIX}{reason}"
            chosen.append(
                EliteMolecule(
                    seed_id=row["seed_id"],
                    smiles=row["smiles"],
                    dock=row["objective"],
                    chemprop=None,
                    mode="explore" if row["mode"] == "explore" else None,
                    short_label=label,
                )
            )
    return chosen[:max_parents]


def merge_incubates_into_elites(
    elites: list[EliteMolecule],
    incubates: Sequence[EliteMolecule],
    *,
    max_extra: int = DEFAULT_MAX_INCUBATE,
) -> list[EliteMolecule]:
    """Prepend new incubates; upgrade short_label/mode when SMILES already present."""
    if not incubates:
        return list(elites)
    out = list(elites)
    index_by_smiles = {e.smiles: i for i, e in enumerate(out) if e.smiles}
    added = 0
    for parent in incubates:
        if not parent.smiles:
            continue
        if parent.smiles in index_by_smiles:
            i = index_by_smiles[parent.smiles]
            cur = out[i]
            out[i] = cur.model_copy(
                update={
                    "short_label": parent.short_label or cur.short_label,
                    "mode": parent.mode or cur.mode,
                    "dock": parent.dock if parent.dock is not None else cur.dock,
                }
            )
            continue
        if added >= max_extra:
            continue
        out.insert(0, parent)
        # Refresh indices after prepend.
        index_by_smiles = {e.smiles: i for i, e in enumerate(out) if e.smiles}
        added += 1
    return out


def load_incubate_state(path: Path | None) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {"members": []}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"members": []}
    if not isinstance(payload, dict):
        return {"members": []}
    members = payload.get("members")
    if not isinstance(members, list):
        return {"members": []}
    return {"members": [m for m in members if isinstance(m, dict)]}


def save_incubate_state(path: Path, state: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dict(state), indent=2, sort_keys=True) + "\n", encoding="utf-8")


def update_incubate_state(
    path: Path | None,
    promotions: Sequence[EliteMolecule],
    *,
    round_index: int,
    ttl_rounds: int = DEFAULT_TTL_ROUNDS,
) -> list[EliteMolecule]:
    """Age prior incubates, refresh re-qualified ones, drop past TTL."""
    state = load_incubate_state(path)
    ttl = max(1, int(ttl_rounds))
    by_smiles: dict[str, dict[str, Any]] = {}
    for member in state.get("members") or []:
        smiles = member.get("smiles")
        if isinstance(smiles, str) and smiles:
            by_smiles[smiles] = dict(member)

    promo_smiles = {p.smiles for p in promotions if p.smiles}
    for smiles, member in list(by_smiles.items()):
        if smiles in promo_smiles:
            continue
        age = int(member.get("age_rounds") or 0) + 1
        member["age_rounds"] = age
        member["last_round"] = int(round_index)
        if age >= ttl:
            del by_smiles[smiles]
        else:
            by_smiles[smiles] = member

    for promo in promotions:
        if not promo.smiles:
            continue
        prev = by_smiles.get(promo.smiles) or {}
        by_smiles[promo.smiles] = {
            "seed_id": promo.seed_id,
            "smiles": promo.smiles,
            "dock": promo.dock,
            "short_label": promo.short_label or f"{INCUBATE_LABEL_PREFIX}soft",
            "mode": "explore",
            "age_rounds": 0,
            "first_round": int(prev.get("first_round") or round_index),
            "last_round": int(round_index),
        }

    members = sorted(
        by_smiles.values(),
        key=lambda m: (
            float(m["dock"]) if m.get("dock") is not None else 0.0,
            str(m.get("seed_id") or ""),
        ),
    )
    new_state = {"members": members, "round_index": int(round_index), "ttl_rounds": ttl}
    if path is not None:
        save_incubate_state(path, new_state)

    out: list[EliteMolecule] = []
    for member in members:
        try:
            dock = float(member["dock"]) if member.get("dock") is not None else None
        except (TypeError, ValueError):
            dock = None
        out.append(
            EliteMolecule(
                seed_id=str(member.get("seed_id") or member["smiles"]),
                smiles=str(member["smiles"]),
                dock=dock,
                chemprop=None,
                mode="explore",
                short_label=str(member.get("short_label") or f"{INCUBATE_LABEL_PREFIX}soft"),
            )
        )
    return out
