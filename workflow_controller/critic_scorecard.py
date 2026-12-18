"""Critic-facing scorecard views: full batch or a compact highlight reel."""
from __future__ import annotations

from copy import deepcopy

DEFAULTS = {
    "scorecard": "highlight",
    "worst_k": 3,
    "failed_k": 3,
    "negative_vs_seed_k": 2,
}

_LIMITATION = (
    "Critic scorecard is a highlight reel; omitted mid-pack molecules are "
    "summarized by counts only."
)


def settings(block):
    if block is None:
        block = {}
    if not isinstance(block, dict) or set(block) - set(DEFAULTS):
        raise ValueError("Unknown critic_scorecard settings")
    result = DEFAULTS | block
    if result["scorecard"] not in {"highlight", "full"}:
        raise ValueError("critic_scorecard.scorecard must be highlight or full")
    for key in ("worst_k", "failed_k", "negative_vs_seed_k"):
        if type(result[key]) is not int or not 0 <= result[key] <= 50:
            raise ValueError(f"Invalid critic_scorecard.{key}")
    return result


def _docking(row):
    metrics = row.get("metrics") or {}
    value = metrics.get("docking_score")
    return value if isinstance(value, (int, float)) else None


def _compact(row):
    warnings = list(row.get("warnings") or [])[:2]
    return {
        "row_id": row["row_id"],
        "label": row.get("label"),
        "molecule_id": row.get("molecule_id"),
        "smiles": row.get("smiles"),
        "role": row["role"],
        "evaluation_status": row.get("evaluation_status"),
        "metrics": row.get("metrics") or {},
        "potency_use": row.get("potency_use"),
        "pareto_status": row.get("pareto_status"),
        "dominated_by": row.get("dominated_by") or [],
        "docking_vs_seed": row.get("docking_vs_seed"),
        "pic50_vs_seed": row.get("pic50_vs_seed"),
        "warnings": warnings,
        "review_reason": row.get("review_reason"),
    }


def _pick(rows, limit, key, reverse=False):
    ordered = sorted(rows, key=key, reverse=reverse)
    return ordered[:limit]


def highlight_scorecard(report, config=None):
    """Return a Critic view: Pareto + non-beneficial cases, or the full compacted set."""
    cfg = settings(config)
    molecules = list(report.get("molecules") or [])
    candidates = [r for r in molecules if r.get("role") == "candidate"]
    references = [r for r in molecules if r.get("role") == "seed_reference"]

    if cfg["scorecard"] == "full":
        view_molecules = [_compact(r) for r in references + candidates]
        highlight = {
            "mode": "full",
            "full_candidates": len(candidates),
            "included": len(candidates),
            "omitted": 0,
            "omitted_by_bucket": {"dominated": [], "incomplete": [], "other": []},
            "included_row_ids": [r["row_id"] for r in view_molecules if r["role"] == "candidate"],
        }
        return _finish(report, view_molecules, highlight, cfg)

    selected = {}
    for row in references:
        selected[row["row_id"]] = row
    for row in candidates:
        if row.get("pareto_status") == "on_front":
            selected[row["row_id"]] = row

    dominated_docked = [
        r for r in candidates
        if r.get("evaluation_status") == "complete"
        and r.get("pareto_status") == "dominated"
        and _docking(r) is not None
        and r["row_id"] not in selected
    ]
    for row in dominated_docked:
        selected[row["row_id"]] = row

    complete_rest = [
        r for r in candidates
        if r.get("evaluation_status") == "complete"
        and _docking(r) is not None
        and r["row_id"] not in selected
    ]
    for row in _pick(complete_rest, cfg["worst_k"], key=lambda r: _docking(r)):
        selected[row["row_id"]] = row

    failed = [
        r for r in candidates
        if r.get("evaluation_status") == "incomplete"
        and _docking(r) is None
        and r["row_id"] not in selected
    ]
    for row in failed[: cfg["failed_k"]]:
        selected[row["row_id"]] = row

    negative = [
        r for r in candidates
        if isinstance(r.get("docking_vs_seed"), (int, float))
        and r["docking_vs_seed"] < 0
        and r["row_id"] not in selected
    ]
    for row in _pick(negative, cfg["negative_vs_seed_k"], key=lambda r: r["docking_vs_seed"]):
        selected[row["row_id"]] = row

    included_ids = {r["row_id"] for r in selected.values() if r.get("role") == "candidate"}
    omitted_dominated, omitted_incomplete, omitted_other = [], [], []
    for row in candidates:
        if row["row_id"] in included_ids:
            continue
        if row.get("pareto_status") == "dominated":
            omitted_dominated.append(row["row_id"])
        elif row.get("evaluation_status") == "incomplete":
            omitted_incomplete.append(row["row_id"])
        else:
            omitted_other.append(row["row_id"])

    # Stable order: seed, then on_front, then remaining selected by row_id.
    front_ids = {r["row_id"] for r in candidates if r.get("pareto_status") == "on_front"}
    view_molecules = [_compact(r) for r in references]
    view_molecules.extend(
        _compact(selected[i]) for i in sorted(included_ids) if i in front_ids)
    view_molecules.extend(
        _compact(selected[i]) for i in sorted(included_ids) if i not in front_ids)

    highlight = {
        "mode": "highlight",
        "full_candidates": len(candidates),
        "included": len(included_ids),
        "omitted": len(candidates) - len(included_ids),
        "omitted_by_bucket": {
            "dominated": sorted(omitted_dominated),
            "incomplete": sorted(omitted_incomplete),
            "other": sorted(omitted_other),
        },
        "included_row_ids": [r["row_id"] for r in view_molecules if r["role"] == "candidate"],
        "settings": cfg,
    }
    return _finish(report, view_molecules, highlight, cfg)


def _finish(report, view_molecules, highlight, cfg):
    view = deepcopy({k: v for k, v in report.items() if k not in {
        "molecules", "critic_context", "critic_investigation"}})
    # Keep input_snapshot for context collection / audit checks; API evidence uses molecules only.
    view["molecules"] = view_molecules
    view["highlight"] = highlight
    view["source_evaluation_id"] = report.get("evaluation_id")
    candidates = [r for r in view_molecules if r["role"] == "candidate"]
    view["counts"] = {
        "candidates": len(candidates),
        "complete": sum(r.get("evaluation_status") == "complete" for r in candidates),
        "candidate_shortlist": sum(r.get("pareto_status") == "on_front" for r in candidates),
        "references": sum(r.get("role") == "seed_reference" for r in view_molecules),
        "highlight_omitted": highlight["omitted"],
        "full_candidates": highlight["full_candidates"],
    }
    limitations = list(report.get("limitations") or [])
    if highlight["mode"] == "highlight" and _LIMITATION not in limitations:
        limitations = [_LIMITATION, *limitations]
    view["limitations"] = limitations
    view["critic_scorecard_settings"] = cfg
    return view
