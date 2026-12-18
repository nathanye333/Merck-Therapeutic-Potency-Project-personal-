"""Build the periodic Trend Critic packet (goal alignment + edit trends)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from experiment_memory.edit_trends import (
    OUTCOMES_FILE,
    TRENDS_FILE,
    load_edit_outcomes,
    compute_edit_trends,
)
from experiment_memory.intervention_outcomes import closed_for_critic, goal_kpis

TREND_CRITIC_SYSTEM_ADDENDUM = """
Trend Critic (interval review): also assess run-goal alignment for the objective
strong_diverse_lineages (many Murcko lineages with docks near −12.5…−13.5, not one
mono-scaffold series). In findings, include one short line of the form
goal_alignment=<on_track|drifting|off_goal>: <gap vs objective>. Cite trend packet
evidence IDs when present. Give concrete planner/Designer advice (which slices or
Murckos to prefer). Suggestions remain exploratory; they cannot override hard caps.
"""


def should_run_trend_critic(round_id: int, critic_interval: int | None) -> bool:
    if critic_interval is None:
        return True  # legacy: every round
    if type(critic_interval) is not int or critic_interval < 1:
        return False
    return round_id >= critic_interval and round_id % critic_interval == 0


def _load_json(path: Path) -> Any | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None


def build_trend_critic_packet(
    run_dir: Path,
    *,
    round_id: int,
    objective: str | None = None,
    objective_prompt: str | None = None,
    window: int = 5,
) -> dict[str, Any]:
    run_dir = Path(run_dir)
    lineage = None
    # Prefer current round lineage; else walk back.
    for rid in range(round_id, max(0, round_id - window), -1):
        payload = _load_json(run_dir / f"round_{rid:03d}" / "lineage_summary.json")
        if isinstance(payload, dict):
            lineage = payload
            break

    # Prefer raw outcomes so future rounds cannot leak through a global cache.
    outcomes_path = run_dir / OUTCOMES_FILE

    if outcomes_path.is_file():
        trends = compute_edit_trends(
            load_edit_outcomes(outcomes_path),
            before_round=round_id + 1,
            window=window,
        )
    else:
        cached = _load_json(run_dir / TRENDS_FILE)

        # Use cached trends only if they match the requested round and window.
        if (
            isinstance(cached, dict)
            and type(cached.get("before_round")) is int
            and cached["before_round"] == round_id + 1
            and type(cached.get("window")) is int
            and cached["window"] == window
            and isinstance(cached.get("rounds_included"), list)
            and all(
                type(rid) is int
                and max(1, round_id - window + 1) <= rid <= round_id
                for rid in cached["rounds_included"]
            )
        ):
            trends = cached
        else:
            trends = compute_edit_trends(
                [],
                before_round=round_id + 1,
                window=window,
            )

    lineage_history: list[dict[str, Any]] = []
    for rid in range(max(1, round_id - window + 1), round_id + 1):
        payload = _load_json(run_dir / f"round_{rid:03d}" / "lineage_summary.json")
        if isinstance(payload, dict):
            lineage_history.append(
                {
                    "round_id": rid,
                    "n_lineages_le_12_5": payload.get("n_lineages_le_12_5"),
                    "leader_dock_fraction": payload.get("leader_dock_fraction"),
                    "best_dock": payload.get("best_dock"),
                    "n_lineages": payload.get("n_lineages"),
                }
            )

    strategy_decisions: list[dict[str, Any]] = []
    for rid in range(max(1, round_id - window + 1), round_id + 1):
        payload = _load_json(run_dir / f"round_{rid:03d}" / "strategy_decision.json")
        if isinstance(payload, dict):
            strategy_decisions.append(
                {
                    "round_id": rid,
                    "stance": payload.get("stance"),
                    "rationale": payload.get("rationale"),
                    "focus_lineage_ids": payload.get("focus_lineage_ids"),
                }
            )

    kpis = goal_kpis(lineage if isinstance(lineage, dict) else None, trends)
    interventions = closed_for_critic(
        run_dir,
        through_round=round_id,
    )
    return {
        "evidence_id": "context:trend_packet",
        "round_id": round_id,
        "objective": objective or "strong_diverse_lineages",
        "objective_prompt": objective_prompt,
        "goal_kpis": kpis,
        "edit_trends": trends,
        "lineage_summary": lineage,
        "lineage_history": lineage_history,
        "strategy_decisions": strategy_decisions,
        "intervention_outcomes": interventions,
        "instructions": (
            "Assess goal_alignment as on_track, drifting, or off_goal. "
            "Name gaps vs objective and which edit slices/Murckos to prefer."
        ),
    }
