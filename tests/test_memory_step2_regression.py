"""Step 2 memory regression tests, intentionally independent of LLM/Planner runtime.

These exercise the *real ExperimentStore and Memory adapter* with only the typed
PlannerRequest and TrajectoryHint replaced by small local test doubles. No agent
or workflow-controller code is changed.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

from experiment_memory.edit_trends import (
    OUTCOMES_FILE,
    TRENDS_FILE,
    compute_edit_trends,
)
from experiment_memory.planner_integration import attach_memory_to_planner_request
from workflow_controller.state import ExperimentStore


@dataclass(frozen=True)
class _Hint:
    similar_seed_id: str | None = None
    tool_or_mix_plan: str | None = None
    note: str | None = None
    structure_observations: str | None = None

    @classmethod
    def model_validate(cls, value):
        return cls(**value)

    def model_copy(self, *, update):
        return replace(self, **update)


@dataclass(frozen=True)
class _Request:
    optional_trajectory_hint: _Hint | None = None
    lineage_summary: dict | None = None
    edit_trends: dict | None = None

    def model_copy(self, *, update):
        return replace(self, **update)


@pytest.fixture(autouse=True)
def planner_schema_test_double(monkeypatch):
    """Keep tests focused on Memory without importing Nathan's agent clients."""
    module = ModuleType("strategy_planner.schemas")
    module.TrajectoryHint = _Hint
    monkeypatch.setitem(sys.modules, "strategy_planner.schemas", module)


@pytest.fixture
def experiment_store(tmp_path):
    store = ExperimentStore(tmp_path / "state.sqlite")
    for rid in (1, 2, 3):
        config = SimpleNamespace(
            round_id=rid, target="F2", docking_budget=2,
            docking_budget_scope="round",
            to_dict=lambda rid=rid: {"round_id": rid, "target": "F2"},
        )
        store.initialize(config, {})
        store.set_stage(rid, "screening", "completed", [
            {
                "candidate_id": f"candidate_r{rid}",
                "proposal": {"smiles": "CCO", "parent_id": "seed0"},
                "canonical_smiles": "CCO", "status": "eligible",
                "reasons": [], "eligible": True,
            }
        ])
    yield store
    store.close()


def _outcome(rid: int, delta: float) -> dict:
    return {
        "round_id": rid,
        "parent_improvement": delta,
        "improved": delta < 0,
        "explore_hit": False,
        "slice": "local_same_murcko_high_sim",
        "murcko": "scaffold_a",
    }


def _attach(store, run_dir, before_round):
    return attach_memory_to_planner_request(
        _Request(), store, before_round=before_round,
        enabled=True, run_dir=run_dir,
    )


def test_real_sqlite_cross_round_history_is_exclusive_and_read_only(
    experiment_store, tmp_path,
):
    """Round 3 may read 1+2, never 3; Round 4 may read 1+2+3."""
    store = experiment_store
    prior = {table: store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
             for table in ("rounds", "stages", "molecules", "attempts", "events")}
    r3 = _attach(store, tmp_path, before_round=3)
    assert r3.optional_trajectory_hint is not None
    note = r3.optional_trajectory_hint.note
    assert "candidate_r1" in note
    assert "candidate_r2" in note
    assert "candidate_r3" not in note
    assert "candidate_r3" in _attach(store, tmp_path, before_round=4).optional_trajectory_hint.note
    later = {table: store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
             for table in prior}
    assert prior == later


def test_outcomes_take_priority_over_future_global_cache(
    experiment_store, tmp_path,
):
    """A Round 4 cache must not leak Round 3 data when replaying Round 3."""
    rows = [_outcome(1, -0.5), _outcome(3, 0.8)]
    (tmp_path / OUTCOMES_FILE).write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )
    # Cached after Round 3 finished; valid for BEFORE round 4, not before 3.
    stale_cache = compute_edit_trends(rows, before_round=4)
    (tmp_path / TRENDS_FILE).write_text(json.dumps(stale_cache), encoding="utf-8")

    updated = _attach(experiment_store, tmp_path, before_round=3)
    assert updated.edit_trends is not None
    assert updated.edit_trends["rounds_included"] == [1]
    assert updated.edit_trends["n_outcomes"] == 1
    assert updated.edit_trends["before_round"] == 3


def test_cache_only_used_at_matching_before_round(experiment_store, tmp_path):
    """If raw outcomes are missing, only exactly-as-of cached trends are safe."""
    stale_cache = compute_edit_trends([_outcome(3, -0.4)], before_round=4)
    (tmp_path / TRENDS_FILE).write_text(json.dumps(stale_cache), encoding="utf-8")

    replay_r3 = _attach(experiment_store, tmp_path, before_round=3)
    assert replay_r3.edit_trends is None

    prepare_r4 = _attach(experiment_store, tmp_path, before_round=4)
    assert prepare_r4.edit_trends is not None
    assert prepare_r4.edit_trends["rounds_included"] == [3]
