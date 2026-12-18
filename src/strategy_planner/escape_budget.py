"""Scaffold-escape budget based on Phase A, RSI, or explicit force rounds."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

DEFAULT_ESCAPE_ALLOCATION: dict[str, float] = {"local": 0.5, "explore": 0.5}
# Keep an explore quality gate during escape so banned/greasy invents do not fill seats.
DEFAULT_ESCAPE_QUALITY: dict[str, float] | None = {"explore": 0.5}
DEFAULT_MIN_EXPLORE_SLOTS = 4
DEFAULT_FORCE_ROUNDS = 5
DEFAULT_PHASE_A_MARGIN = 0.8
DEFAULT_MIN_LINEAGES = 3
# When relative-to-frontier: soft-distance / lineage gates engage only once best
# is within this many units of absolute soft_threshold (minimize).
DEFAULT_FRONTIER_HORIZON = 2.5
STATE_FILENAME = "escape_budget_state.json"


@dataclass(frozen=True)
class EscapeBudgetDecision:
    active: bool
    reason: str | None  # phase_a | rsi | meta_force | inbox_force | None
    mode_allocation: dict[str, float] | None
    mode_quality_top_fraction: dict[str, float] | None
    min_explore_slots: int
    force_rounds_remaining: int
    n_lineages_le_soft: int | None = None
    best_score: float | None = None


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _as_nonneg_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(0, value)


def state_path(run_dir: Path | str | None) -> Path | None:
    if run_dir is None:
        return None
    return Path(run_dir) / STATE_FILENAME


def load_force_rounds(run_dir: Path | str | None) -> int:
    path = state_path(run_dir)
    if path is None or not path.is_file():
        return 0
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return 0
    if not isinstance(raw, dict):
        return 0
    return _as_nonneg_int(raw.get("force_escape_rounds"), 0)


def write_force_rounds(run_dir: Path | str | None, rounds: int) -> None:
    path = state_path(run_dir)
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "force_escape_rounds": max(0, int(rounds)),
    }
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def count_lineages_le(
    elites: list[Mapping[str, Any]] | None,
    *,
    threshold: float,
) -> int:
    """Count distinct Murcko/scaffold ids with score <= threshold (minimize)."""
    if not elites:
        return 0
    seen: set[str] = set()
    for row in elites:
        if not isinstance(row, Mapping):
            continue
        score = _as_float(row.get("objective_score", row.get("score", row.get("dock"))))
        if score is None or score > threshold:
            continue
        key = (
            str(row.get("scaffold") or row.get("scaffold_id") or row.get("inchikey") or "")
            or str(row.get("smiles") or row.get("canonical_smiles") or "")
        )
        if not key:
            continue
        seen.add(key)
    return len(seen)


def soft_gate_active(
    *,
    best_score: float | None,
    soft_threshold: float | None,
    relative_to_frontier: bool = False,
    frontier_horizon: float = DEFAULT_FRONTIER_HORIZON,
) -> bool:
    """Whether absolute soft_threshold should drive escape / far-from-soft.

    When ``relative_to_frontier`` is set, soft-distance and soft-lineage gates
    stay off until the run-best is within ``frontier_horizon`` of absolute soft.
    Early climbs (e.g. best f≈−9.7 vs soft −12.5) then polish/deepen on the
    current frontier; RSI / force still handle sterile plateaus.
    """
    if best_score is None or soft_threshold is None:
        return True
    if not relative_to_frontier:
        return True
    return float(best_score) <= float(soft_threshold) + float(frontier_horizon)


def is_phase_a(
    *,
    best_score: float | None,
    soft_threshold: float | None,
    n_lineages_le_soft: int | None,
    phase_a_margin: float = DEFAULT_PHASE_A_MARGIN,
    min_lineages: int = DEFAULT_MIN_LINEAGES,
    relative_to_frontier: bool = False,
    frontier_horizon: float = DEFAULT_FRONTIER_HORIZON,
) -> bool:
    if not soft_gate_active(
        best_score=best_score,
        soft_threshold=soft_threshold,
        relative_to_frontier=relative_to_frontier,
        frontier_horizon=frontier_horizon,
    ):
        # Frontier still far from absolute soft — do not permanent-escape.
        return False
    if n_lineages_le_soft is not None and n_lineages_le_soft < min_lineages:
        return True
    if best_score is None or soft_threshold is None:
        return False
    # Escape while best is still worse (higher) than soft_threshold + margin.
    return best_score > soft_threshold + phase_a_margin


def resolve_escape_budget(
    planner_settings: Mapping[str, Any] | None,
    *,
    best_score: float | None = None,
    soft_threshold: float | None = None,
    n_lineages_le_soft: int | None = None,
    rounds_since_improvement: int = 0,
    force_rounds: int = 0,
    inbox_force_rounds: int = 0,
    enabled_default: bool = True,
) -> EscapeBudgetDecision:
    """Decide whether escape dock budget is active this round."""
    settings = planner_settings if isinstance(planner_settings, Mapping) else {}
    enabled = bool(settings.get("escape_budget_enabled", enabled_default))
    allocation = settings.get("escape_mode_allocation") or DEFAULT_ESCAPE_ALLOCATION
    if not isinstance(allocation, Mapping) or not allocation:
        allocation = DEFAULT_ESCAPE_ALLOCATION
    alloc = {str(k): float(v) for k, v in allocation.items() if float(v) > 0}
    quality = settings.get("escape_mode_quality_top_fraction", DEFAULT_ESCAPE_QUALITY)
    # None / missing / empty → keep default explore quality gate (do not open floodgates).
    if quality is None or not isinstance(quality, Mapping) or not quality:
        quality = DEFAULT_ESCAPE_QUALITY
    quality_out = (
        None
        if quality is None
        else {str(k): float(v) for k, v in quality.items()}
    )
    min_explore = _as_nonneg_int(
        settings.get("escape_min_explore_slots"), DEFAULT_MIN_EXPLORE_SLOTS
    )
    margin = _as_float(settings.get("escape_phase_a_margin"))
    if margin is None:
        margin = DEFAULT_PHASE_A_MARGIN
    min_lineages = _as_nonneg_int(
        settings.get("escape_min_lineages"), DEFAULT_MIN_LINEAGES
    )
    if soft_threshold is None:
        soft_threshold = _as_float(settings.get("soft_threshold"))
    relative = bool(settings.get("escape_soft_relative_to_frontier", False))
    horizon = _as_float(settings.get("escape_frontier_horizon"))
    if horizon is None:
        horizon = DEFAULT_FRONTIER_HORIZON

    force = max(int(force_rounds), int(inbox_force_rounds), 0)
    # Optional one-shot from settings (controller should move this into state and
    # clear it; kept here so a mid-round patch still works once).
    force = max(force, _as_nonneg_int(settings.get("force_escape_rounds"), 0))

    if force > 0 and enabled:
        reason = "inbox_force" if inbox_force_rounds > 0 else "meta_force"
        return EscapeBudgetDecision(
            active=True,
            reason=reason,
            mode_allocation=dict(alloc),
            mode_quality_top_fraction=quality_out,
            min_explore_slots=min_explore,
            force_rounds_remaining=force,
            n_lineages_le_soft=n_lineages_le_soft,
            best_score=best_score,
        )

    if not enabled:
        return EscapeBudgetDecision(
            active=False,
            reason=None,
            mode_allocation=None,
            mode_quality_top_fraction=None,
            min_explore_slots=min_explore,
            force_rounds_remaining=0,
            n_lineages_le_soft=n_lineages_le_soft,
            best_score=best_score,
        )

    min_rsi = _as_nonneg_int(settings.get("escape_docking_min_rsi"))
    rsi_escape = min_rsi > 0 and rounds_since_improvement >= min_rsi
    if rsi_escape or is_phase_a(
        best_score=best_score,
        soft_threshold=soft_threshold,
        n_lineages_le_soft=n_lineages_le_soft,
        phase_a_margin=margin,
        min_lineages=min_lineages,
        relative_to_frontier=relative,
        frontier_horizon=horizon,
    ):
        return EscapeBudgetDecision(
            active=True,
            reason="rsi" if rsi_escape else "phase_a",
            mode_allocation=dict(alloc),
            mode_quality_top_fraction=quality_out,
            min_explore_slots=min_explore,
            force_rounds_remaining=0,
            n_lineages_le_soft=n_lineages_le_soft,
            best_score=best_score,
        )

    return EscapeBudgetDecision(
        active=False,
        reason=None,
        mode_allocation=None,
        mode_quality_top_fraction=None,
        min_explore_slots=min_explore,
        force_rounds_remaining=0,
        n_lineages_le_soft=n_lineages_le_soft,
        best_score=best_score,
    )


def escape_report_block(decision: EscapeBudgetDecision) -> dict[str, Any]:
    return {
        "escape_budget_active": decision.active,
        "escape_reason": decision.reason,
        "escape_mode_allocation": decision.mode_allocation,
        "escape_mode_quality_top_fraction": decision.mode_quality_top_fraction,
        "escape_min_explore_slots": decision.min_explore_slots,
        "force_escape_rounds_remaining": decision.force_rounds_remaining,
        "n_lineages_le_soft": decision.n_lineages_le_soft,
        "best_score": decision.best_score,
    }


def ensure_min_explore_allocation(
    allocation: Mapping[str, float],
    *,
    total_slots: int,
    min_explore_slots: int,
) -> dict[str, float]:
    """Bump explore weight so allocate_quotas yields >= min_explore_slots when possible."""
    alloc = {str(k): float(v) for k, v in allocation.items() if float(v) > 0}
    if total_slots <= 0 or min_explore_slots <= 0:
        return alloc
    target = min(min_explore_slots, total_slots)
    # Target fraction slightly above target/total so largest-remainder lands enough seats.
    need_frac = (target + 0.01) / float(total_slots)
    explore = float(alloc.get("explore") or 0.0)
    local = float(alloc.get("local") or 0.0)
    diverse = float(alloc.get("diverse") or 0.0)
    other = local + diverse
    if explore / max(explore + other, 1e-12) >= need_frac:
        return alloc
    # Set explore to need_frac of total weight; keep relative local/diverse.
    if other <= 0:
        return {"explore": 1.0}
    explore_w = need_frac
    rest_w = 1.0 - need_frac
    scale = rest_w / other
    out = {"explore": explore_w}
    if local > 0:
        out["local"] = local * scale
    if diverse > 0:
        out["diverse"] = diverse * scale
    return out
