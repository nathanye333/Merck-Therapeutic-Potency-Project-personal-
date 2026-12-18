import csv
import json
from types import SimpleNamespace

from strategy_planner.rules import rules_planner
from strategy_planner.schemas import Budgets, PlannerRequest
from strategy_planner.soft_llm import build_soft_llm_messages, parse_soft_knob_decision
from workflow_controller import final_worker_instructions
from workflow_controller.controller import _qed_potency_fallback, _qed_potency_fallback_history
from workflow_controller.f2_planner_feedback import measured_f2_feedback
from workflow_controller.state import write_json


def test_f2_feedback_uses_measured_raw_score_and_paired_prediction(tmp_path):
    directory = tmp_path / "round_007"
    directory.mkdir()
    write_json(directory / "docking_analysis.json", {"ranking": [{"score": -9.1}]})
    with (directory / "docking_results.csv").open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["candidate_id", "status", "canonical_smiles", "measurement"])
        writer.writerow(["m", "completed", "c1ccccc1", json.dumps({"score": -12.1})])
        writer.writerow(["failed", "failed", "c1ccccc1", ""])
    with (directory / "candidates.csv").open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["candidate_id", "docking_score", "predicted_score", "generation_source", "parent_id"])
        writer.writerow(["m", "-12.1", "-10.2", "enum_edits", "p"])

    result = measured_f2_feedback(tmp_path, 8)
    assert result["rounds"] == [7]
    assert result["overall"]["docked"] == 1
    assert result["by_generator"]["enum_edits"]["best_raw_f2"] == -12.1
    assert result["by_parent_id"]["p"]["mean_predicted_minus_raw_f2"] == 1.9


def test_both_planners_see_f2_but_only_qed_can_choose_potency_parents():
    feedback = {"overall": {"best_raw_f2": -12.1},
                "measured_potency_parents": [{"candidate_id": "parent"}]}
    raw = PlannerRequest(
        round_id="r8", round_index=7, f2_feedback=feedback,
        budgets=Budgets(max_propose=50, max_dock_k=15, max_rounds=100, rounds_remaining=92),
    )
    qed = raw.model_copy(update={"objective_prompt": "Optimize f2_qed_pen", "qed_potency_action_enabled": True})
    response = json.dumps({"stance": "balanced", "rationale_short": "Probe stronger F2 parents",
                           "potency_focus_parent_ids": ["unknown", "parent", "parent"]})
    for request, expected in [(raw, []), (qed, ["parent"])]:
        messages = build_soft_llm_messages(request, rules_planner(request))
        assert "F2 measured feedback" in messages[1]["content"]
        assert ("return potency_focus_parent_ids" in messages[1]["content"]) == bool(expected)
        decision, reasons = parse_soft_knob_decision(response, request=request)
        assert decision is not None, reasons
        assert decision.potency_focus_parent_ids == expected


def test_required_potency_action_validates_measured_parent_and_evidence():
    request = PlannerRequest(
        round_id="r8", round_index=7, objective_prompt="Optimize f2_qed_pen",
        qed_potency_action_enabled=True, qed_potency_decision_required=True,
        f2_feedback={"measured_potency_parents": [
            {"candidate_id": "measured", "raw_f2": -12.7, "qed": 0.711, "score": -9.81},
        ]},
        budgets=Budgets(max_propose=50, max_dock_k=15, max_rounds=100, rounds_remaining=92),
    )
    assert "F2 potency decision contract" in build_soft_llm_messages(request, rules_planner(request))[0]["content"]
    reason = "Measured raw F2 was −12.7 and QED was 0.711."
    for action, status, parents in [
        ({"decision": "test", "parent_id": "measured", "reason": reason}, "test", ["measured"]),
        ({"decision": "decline", "parent_id": "measured", "reason": reason}, "decline", []),
        ({"decision": "test", "parent_id": "invented", "reason": reason}, "invalid", []),
        ({"decision": "test", "parent_id": "measured", "reason": "The score looks promising at -14."}, "invalid", []),
        (None, "missing", []),
    ]:
        response = {"stance": "diversify", "rationale_short": "Diversify while reviewing the measured board."}
        if action is not None:
            response["potency_action"] = action
        decision, reasons = parse_soft_knob_decision(json.dumps(response), request=request)
        assert decision is not None, reasons
        assert decision.potency_action["decision"] == status
        assert decision.potency_focus_parent_ids == parents


def test_potency_fallback_respects_decisions_and_prior_trials(tmp_path):
    directory = tmp_path / "round_007"
    directory.mkdir()
    write_json(directory / "docking_analysis.json", {"selection": {"qed_plateau_followup": {
        "potency_fallback_tried_ids": ["tried"],
    }}})
    tried = _qed_potency_fallback_history(tmp_path, 9)
    assert tried == {"tried"}
    board = {cid: {"candidate_id": cid} for cid in ("tried", "retired", "available")}
    for status, parents, expected in [
        ("missing", [], board["available"]), ("invalid", [], board["available"]),
        ("decline", [], None), ("test", [], None), ("missing", [board["available"]], None),
    ]:
        assert _qed_potency_fallback({"decision": status}, parents, board, retired={"retired"}, tried=tried) == expected


def test_final_handoff_uses_actual_parent_and_preserves_assignments(monkeypatch):
    workers = [{"worker_id": "W01", "mode": "local", "seed_id": "final",
                "smiles": "c1ccccc1", "instruction": "Preserve this scaffold."}]
    captured = {}

    def generate(_, **kwargs):
        captured.update(json.loads(kwargs["messages"][1]["content"]))
        return SimpleNamespace(text=json.dumps({
            "W01": "Try moving a substituent to the adjacent position while preserving the parent ring.",
            "invented": "This worker was not assigned.",
        }))

    monkeypatch.setattr(final_worker_instructions, "call_nrp_json", generate)
    applied = final_worker_instructions.finalize_worker_instructions(
        workers, feedback={"measured_potency_parents": [
            {"candidate_id": "final", "raw_f2": -12.1, "qed": 0.8, "score": -10.1},
        ]}, potency_ids={"final"}, client=None, model="test",
    )
    assert applied == ["W01"]
    assert captured["workers"][0]["parent_id"] == workers[0]["seed_id"] == "final"
    assert captured["workers"][0]["measured_parent"]["raw_f2"] == -12.1
    assert workers[0]["instruction"].startswith("Preserve this scaffold. Try moving")
