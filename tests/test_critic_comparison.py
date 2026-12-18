"""Offline experimental boundaries; scripted responses are not scientific validation."""
from copy import deepcopy
import json
import sqlite3

import pytest

from tests.test_evaluation import populated
from tests.test_critic_investigation import Scripted, report_for, hop
from workflow_controller import critic_comparison as pilot, critic_investigation as ci, critic_tools as ct
from workflow_controller.state import digest, encode


@pytest.fixture
def prepared(tmp_path):
    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        evidence = ci.critic.evidence_for(report)
        case = {"report": report, "evidence": evidence, "evidence_sha256": digest(evidence),
                "reference": pilot.checklist(report, evidence)}
        case["reference"]["secret_marker"] = "GOLD_CHECKLIST_DO_NOT_SEND"
        plan = pilot.make_plan([case, deepcopy(case)], mode="replay", random_seed=13)
        db = sqlite3.connect(tmp_path / "comparison.sqlite")
        try:
            yield db, plan, report, tmp_path / "pilot", store
        finally:
            db.close()


def two_hops():
    first = hop("training_neighbors", "proposal_0001")
    first["observations"] = [{"category": "reliability", "text": "INTERMEDIATE_OBSERVATION_ONLY", "evidence_ids": ["policy"]}]
    return [first, hop("project_documents")]


def test_full_pilot_shared_budget_matched_evidence_blinding_and_restart(prepared):
    db, plan, report, directory, source = prepared
    before = pilot.database_hash(source.db)
    client = Scripted(report, two_hops() + two_hops())
    result = pilot.run(db, plan, directory, client=client)
    assert result["status"] == "completed"
    assert result["requests"] == 16 and result["known_tokens"] == 2400
    assert len(result["results"]) == 6
    assert all(r["human_review_status"] == "pending" and r["unsupported_material_claims"] is None for r in result["results"])
    assert pilot.database_hash(source.db) == before
    finals = {}
    for cid in ("case_01", "case_02"):
        for arm in "ABC":
            iid = pilot.arm_record(db, cid, arm)["investigation_id"]
            row = db.execute("SELECT request FROM critic_agent_calls WHERE investigation_id=? AND phase='final'", (iid,)).fetchone()
            req = json.loads(row[0])["request"]
            finals[arm] = json.loads(req["messages"][1]["content"])
            assert req["messages"][0]["content"] == ci.critic.SYSTEM
            assert req["max_tokens"] == 6000 and req["temperature"] == 0
        assert finals["A"]["evidence"] == ct.initial_evidence(plan["cases"][0]["evidence"])
        assert finals["B"]["evidence"] == finals["C"]["evidence"]
        assert finals["A"]["investigation_steps"] == finals["B"]["investigation_steps"] == []
        assert "INTERMEDIATE_OBSERVATION_ONLY" not in encode(finals["B"])
        assert "INTERMEDIATE_OBSERVATION_ONLY" in encode(finals["C"])
    for req in client.requests:
        assert "GOLD_CHECKLIST_DO_NOT_SEND" not in encode(req)
        assert "private_review_mapping" not in encode(req)
        p = json.loads(req["messages"][1]["content"])
        if p["schema"]["title"] == "Audit":
            assert "reference" not in p and "other_reports" not in p
    packet = json.loads((directory / "human_review/packet.json").read_text())
    assert [r["review_id"] for r in packet["reports"]] == plan["review_order"]
    assert all(set(r) == {"review_id", "case_id", "report"} for r in packet["reports"])
    ratings = directory / "human_review/ratings.json"
    ratings.write_text('{"human_edit":"preserve"}')
    assert pilot.run(db, plan, directory, client=client) == result
    assert len(client.requests) == 16
    assert json.loads(ratings.read_text()) == {"human_edit": "preserve"}
    # All readable views resolve in this standalone database.
    for (view,) in db.execute("SELECT name FROM sqlite_master WHERE type='view'"):
        db.execute('SELECT * FROM "' + view + '" LIMIT 1').fetchall()


