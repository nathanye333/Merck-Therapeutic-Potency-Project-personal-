"""Campaign scoring: top-5% docking mean + diversity gate."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from docking_selection.fingerprints import goodness

DEFAULT_TOP_FRACTION = 0.05
DEFAULT_DIVERSITY_FACTOR = 0.85
DEFAULT_MIN_SCAFFOLDS = 1
DEFAULT_MIN_INTERNAL_DIVERSITY = 0.0


def top5pct_mean(
    scores: Sequence[float],
    *,
    direction: str = "minimize",
    fraction: float = DEFAULT_TOP_FRACTION,
) -> float | None:
    """Mean of the best ``fraction`` of scores (at least one), or None if empty."""
    values = [float(s) for s in scores if s is not None]
    if not values:
        return None
    ranked = sorted(values, key=lambda s: goodness(s, direction), reverse=True)
    n = max(1, int(len(ranked) * fraction + 1e-12))
    top = ranked[:n]
    return sum(top) / len(top)


def _read_ranking_scores(path: Path) -> list[float]:
    scores: list[float] = []
    with path.open(newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            raw = row.get("score")
            if raw is None or raw == "":
                continue
            try:
                scores.append(float(raw))
            except (TypeError, ValueError):
                continue
    return scores


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def collect_docked_scores(run_dir: Path) -> list[float]:
    """All docking scores from ``round_*/docking_ranking.csv`` under ``run_dir``.

    For f2_qed_pen runs the ranking ``score`` column is already the objective
    ``f = F2 + 10*(1-QED)`` (see ``OptimizationMetric.transform_records``), not
    raw Vina. ``campaign_score_from_run`` exposes that as ``top5pct_mean_f``.
    """
    scores: list[float] = []
    for ranking in sorted(run_dir.glob("round_*/docking_ranking.csv")):
        scores.extend(_read_ranking_scores(ranking))
    return scores


def _final_round_diversity(run_dir: Path) -> dict[str, Any]:
    round_dirs = sorted(run_dir.glob("round_*"))
    for directory in reversed(round_dirs):
        metrics = _load_json(directory / "round_metrics.json")
        if not metrics:
            continue
        diversity = metrics.get("diversity")
        if isinstance(diversity, dict):
            return {
                "n_scaffolds": diversity.get("n_scaffolds"),
                "internal_diversity": diversity.get("internal_diversity"),
                "mean_nearest_neighbor_similarity": diversity.get(
                    "mean_nearest_neighbor_similarity"
                ),
                "scaffold_entropy": diversity.get("scaffold_entropy"),
                "source_round": directory.name,
            }
    return {}


def _final_round_extras(run_dir: Path) -> dict[str, Any]:
    extras: dict[str, Any] = {
        "best_dock_in_run": None,
        "score_display": None,
        "novelty": {},
        "success_rate_of_docked": None,
        "n_success": None,
    }
    round_dirs = sorted(run_dir.glob("round_*"))
    for directory in reversed(round_dirs):
        metrics = _load_json(directory / "round_metrics.json")
        if not metrics:
            continue
        if extras["score_display"] is None and metrics.get("score_display"):
            extras["score_display"] = metrics.get("score_display")
        if extras["best_dock_in_run"] is None:
            # Prefer objective (f) when the run used f2_qed_pen; raw Vina otherwise.
            if metrics.get("score_display") == "f2_qed_pen":
                extras["best_dock_in_run"] = metrics.get("best_objective_in_run")
                if extras["best_dock_in_run"] is None:
                    extras["best_dock_in_run"] = metrics.get("best_objective_this_round")
            if extras["best_dock_in_run"] is None:
                extras["best_dock_in_run"] = metrics.get("best_dock_in_run")
        novelty = metrics.get("novelty")
        if isinstance(novelty, dict) and not extras["novelty"]:
            extras["novelty"] = novelty
        potency = metrics.get("potency") or {}
        if extras["success_rate_of_docked"] is None and isinstance(potency, dict):
            extras["success_rate_of_docked"] = potency.get("success_rate_of_docked")
            extras["n_success"] = potency.get("n_success")
        if extras["best_dock_in_run"] is not None:
            break
    return extras


def campaign_score_from_run(
    run_dir: Path | str,
    *,
    direction: str = "minimize",
    top_fraction: float = DEFAULT_TOP_FRACTION,
) -> dict[str, Any]:
    """Aggregate campaign score for a completed multi-round run directory."""
    path = Path(run_dir)
    scores = collect_docked_scores(path)
    mean = top5pct_mean(scores, direction=direction, fraction=top_fraction)
    if not scores:
        best = None
    elif direction == "maximize":
        best = max(scores)
    else:
        best = min(scores)
    diversity = _final_round_diversity(path)
    extras = _final_round_extras(path)
    if extras["best_dock_in_run"] is None:
        extras["best_dock_in_run"] = best
    score_display = extras.get("score_display") or "docking"
    out: dict[str, Any] = {
        "n_docked": len(scores),
        "top_fraction": top_fraction,
        "top5pct_mean": mean,
        "best_dock": best,
        "best_dock_in_run": extras["best_dock_in_run"],
        "score_display": score_display,
        "diversity": diversity,
        "novelty": extras["novelty"],
        "success_rate_of_docked": extras["success_rate_of_docked"],
        "n_success": extras["n_success"],
        "direction": direction,
    }
    # Ranking CSV ``score`` is already campaign units (f for f2_qed_pen).
    if score_display == "f2_qed_pen":
        out["top5pct_mean_f"] = mean
    return out


def passes_diversity_gate(
    baseline: Mapping[str, Any],
    trial: Mapping[str, Any],
    *,
    factor: float = DEFAULT_DIVERSITY_FACTOR,
    min_scaffolds: int = DEFAULT_MIN_SCAFFOLDS,
    min_internal_diversity: float = DEFAULT_MIN_INTERNAL_DIVERSITY,
) -> bool:
    """True when trial diversity does not collapse vs baseline / absolute floors."""
    base_div = baseline.get("diversity") or {}
    trial_div = trial.get("diversity") or {}
    if not isinstance(base_div, Mapping):
        base_div = {}
    if not isinstance(trial_div, Mapping):
        trial_div = {}

    trial_scaffolds = trial_div.get("n_scaffolds")
    base_scaffolds = base_div.get("n_scaffolds")
    if trial_scaffolds is None:
        return False
    try:
        trial_scaffolds_i = int(trial_scaffolds)
    except (TypeError, ValueError):
        return False
    if trial_scaffolds_i < min_scaffolds:
        return False
    if base_scaffolds is not None:
        try:
            floor = max(min_scaffolds, int(float(base_scaffolds) * factor + 1e-12))
        except (TypeError, ValueError):
            floor = min_scaffolds
        if trial_scaffolds_i < floor:
            return False

    trial_idiv = trial_div.get("internal_diversity")
    base_idiv = base_div.get("internal_diversity")
    if trial_idiv is None:
        return False
    try:
        trial_idiv_f = float(trial_idiv)
    except (TypeError, ValueError):
        return False
    if trial_idiv_f < min_internal_diversity:
        return False
    if base_idiv is not None:
        try:
            idiv_floor = max(min_internal_diversity, float(base_idiv) * factor)
        except (TypeError, ValueError):
            idiv_floor = min_internal_diversity
        if trial_idiv_f < idiv_floor:
            return False
    return True


def is_better(
    baseline: Mapping[str, Any],
    trial: Mapping[str, Any],
    *,
    direction: str = "minimize",
    factor: float = DEFAULT_DIVERSITY_FACTOR,
    min_scaffolds: int = DEFAULT_MIN_SCAFFOLDS,
    min_internal_diversity: float = DEFAULT_MIN_INTERNAL_DIVERSITY,
) -> bool:
    """True when trial ``top5pct_mean`` beats baseline and diversity gate passes."""
    base_mean = baseline.get("top5pct_mean")
    trial_mean = trial.get("top5pct_mean")
    if base_mean is None or trial_mean is None:
        return False
    try:
        improved = goodness(float(trial_mean), direction) > goodness(
            float(base_mean), direction
        )
    except (TypeError, ValueError):
        return False
    if not improved:
        return False
    return passes_diversity_gate(
        baseline,
        trial,
        factor=factor,
        min_scaffolds=min_scaffolds,
        min_internal_diversity=min_internal_diversity,
    )
