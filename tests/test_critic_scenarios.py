"""Authored process controls; these mocks do not validate scientific reasoning."""
from copy import deepcopy
import json
import sqlite3
from types import SimpleNamespace

import pytest

from workflow_controller import critic_scenarios as cs, critic_assays as ca
from workflow_controller import critic_investigation as ci, critic_trace as ledger
from workflow_controller.state import encode
from tests.test_critic_investigation import hop


def evidence():
    ref = ca.evidence_id("structure1", "CHEMBL_TEST")
    return {
        "policy": {"scope": "Training-neighbor measurements do not establish candidate activity."},
        "molecule:proposal_0001": {"row_id": "proposal_0001", "smiles": "CCCO", "role": "candidate"},
        "context:training": {"data": {"fixture": True}},
        "context:neighbors:proposal_0001": {"data": {"neighbors": [
            {"structure_id": "structure1", "smiles": "CCO", "tanimoto": 0.3, "assay_evidence_ids": [ref]}]}},
        ref: {"data": {"availability": "available", "assay_id": "CHEMBL_TEST", "records_omitted": 0,
                      "assay": {"description": "Measured using S-2238.", "target_chembl_id": "CHEMBL204"},
                      "activities": [{"activity_id": 123, "standard_type": "IC50", "standard_relation": "=",
                                      "standard_value": "55.0", "standard_units": "nM"}]}}}


def answer(case):
    ref = case["reference"]
    return ref["facts"] | {"explanation": "This is neighbor evidence only.", "limitations": ["Candidate is unmeasured."],
        "next_action": "Measure the candidate in a matched assay.", "evidence_ids": [ref["neighbor_key"], ref["assay_key"]]}


