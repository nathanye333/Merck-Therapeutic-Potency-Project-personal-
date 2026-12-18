"""Molecular edit outcomes and rolling win-rate trends (read-only aggregations)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

OUTCOMES_FILE = "edit_outcomes.jsonl"
TRENDS_FILE = "edit_trends.json"
DEFAULT_WINDOW = 5
DEFAULT_EPS = 0.0  # Direction-normalized parent_improvement: positive means better.
EXPLORE_HIT_SCORE = -12.5
BASELINE_SOURCES = ("docked_in_run", "dockstring_dataset", "unknown")


def baseline_source(value: Any) -> str:
    """Missing/unsupported provenance is unknown, never inferred from the score."""
    return value if isinstance(value, str) and value in BASELINE_SOURCES else "unknown"


def _fingerprinter():
    from docking_selection.fingerprints import Fingerprinter

    return Fingerprinter()


def _scaffold(smiles: str | None, fingerprinter) -> str:
    if not smiles:
        return ""
    try:
        return fingerprinter.scaffold(smiles, generic=True)
    except ValueError:
        return ""


def sim_bucket(similarity: float | None) -> str:
    if similarity is None:
        return "unknown"
    if similarity >= 0.6:
        return "high"
    if similarity >= 0.4:
        return "mid"
    return "low"


def slice_key(*, mode: str | None, same_murcko: bool, bucket: str) -> str:
    mode_s = mode if mode in {"local", "diverse", "explore"} else "unknown"
    if mode_s == "local":
        if same_murcko:
            if bucket == "high":
                return "local_same_murcko_high_sim"
            if bucket == "mid":
                return "local_same_murcko_mid_sim"
            if bucket == "low":
                return "local_same_murcko_low_sim"
            return "local_same_murcko_unknown_sim"
        return "local_new_murcko"
    return "explore_or_reseed"


def outcomes_from_analysis_ranking(
    analysis: dict[str, Any],
    *,
    round_id: int,
    elite_ids: set[str] | None = None,
    eps: float = DEFAULT_EPS,
    fingerprinter=None,
) -> list[dict[str, Any]]:
    """Build edit-outcome rows from docking_analysis ranking entries."""
    ranking = analysis.get("ranking") or []
    if not isinstance(ranking, list):
        return []
    elite_ids = elite_ids or set()
    # Elites block may also list members.
    elites_block = analysis.get("elites") or {}
    if isinstance(elites_block, dict):
        for mem in elites_block.get("members") or []:
            if isinstance(mem, dict) and mem.get("candidate_id"):
                elite_ids.add(str(mem["candidate_id"]))
    fp = fingerprinter or _fingerprinter()
    rows: list[dict[str, Any]] = []
    for entry in ranking:
        if not isinstance(entry, dict):
            continue
        delta = entry.get("parent_improvement")
        if type(delta) not in (int, float):
            continue  # need baselined parent-relative delta
        score = entry.get("score")
        if type(score) not in (int, float):
            continue
        smiles = entry.get("smiles")
        parent_smiles = entry.get("parent_smiles")
        child_scaf = _scaffold(smiles if isinstance(smiles, str) else None, fp)
        parent_scaf = _scaffold(
            parent_smiles if isinstance(parent_smiles, str) else None, fp
        )
        same = bool(child_scaf and parent_scaf and child_scaf == parent_scaf)
        sim = entry.get("parent_similarity")
        sim_f = float(sim) if type(sim) in (int, float) else None
        bucket = sim_bucket(sim_f)
        mode = entry.get("mode")
        cid = entry.get("candidate_id")
        improved = float(delta) > float(eps)
        explore_hit = bool(
            (isinstance(cid, str) and cid in elite_ids)
            or float(score) <= EXPLORE_HIT_SCORE
        )
        rows.append(
            {
                "round_id": int(round_id),
                "candidate_id": cid,
                "parent_id": entry.get("parent_id"),
                "mode": mode if mode in {"local", "diverse", "explore"} else None,
                "score": float(score),
                "parent_improvement": float(delta),
                "baseline_source": baseline_source(entry.get("baseline_source")),
                "baseline_score": entry.get("baseline_score"),
                "improved": improved,
                "same_murcko": same,
                "sim_bucket": bucket,
                "parent_similarity": sim_f,
                "murcko": child_scaf or None,
                "explore_hit": explore_hit,
                "slice": slice_key(mode=mode, same_murcko=same, bucket=bucket),
            }
        )
    return rows


def append_edit_outcomes(path: Path, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")


def load_edit_outcomes(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _empty_slice() -> dict[str, Any]:
    return {"n": 0, "n_improved": 0, "win_rate": None, "mean_delta": None, "n_explore_hit": 0}


def _finalize_slice(acc: dict[str, Any]) -> dict[str, Any]:
    n = int(acc["n"])
    n_imp = int(acc["n_improved"])
    deltas = acc.pop("_deltas", [])
    result = {
        "n": n,
        "n_improved": n_imp,
        "win_rate": (n_imp / n) if n else None,
        "mean_delta": (sum(deltas) / len(deltas)) if deltas else None,
        "n_explore_hit": int(acc.get("n_explore_hit") or 0),
    }

    if "_by_source" in acc:
        result["by_baseline_source"] = {
            source: _finalize_slice(acc["_by_source"].get(source, _empty_slice()))
            for source in BASELINE_SOURCES
        }
    return result


def _accumulate(acc: dict[str, Any], row: dict[str, Any], *, provenance: bool = True) -> None:
    acc["n"] += 1
    acc["n_improved"] += int(bool(row.get("improved")))
    acc["n_explore_hit"] += int(bool(row.get("explore_hit")))
    acc.setdefault("_deltas", []).append(float(row["parent_improvement"]))
    if provenance:
        child = acc.setdefault("_by_source", {}).setdefault(
            baseline_source(row.get("baseline_source")), _empty_slice()
        )
        _accumulate(child, row, provenance=False)


def compute_edit_trends(
    outcomes: list[dict[str, Any]],
    *,
    before_round: int | None = None,
    window: int = DEFAULT_WINDOW,
    top_murckos: int = 8,
) -> dict[str, Any]:
    """Aggregate outcomes over the last ``window`` rounds ending at before_round-1."""
    if type(window) is not int or window < 1:
        raise ValueError("window must be a positive integer")
    filtered = []
    for row in outcomes:
        rid = row.get("round_id")
        if type(rid) is not int:
            continue
        if before_round is not None and rid >= before_round:
            continue
        filtered.append(row)
    if not filtered:
        return {
            "window": window,
            "before_round": before_round,
            "rounds_included": [],
            "slices": {},
            "by_murcko": [],
            "by_baseline_source": {s: _empty_slice() for s in BASELINE_SOURCES},
        }
    max_r = max(r["round_id"] for r in filtered)
    min_r = max(1, max_r - window + 1)
    if before_round is not None:
        max_r = min(max_r, before_round - 1)
        min_r = max(1, max_r - window + 1)
    windowed = [r for r in filtered if min_r <= r["round_id"] <= max_r]

    slices: dict[str, dict[str, Any]] = {}
    murcko_acc: dict[str, dict[str, Any]] = {}
    overall = _empty_slice()
    for row in windowed:
        _accumulate(overall, row)
        key = row.get("slice") or "unknown"
        _accumulate(slices.setdefault(key, _empty_slice()), row)
        murcko = row.get("murcko")
        if isinstance(murcko, str) and murcko:
            macc = murcko_acc.setdefault(murcko, {**_empty_slice(), "murcko": murcko})
            # Preserve the historical by_murcko explore-hit field (always zero).
            _accumulate(macc, {**row, "explore_hit": False})

    finalized = {k: _finalize_slice(v) for k, v in slices.items()}
    by_murcko = sorted(
        (_finalize_slice(v) | {"murcko": v["murcko"]} for v in murcko_acc.values()),
        key=lambda r: (-r["n"], -(r["win_rate"] or 0)),
    )[:top_murckos]

    return {
        "window": window,
        "before_round": before_round,
        "rounds_included": sorted({r["round_id"] for r in windowed}),
        "n_outcomes": len(windowed),
        "by_baseline_source": _finalize_slice(overall)["by_baseline_source"],
        "slices": finalized,
        "by_murcko": by_murcko,
    }


def update_edit_trends_for_round(
    run_dir: Path,
    analysis: dict[str, Any],
    *,
    round_id: int,
    window: int = DEFAULT_WINDOW,
) -> dict[str, Any]:
    """Append this round's outcomes and write rolling trends under the round dir."""
    rows = outcomes_from_analysis_ranking(analysis, round_id=round_id)
    outcomes_path = run_dir / OUTCOMES_FILE
    append_edit_outcomes(outcomes_path, rows)
    all_rows = load_edit_outcomes(outcomes_path)
    trends = compute_edit_trends(
        all_rows, before_round=round_id + 1, window=window
    )
    round_dir = run_dir / f"round_{round_id:03d}"
    round_dir.mkdir(parents=True, exist_ok=True)
    (round_dir / TRENDS_FILE).write_text(
        json.dumps(trends, indent=2) + "\n", encoding="utf-8"
    )
    (run_dir / TRENDS_FILE).write_text(
        json.dumps(trends, indent=2) + "\n", encoding="utf-8"
    )
    return trends


