"""Tests for the add-on read-only experiment metadata retrieval API."""

import pytest
from types import SimpleNamespace

from experiment_memory import children_of, experiment_history, recent_rounds
from workflow_controller.state import ExperimentStore


@pytest.fixture
def store(tmp_path):
    db = ExperimentStore(tmp_path / "state.sqlite")
    for rid in (1, 2):
        config = SimpleNamespace(
            round_id=rid,
            target="F2",
            docking_budget=2,
            docking_budget_scope="round",
            to_dict=lambda rid=rid: {
                "round_id": rid,
                "target": "F2",
                "docking_budget_scope": "round",
            },
        )
        db.initialize(config, {})
    # Both rounds have real saved screening stages; round 2 must never leak into a
    # request built for round 2 (before_round=2).
    db.set_stage(1, "generation", "completed", {
        "designer_responses": [{"seed_id": "seed_A", "mode": "local", "candidates": [
            {"smiles": "CCO", "parent_seed_id": "seed_A", "note": "small edit"}
        ]}]
    })
    db.set_stage(1, "screening", "completed", [
        {"candidate_id": "mol_1", "proposal_id": "p1", "proposal": {
            "smiles": "CCO", "parent_id": "seed_A", "hypothesis": "unverified edit idea"
        }, "canonical_smiles": "CCO", "status": "eligible", "reasons": [], "eligible": True},
        {"candidate_id": None, "proposal_id": "p2", "proposal": {
            "smiles": "invalid", "parent_id": "seed_A"
        }, "canonical_smiles": None, "status": "invalid", "reasons": ["invalid_smiles"], "eligible": False},
    ])
    db.set_stage(1, "prediction:mol_1", "completed", {
        "score": -7.1, "endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize"
    })
    reserved = db.reserve(1, "dock1", {"candidate_id": "mol_1", "canonical_smiles": "CCO"}, 2)
    db.finish("dock1", {**reserved, "status": "completed", "measurement": {
        "score": -7.3, "endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize"
    }})
    db.set_round(1, "completed", {"best_docked_this_round": {"score": -7.3}})

    db.set_stage(2, "screening", "completed", [
        {"candidate_id": "mol_2", "proposal": {"smiles": "CCN", "parent_id": "seed_A"},
         "canonical_smiles": "CCN", "status": "eligible", "reasons": [], "eligible": True}
    ])
    db.set_stage(2, "prediction:mol_2", "completed", {"score": -10.0})
    db.set_round(2, "completed", {"best_docked_this_round": {"score": -10.0}})
    yield db
    db.close()


def test_can_retrieve_parent_children_with_scores_and_provenance(store):
    rows = children_of(store, "seed_A", before_round=2)
    assert len(rows) == 2  # Includes invalid proposals, not just survivors.
    child, invalid = rows
    assert child["candidate_id"] == "mol_1"
    assert child["mode"] == "local"
    assert child["seed_id"] == "seed_A"
    assert child["note"] == "small edit"
    assert child["predicted_score"] == -7.1
    assert child["docking_score"] == -7.3
    assert child["hypothesis"] == "unverified edit idea"
    assert invalid["status"] == "invalid"
    assert invalid["predicted_score"] is None
    assert invalid["docking_score"] is None


def test_no_future_round_leakage(store):
    assert {r["candidate_id"] for r in experiment_history(store, before_round=2)} == {"mol_1", None}
    assert [r["candidate_id"] for r in experiment_history(store, before_round=3, candidate_id="mol_2")] == ["mol_2"]
    assert [r["round_id"] for r in recent_rounds(store, before_round=2)] == [1]


def test_recent_round_summaries_are_read_only(store):
    records = recent_rounds(store, before_round=3)
    assert records[0]["round_id"] == 2
    assert records[1]["round_id"] == 1
    assert records[0]["summary"]["best_docked_this_round"]["score"] == -10.0


def test_limit_and_input_validation(store):
    assert len(experiment_history(store, before_round=3, limit=1)) == 1
    with pytest.raises(ValueError, match="before_round"):
        experiment_history(store, before_round=0)
    with pytest.raises(ValueError, match="limit"):
        children_of(store, "seed_A", before_round=3, limit=0)
    with pytest.raises(ValueError, match="parent_id"):
        children_of(store, "", before_round=3)


def test_no_guessing_missing_mode(store):
    row = experiment_history(store, before_round=3, candidate_id="mol_2")[0]
    assert row["mode"] is None
    assert row["docking_status"] is None


def test_memory_queries_do_not_modify_experiment_ledger(store):
    before = {table: store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
              for table in ("rounds", "stages", "molecules", "attempts", "events")}
    experiment_history(store, before_round=3)
    children_of(store, "seed_A", before_round=3)
    recent_rounds(store, before_round=3)
    after = {table: store.db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
             for table in before}
    assert before == after


def test_failed_prediction_remains_missing_not_zero(store):
    store.set_stage(2, "prediction:mol_2", "failed", {"error_type": "timeout"})
    record = experiment_history(store, before_round=3, candidate_id="mol_2")[0]
    assert record["prediction_status"] == "failed"
    assert record["predicted_score"] is None
    assert record["docking_score"] is None