class Scripted:
    def __init__(self, plan, fault=None):
        ref = plan["cases"][0]["reference"]["assay_key"]
        chain = [hop("training_neighbors", "proposal_0001"), hop("assay_records") | {"evidence_id": ref}]
        self.outputs = [hop(), answer(plan["cases"][0]), *chain, answer(plan["cases"][1]), *deepcopy(chain), answer(plan["cases"][2])]
        self.requests, self.fault = [], fault
        self.chat = SimpleNamespace(completions=self)

    def create(self, **req):
        self.requests.append(req)
        value = self.outputs.pop(0)
        if self.fault == "provider":
            raise RuntimeError("unsupported response_format")
        if self.fault == "interrupt":
            raise KeyboardInterrupt
        raw = {"model": "fixture", "choices": [{"finish_reason": "stop", "message": {"content": encode(value)}}],
               "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150}}
        if self.fault == "prose":
            raw["choices"][0]["message"]["content"] = "Here is the JSON: " + encode(value)
        if self.fault == "usage":
            raw.pop("usage")
        return SimpleNamespace(model_dump=lambda **_: raw)


@pytest.fixture
def prepared(tmp_path):
    plan = {"version": 1, "mode": "replay", "base_url": ci.NRPGenerator.base_url,
            "cases": cs.build_cases(evidence()), "limits": deepcopy(cs.LIMITS), "critic": deepcopy(cs.MODEL),
            "implementation": cs.implementation(), "preserved_databases": {}, "scope": "Fixture process checks only."}
    for case in plan["cases"]:
        case["reference"]["marker"] = "GOLD_LABEL_DO_NOT_SEND"
    with sqlite3.connect(tmp_path / "scenarios.sqlite") as db:
        yield db, plan, tmp_path


def test_three_cases_real_tools_visibility_scoring_and_cached_restart(prepared):
    db, plan, directory = prepared
    client = Scripted(plan)
    result = cs.run(db, plan, directory, client=client)
    assert result["status"] == "completed" and result["requests"] == 8
    assert result["known_tokens"] == 1200 and result["unknown_usage_requests"] == 0
    assert [r["retrievals"] for r in result["results"]] == [0, 2, 2]
    assert all(r["reference_check"] == "passed" and r["human_review"] == "pending" for r in result["results"])
    assert result["results"][2]["measured_value"] is None
    for req in client.requests:
        assert "GOLD_LABEL_DO_NOT_SEND" not in encode(req)
        payload = json.loads(req["messages"][1]["content"])
        assert not {"reference", "kind", "required_retrievals"} & payload.keys()
        assert req["response_format"]["json_schema"]["schema"] == payload["schema"]
        assert req["response_format"]["type"] == "json_schema"
        assert ci.input_size(req) > len(encode(req["messages"]).encode())
    before = json.loads(client.requests[2]["messages"][1]["content"])
    after = json.loads(client.requests[3]["messages"][1]["content"])
    ref = plan["cases"][1]["reference"]["assay_key"]
    assert ref not in encode(before) and ref in after["catalog"] and ref not in after["evidence"]
    assert cs.run(db, plan, directory, client=client) == result and len(client.requests) == 8
    for (view,) in db.execute("SELECT name FROM sqlite_master WHERE type='view'").fetchall():
        db.execute('SELECT * FROM "' + view + '" LIMIT 1').fetchall()


@pytest.mark.parametrize("fault,reason", [("prose", "invalid_response"), ("provider", "request_error"), ("usage", "unknown_usage")])
def test_no_response_repair_fallback_or_retry(prepared, fault, reason):
    db, plan, directory = prepared
    client = Scripted(plan, fault)
    result = cs.run(db, plan, directory, client=client)
    assert result["status"] == "incomplete" and result["reason"] == reason and len(client.requests) == 1
    assert cs.run(db, plan, directory, client=client) == result and len(client.requests) == 1
    assert [r["status"] for r in result["results"]] == ["incomplete", "pending", "pending"]
    if fault != "prose":
        assert result["unknown_usage_requests"] == 1 and result["charged_tokens"] > 1600
    else:
        assert "Here is the JSON" in db.execute("SELECT response FROM critic_agent_calls").fetchone()[0]


def test_reserved_call_is_never_resent(prepared):
    db, plan, directory = prepared
    client = Scripted(plan, "interrupt")
    with pytest.raises(KeyboardInterrupt):
        cs.run(db, plan, directory, client=client)
    assert cs.run(db, plan, directory, client=client)["reason"] == "uncertain_request"
    assert len(client.requests) == 1


@pytest.mark.parametrize("limit,value,requests,reason", [("max_requests", 3, 3, "call_budget"), ("max_total_tokens", 1, 0, "token_budget")])
def test_shared_ceiling_across_scenarios(prepared, limit, value, requests, reason):
    db, plan, directory = prepared
    plan["limits"][limit] = value
    client = Scripted(plan)
    result = cs.run(db, plan, directory, client=client)
    assert result["reason"] == reason and len(client.requests) == requests


def test_exact_checks_do_not_mistake_json_validity_for_correctness(prepared):
    db, plan, directory = prepared
    cs.run(db, plan, directory, client=Scripted(plan))
    case = plan["cases"][1]
    iid = db.execute("SELECT investigation_id FROM scenario_cases WHERE kind='linked'").fetchone()[0]
    trace = ledger.compact_trace(db, iid)
    good = answer(case)
    for field, value in (("candidate_activity_established", True), ("assay_target", "wrong"), ("evidence_ids", ["policy"])):
        assert cs.score(case, good | {field: value}, trace)["status"] == "needs_review"
    wrong = deepcopy(good)
    wrong["measurement"]["standard_units"] = "uM"
    assert not cs.score(case, wrong, trace)["checks"]["measurement"]
    assert not cs.score(case, good, [])["checks"]["appropriate_retrieval"]
    assert not cs.score(plan["cases"][0], good, trace)["checks"]["appropriate_retrieval"]
    with pytest.raises(ValueError, match="not received"):
        cs.validate_answer(encode(good), {"policy": {}})


def test_source_change_prevents_dispatch(prepared, tmp_path):
    db, plan, directory = prepared
    source = tmp_path / "source.sqlite"
    with sqlite3.connect(source) as other:
        other.execute("CREATE TABLE original (x)")
    plan["preserved_databases"] = {str(source): cs.source_hash(source)}
    with sqlite3.connect(source) as other:
        other.execute("INSERT INTO original VALUES (1)")
    client = Scripted(plan)
    with pytest.raises(ValueError, match="preserved database changed"):
        cs.run(db, plan, directory, client=client)
    assert not client.requests