@pytest.mark.parametrize("failure", ["unknown_usage", "invalid_response", "provider_error", "output_overrun"])
def test_failure_stops_whole_pilot_without_retry(prepared, failure):
    db, plan, report, directory, _ = prepared

    def alter(client, title, value, raw):
        if failure == "provider_error":
            raise TimeoutError("transport failed")
        if failure == "unknown_usage":
            raw["usage"] = {}
        if failure == "invalid_response":
            raw["choices"][0]["message"]["content"] = "invalid json"
        if failure == "output_overrun":
            raw["usage"] = {"prompt_tokens": 100, "completion_tokens": 6001, "total_tokens": 6101}

    client = Scripted(report, alter=alter)
    result = pilot.run(db, plan, directory, client=client)
    assert result["status"] == "incomplete" and result["requests"] == 1
    assert result["reason"] in {"request_error", "invalid_response", "unknown_usage", "provider_usage_exceeded_reservation"}
    assert pilot.run(db, plan, directory, client=client) == result and len(client.requests) == 1
    if failure in {"unknown_usage", "provider_error"}:
        assert result["unknown_usage_requests"] == 1 and result["charged_tokens"] > 6000


def test_request_and_token_limits_apply_across_arms(prepared):
    db, plan, report, directory, _ = prepared
    pilot.initialize(db, plan)
    client = Scripted(report)
    req = ci.final_request(ct.initial_evidence(plan["cases"][0]["evidence"]), [], plan["critic"], report)
    for index in range(16):
        recorder = pilot.PilotRecorder(db, f"arm_{index}", plan["limits"], client=client)
        recorder.call(1, "final", req, {}, json.loads)
    extra = pilot.PilotRecorder(db, "extra_arm", plan["limits"], client=client)
    assert extra.can_dispatch(req) == "call_budget"
    with pytest.raises(ci.Stopped, match="call_budget"):
        extra.call(1, "final", req, {}, json.loads)
    assert len(client.requests) == 16
    small = pilot.PilotRecorder(db, "small", plan["limits"] | {"max_total_tokens": 2400}, client=client)
    assert small.can_dispatch(req) == "token_budget"


def test_reserved_request_after_interruption_is_never_resent(prepared):
    db, plan, report, directory, _ = prepared

    def interrupt(*args):
        raise KeyboardInterrupt

    client = Scripted(report, alter=interrupt)
    with pytest.raises(KeyboardInterrupt):
        pilot.run(db, plan, directory, client=client)
    assert db.execute("SELECT status FROM critic_agent_calls").fetchone()[0] == "reserved"
    result = pilot.run(db, plan, directory, client=client)
    assert result["reason"] == "uncertain_request" and len(client.requests) == 1


def test_cached_prefix_resumes_without_repeating_completed_requests(prepared):
    db, plan, report, directory, _ = prepared
    client = Scripted(report, two_hops() + two_hops())
    pilot.initialize(db, plan)
    pilot.run_arm(db, plan, 0, "A", client=client)
    assert len(client.requests) == 1
    result = pilot.run(db, plan, directory, client=client)
    assert result["requests"] == 16 and len(client.requests) == 16


def test_early_finalize_and_empty_retrieval_do_not_force_extra_hops(prepared):
    db, plan, report, directory, _ = prepared
    client = Scripted(report, [hop(), hop("history")])
    result = pilot.run(db, plan, directory, client=client)
    assert result["status"] == "completed" and result["requests"] == 14
    c = [r for r in result["results"] if r["arm"] == "C"]
    assert [r["retrieval_hops"] for r in c] == [0, 1]


def test_frozen_plan_and_implementation_cannot_silently_change(prepared):
    db, plan, report, directory, _ = prepared
    pilot.initialize(db, plan)
    changed = deepcopy(plan)
    changed["critic"]["model"] = "other-model"
    with pytest.raises(ValueError, match="plan mismatch"):
        pilot.initialize(db, changed)
    changed = deepcopy(plan)
    changed["implementation"]["critic"] = "different"
    with pytest.raises(ValueError, match="Implementation changed"):
        pilot.run(db, changed, directory, client=Scripted(report))
    assert db.execute("SELECT COUNT(*) FROM critic_agent_calls").fetchone()[0] == 0
