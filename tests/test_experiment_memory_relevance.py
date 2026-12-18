from experiment_memory.agent_context import (
    history_to_planner_trajectory_hint,
)


def test_relevant_evidence_is_selected_within_each_round():
    rows = [
        {
            "round_id": 3,
            "candidate_id": "r3_unscored",
            "status": "filtered",
        },
        {
            "round_id": 3,
            "candidate_id": "r3_docked",
            "status": "eligible",
            "docking_status": "completed",
            "docking_score": -11.8,
        },
        {
            "round_id": 2,
            "candidate_id": "r2_unscored",
            "status": "filtered",
        },
        {
            "round_id": 2,
            "candidate_id": "r2_predicted",
            "status": "eligible",
            "prediction_status": "completed",
            "predicted_score": -7.2,
        },
    ]

    hint = history_to_planner_trajectory_hint(
        rows,
        before_round=4,
        max_rows=2,
    )

    assert hint is not None
    note = hint["note"]

    assert "r3_docked" in note
    assert "r2_predicted" in note
    assert "r3_unscored" not in note
    assert "r2_unscored" not in note


def test_distinct_parents_are_preferred_when_evidence_is_equal():
    rows = [
        {
            "round_id": 3,
            "candidate_id": "r3_first",
            "parent_id": "parent_A",
            "docking_status": "completed",
            "docking_score": -11.0,
        },
        {
            "round_id": 3,
            "candidate_id": "r3_repeat",
            "parent_id": "parent_A",
            "docking_status": "completed",
            "docking_score": -11.0,
        },
        {
            "round_id": 3,
            "candidate_id": "r3_other_parent",
            "parent_id": "parent_B",
            "docking_status": "completed",
            "docking_score": -11.0,
        },
        {
            "round_id": 2,
            "candidate_id": "r2_candidate",
            "parent_id": "parent_C",
            "docking_status": "completed",
            "docking_score": -11.0,
        },
    ]

    hint = history_to_planner_trajectory_hint(
        rows,
        before_round=4,
        max_rows=3,
    )

    assert hint is not None
    note = hint["note"]

    assert "r3_first" in note
    assert "r2_candidate" in note
    assert "r3_other_parent" in note
    assert "r3_repeat" not in note

def test_cross_round_parent_coverage_when_evidence_is_equal():
    rows = [
        {
            "round_id": 3,
            "candidate_id": "r3_parent_a",
            "parent_id": "parent_A",
            "docking_status": "completed",
            "docking_score": -11.0,
        },
        {
            "round_id": 2,
            "candidate_id": "r2_parent_a",
            "parent_id": "parent_A",
            "docking_status": "completed",
            "docking_score": -11.0,
        },
        {
            "round_id": 2,
            "candidate_id": "r2_parent_b",
            "parent_id": "parent_B",
            "docking_status": "completed",
            "docking_score": -11.0,
        },
    ]

    hint = history_to_planner_trajectory_hint(
        rows,
        before_round=4,
        max_rows=2,
    )

    assert hint is not None
    note = hint["note"]

    assert "r3_parent_a" in note
    assert "r2_parent_b" in note
    assert "r2_parent_a" not in note

def test_parent_diversity_does_not_override_evaluation_evidence():
    rows = [
        {
            "round_id": 3,
            "candidate_id": "r3_parent_a",
            "parent_id": "parent_A",
            "docking_status": "completed",
            "docking_score": -11.0,
        },
        {
            "round_id": 2,
            "candidate_id": "r2_parent_a",
            "parent_id": "parent_A",
            "docking_status": "completed",
            "docking_score": -10.5,
        },
        {
            "round_id": 2,
            "candidate_id": "r2_parent_b",
            "parent_id": "parent_B",
            "status": "filtered",
        },
    ]

    hint = history_to_planner_trajectory_hint(
        rows,
        before_round=4,
        max_rows=2,
    )

    assert hint is not None
    note = hint["note"]

    assert "r3_parent_a" in note
    assert "r2_parent_a" in note
    assert "r2_parent_b" not in note