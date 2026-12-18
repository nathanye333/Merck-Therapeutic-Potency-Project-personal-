"""Optional, bounded experiment memory for an existing PlannerRequest.

This adapter never creates a new store or changes the Planner's decisions.
The supplied ExperimentStore is the current run's store; prior rounds only.
"""

from __future__ import annotations

import json
import warnings
from pathlib import Path
from typing import Any

from experiment_memory.agent_context import build_planner_memory_context


def _resolve_run_dir(store: Any, run_dir: Any | None) -> Path | None:
    if run_dir is not None:
        path = Path(run_dir)
        return path.parent if path.name == "state.sqlite" else path
    for attr in ("path", "run_dir", "directory"):
        value = getattr(store, attr, None)
        if value is not None:
            path = Path(str(value))
            return path.parent if path.name == "state.sqlite" else path
    db = getattr(store, "db", None)
    if db is not None:
        try:
            row = db.execute("PRAGMA database_list").fetchone()
            if row and row[2]:
                path = Path(row[2])
                return path.parent if path.name == "state.sqlite" else path
        except Exception:
            pass
    return None


def attach_memory_to_planner_request(
    request: Any,
    store: Any,
    *,
    before_round: int,
    enabled: bool = False,
    run_dir: Any | None = None,
) -> Any:
    """Return a PlannerRequest with optional prior-round evidence attached.

    When disabled, on round 1, or with no usable history, return the *same*
    request object unchanged. The existing TrajectoryHint schema and prompt
    are reused; no new LLM calls or database writes occur.

    Retrieval/attach failures never raise: warn and return the original request
    so a multi-round run continues without memory.

    Defaults in ``build_planner_memory_context``: retrieve up to 100 proposals,
    include up to 6 lines, and cap the legacy candidate note at 1,200 characters.
    A separate structure_observations JSON field is capped at 9,000 characters;
    it survives the unchanged 2,400-character note/rollup truncation.
    Also attaches ``lineage_summary`` and ``edit_trends`` rollups when available.
    """
    if not enabled:
        return request
    if type(before_round) is not int or before_round < 1:
        raise ValueError("before_round must be a positive integer")
    if before_round == 1:
        return request

    working = request
    try:
        hint = build_planner_memory_context(store, before_round=before_round)
        if hint is not None:
            from strategy_planner.schemas import TrajectoryHint

            working = working.model_copy(
                update={"optional_trajectory_hint": TrajectoryHint.model_validate(hint)}
            )
    except Exception as exc:
        warnings.warn(
            f"experiment memory attach failed ({type(exc).__name__}: {exc}); "
            "continuing without memory",
            RuntimeWarning,
            stacklevel=2,
        )
        return request

    if getattr(store, "db", None) is None:
        return working
    try:
        from experiment_memory.lineage_summary import (
            compact_lineage_block,
            lineage_summary,
        )

        objective_kind = None
        qed_weight = 10.0
        try:
            from strategy_planner.rules import is_qed_pen_objective

            if is_qed_pen_objective(working):
                objective_kind = "f2_qed_pen"
                constraints = getattr(
                    getattr(working, "human_objective", None), "constraints", None
                )
                if isinstance(constraints, dict) and constraints.get("qed_pen_weight") is not None:
                    qed_weight = float(constraints["qed_pen_weight"])
        except Exception:
            objective_kind = None
        summary = lineage_summary(
            store,
            before_round=before_round,
            objective_kind=objective_kind,
            qed_weight=qed_weight,
        )
        if summary.get("n_successful_docks", 0) > 0:
            updates: dict[str, Any] = {"lineage_summary": summary}
            hint_obj = getattr(working, "optional_trajectory_hint", None)
            block = compact_lineage_block(summary)
            if hint_obj is not None and getattr(hint_obj, "note", None):
                note = str(hint_obj.note)
                if "Lineage rollup" not in note:
                    merged = note + "\n" + block
                    updates["optional_trajectory_hint"] = hint_obj.model_copy(
                        update={"note": merged[:2400]}
                    )
            elif hint_obj is None:
                from strategy_planner.schemas import TrajectoryHint

                updates["optional_trajectory_hint"] = TrajectoryHint(
                    similar_seed_id=None,
                    tool_or_mix_plan=None,
                    note=block[:2400],
                )
            working = working.model_copy(update=updates)
    except Exception as exc:
        warnings.warn(
            f"lineage summary attach failed ({type(exc).__name__}: {exc}); "
            "continuing with prior memory attach",
            RuntimeWarning,
            stacklevel=2,
        )

    try:
        from experiment_memory.edit_trends import (
            OUTCOMES_FILE,
            TRENDS_FILE,
            compact_edit_trends_block,
            compute_edit_trends,
            load_edit_outcomes,
        )

        resolved = _resolve_run_dir(store, run_dir)
        if resolved is None:
            return working
        trends = None
        trends_path = resolved / TRENDS_FILE
        outcomes_path = resolved / OUTCOMES_FILE
        # Raw per-round outcomes are the source of truth. Recompute with the
        # requested exclusive cutoff so resuming an earlier round cannot read
        # results from the current or later rounds through a global cache.
        if outcomes_path.is_file():
            trends = compute_edit_trends(
                load_edit_outcomes(outcomes_path),
                before_round=before_round,
            )
        elif trends_path.is_file():
            loaded = json.loads(trends_path.read_text(encoding="utf-8"))
            # A cached rollup cannot be trimmed safely without the raw rows.
            # Only use it if explicitly computed for this exact as-of point.
            if (
                isinstance(loaded, dict)
                and type(loaded.get("before_round")) is int
                and loaded["before_round"] == before_round
                and isinstance(loaded.get("rounds_included"), list)
                and all(
                    type(rid) is int and 1 <= rid < before_round
                    for rid in loaded["rounds_included"]
                )
            ):
                trends = loaded
        if isinstance(trends, dict) and trends.get("n_outcomes"):
            working = working.model_copy(update={"edit_trends": trends})
            hint_obj = getattr(working, "optional_trajectory_hint", None)
            block = compact_edit_trends_block(trends)
            if hint_obj is not None and getattr(hint_obj, "note", None):
                note = str(hint_obj.note)
                if "Edit trends" not in note:
                    merged = note + "\n" + block
                    working = working.model_copy(
                        update={
                            "optional_trajectory_hint": hint_obj.model_copy(
                                update={"note": merged[:2400]}
                            )
                        }
                    )
    except Exception as exc:
        warnings.warn(
            f"edit trends attach failed ({type(exc).__name__}: {exc}); "
            "continuing without edit trends",
            RuntimeWarning,
            stacklevel=2,
        )
    return working
