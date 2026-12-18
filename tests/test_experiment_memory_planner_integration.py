"""Unit checks for opt-in Memory -> PlannerRequest wiring (no LLM or docking)."""

from experiment_memory import retrieval
from experiment_memory.planner_integration import attach_memory_to_planner_request
from strategy_planner.schemas import PlannerRequest, TrajectoryHint


def _request(round_id="r2"):
    # model_construct avoids depending on unrelated Planner settings in this test.
    return PlannerRequest.model_construct(round_id=round_id, round_index=1)


def _history_store(monkeypatch, responses):
    calls = []

    def history(store, *, before_round, limit):
        calls.append((store, before_round, limit))
        return responses.get(store, [])

    monkeypatch.setattr(retrieval, "experiment_history", history)
    return calls


def test_default_off_does_not_read_memory(monkeypatch):
    calls = _history_store(monkeypatch, {object(): []})
    original = _request()
    assert attach_memory_to_planner_request(original, object(), before_round=4) is original
    assert calls == []


def test_first_round_has_no_history(monkeypatch):
    calls = _history_store(monkeypatch, {})
    original = _request("r1")
    assert attach_memory_to_planner_request(original, object(), before_round=1, enabled=True) is original
    assert calls == []


def test_enabled_attaches_validated_bounded_trajectory(monkeypatch):
    store = object()
    rows = [
        {"round_id": 1, "candidate_id": f"runA_{i}", "parent_id": "parentA", "mode": "local",
         "docking_status": "completed", "docking_score": -8.0 - i / 10} for i in range(25)
    ]
    rows.append({"round_id": 4, "candidate_id": "future_round", "docking_score": -20})
    calls = _history_store(monkeypatch, {store: rows})
    original = _request("r3")

    updated = attach_memory_to_planner_request(original, store, before_round=3, enabled=True)

    assert updated is not original
    assert original.optional_trajectory_hint is None
    assert isinstance(updated.optional_trajectory_hint, TrajectoryHint)
    note = updated.optional_trajectory_hint.note
    assert note is not None
    assert len(note) <= 1200
    assert note.count("parentA -> runA_") <= 6
    assert "future_round" not in note
    assert calls == [(store, 3, 100)]
    assert updated.optional_trajectory_hint.tool_or_mix_plan is None


def test_empty_memory_keeps_request_unchanged(monkeypatch):
    store = object()
    _history_store(monkeypatch, {store: []})
    original = _request()
    assert attach_memory_to_planner_request(original, store, before_round=2, enabled=True) is original


def test_two_runs_do_not_share_history(monkeypatch):
    """The integration only queries the passed-in store; never a global store."""
    store_a, store_b = object(), object()
    calls = _history_store(monkeypatch, {
        store_a: [{"round_id": 1, "candidate_id": "A_only"}],
        store_b: [{"round_id": 1, "candidate_id": "B_only"}],
    })
    a = attach_memory_to_planner_request(_request(), store_a, before_round=2, enabled=True)
    b = attach_memory_to_planner_request(_request(), store_b, before_round=2, enabled=True)
    assert "A_only" in a.optional_trajectory_hint.note
    assert "B_only" not in a.optional_trajectory_hint.note
    assert "B_only" in b.optional_trajectory_hint.note
    assert "A_only" not in b.optional_trajectory_hint.note
    assert [c[0] for c in calls] == [store_a, store_b]


def test_bad_round_when_enabled_raises():
    import pytest
    with pytest.raises(ValueError):
        attach_memory_to_planner_request(_request(), object(), before_round=0, enabled=True)


def test_planner_memory_config_switch(tmp_path, monkeypatch):
    """Memory is opt-in; config validation and settings propagation work."""
    import json
    from unittest.mock import Mock
    import pytest
    from workflow_controller.__main__ import load_config

    monkeypatch.setattr(
        "workflow_controller.team_scoring.ChempropPredictor", Mock()
    )
    monkeypatch.setattr(
        "workflow_controller.docking.DockstringDocker", Mock()
    )

    path = tmp_path / "team.json"
    config = {
        "mode": "team",
        "round": {
            "run_id": "memory_config_test",
            "seeds": ["c1ccccc1"],
        },
        "scoring": {
            "model_path": "model.ckpt",
            "metadata_path": "metadata.json",
        },
        "planner": {"enabled": True, "n_workers": 1, "n_per_worker": 1},
    }

    # Missing -> False; explicit True/False are propagated correctly.
    for supplied, expected in [(None, False), (True, True), (False, False)]:
        if supplied is None:
            config["planner"].pop("use_experiment_memory", None)
        else:
            config["planner"]["use_experiment_memory"] = supplied

        path.write_text(json.dumps(config))
        _, components, _ = load_config(path)
        assert components.generator.planner_settings["use_experiment_memory"] is expected

    # Non-boolean values must be rejected.
    for invalid in ["true", 1]:
        config["planner"]["use_experiment_memory"] = invalid
        path.write_text(json.dumps(config))
        with pytest.raises(ValueError):
            load_config(path)


def test_memory_failure_keeps_request_unchanged(monkeypatch):
    """Store/read errors must not raise; planner continues without memory."""
    import warnings

    def boom(store, *, before_round, limit):
        raise RuntimeError("sqlite unavailable")

    monkeypatch.setattr(retrieval, "experiment_history", boom)
    original = _request()
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        updated = attach_memory_to_planner_request(
            original, object(), before_round=2, enabled=True
        )
    assert updated is original
    assert any(issubclass(w.category, RuntimeWarning) for w in caught)