def compact_edit_trends_block(trends: dict[str, Any], *, max_slices: int = 6) -> str:
    slices = trends.get("slices") or {}
    lines = [
        f"Edit trends (window={trends.get('window')}, n={trends.get('n_outcomes')}):"
    ]
    sources = trends.get("by_baseline_source") or {}
    lines.append(
        "Baseline provenance: " + "; ".join(
            f"{source} n={(sources.get(source) or {}).get('n', 0)}"
            for source in BASELINE_SOURCES
        ) if sources else "Baseline provenance: unavailable in this legacy aggregate; treat as unknown."
    )
    lines.append(
        "Win = positive parent-relative delta against the recorded baseline, not an absolute strong hit. "
        "Pooled values are retained for compatibility, not same-protocol edit success rates. "
        "docked_in_run = same-run baseline (protocol consistency must be checked); "
        "dockstring_dataset = external reference (protocol equivalence not established); "
        "unknown = provenance unavailable."
    )
    for key, stats in list(slices.items())[:max_slices]:
        wr = stats.get("win_rate")
        wr_s = f"{wr:.2f}" if isinstance(wr, float) else "n/a"
        lines.append(
            f"  {key}: pooled n={stats.get('n')} win_rate={wr_s} "
            f"mean_delta={stats.get('mean_delta')}"
        )
        by_source = stats.get("by_baseline_source") or {}
        if not by_source:
            lines.append("    baseline provenance unavailable; do not infer same-protocol failures.")
        for source in BASELINE_SOURCES:
            part = by_source.get(source) or {}
            if part.get("n", 0):
                rate = part.get("win_rate")
                rate_s = f"{rate:.2f}" if isinstance(rate, (int, float)) else "n/a"
                lines.append(
                    f"    {source}: n={part['n']} wins={part.get('n_improved')} "
                    f"win_rate={rate_s} mean_delta={part.get('mean_delta')}"
                )
    return "\n".join(lines)
