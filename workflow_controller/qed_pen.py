"""DOCKSTRING F2 QED-pen objective: f = docking + 10*(1 - QED).

Used for display (and optional ranking labels) on runs that optimize the
dockstring de novo F2 task. Lower is better.
"""
from __future__ import annotations

from typing import Any, Mapping

QED_PEN_WEIGHT = 10.0
DISPLAY_SCORE_F2_QED_PEN = "f2_qed_pen"

_MARKERS = (
    "qed-pen",
    "f2_qed_pen",
    "f2 + 10*(1-qed)",
    "f2 + 10*(1−qed)",
    "10*(1-qed)",
    "10*(1−qed)",
    "dockstring f2 qed-pen",
)


def objective_score(docking: float, qed: float, *, weight: float = QED_PEN_WEIGHT) -> float:
    """f = docking + weight*(1 - QED). Minimize."""
    return float(docking) + float(weight) * (1.0 - float(qed))


def is_qed_pen_display(
    *,
    display_score: str | None = None,
    objective: str | None = None,
    objective_prompt: str | None = None,
    settings: Mapping[str, Any] | None = None,
    optimization_metric: Mapping[str, Any] | object | None = None,
) -> bool:
    """True when traces / scorecards should lead with f = F2 + 10*(1-QED)."""
    if settings is not None:
        display_score = display_score if display_score is not None else settings.get("display_score")
        objective = objective if objective is not None else settings.get("objective")
        objective_prompt = (
            objective_prompt if objective_prompt is not None else settings.get("objective_prompt")
        )
        if optimization_metric is None:
            optimization_metric = settings.get("optimization_metric")
    kind = None
    if optimization_metric is not None:
        kind = getattr(optimization_metric, "kind", None)
        if kind is None and isinstance(optimization_metric, Mapping):
            kind = optimization_metric.get("kind")
    if kind == DISPLAY_SCORE_F2_QED_PEN or display_score == DISPLAY_SCORE_F2_QED_PEN:
        return True
    text = f"{objective or ''} {objective_prompt or ''}".lower()
    return any(marker in text for marker in _MARKERS)


def best_objective_row(molecules: list[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Candidate with lowest objective_score among rows that have docking + QED."""
    best = None
    best_f = None
    for row in molecules:
        if row.get("role") == "seed_reference":
            continue
        metrics = row.get("metrics") or {}
        docking = metrics.get("docking_score")
        qed = metrics.get("qed")
        if not isinstance(docking, (int, float)) or not isinstance(qed, (int, float)):
            continue
        if not (0.0 <= float(qed) <= 1.0):
            continue
        f = metrics.get("objective_score")
        if not isinstance(f, (int, float)):
            f = objective_score(float(docking), float(qed))
        if best_f is None or float(f) < best_f:
            best_f = float(f)
            best = {
                "candidate_id": row.get("molecule_id") or row.get("candidate_id"),
                "label": row.get("label"),
                "smiles": row.get("smiles"),
                "docking_score": float(docking),
                "qed": float(qed),
                "objective_score": float(f),
            }
    return best
