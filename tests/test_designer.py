"""Mocked unit/integration tests for the Molecular Designer."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from molecular_designer.chemistry import standardize_smiles, validate_candidate_batch
from molecular_designer.designer import (
    DesignerGenerationError,
    DesignerNodeState,
    make_molecular_designer_node,
    run_designer_for_seed,
)
from molecular_designer.prompts import (
    MODE_ONELINERS,
    build_designer_messages,
    build_repair_user_message,
)
from molecular_designer.schemas import (
    Candidate,
    DesignerRequest,
    DesignerResponse,
    ResponseMeta,
    SeedPacket,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def make_local_request(**overrides: Any) -> DesignerRequest:
    payload: dict[str, Any] = {
        "round_id": "r001",
        "goal": {
            "target": "F2",
            "direction": "lower_dock",
            "soft_threshold": -9.4,
        },
        "global_constraints": {
            "mw": [0, 1000],
            "avoid_smarts": [],
            "avoid_elements": [],
        },
        "seed": {
            "seed_id": "E1",
            "mode": "local",
            "smiles": "CC(=O)Nc1ccc(O)cc1",
            "instruction": "Small edits around the phenol.",
            "keep_smarts": [],
            "avoid_smarts": ["[N+](=O)[O-]"],
            "sim_to_parent": [0.3, 0.9],
        },
        "n_for_this_seed": 3,
        "lineage": [],
        "retrieved_neighbors": [],
    }
    payload.update(overrides)
    return DesignerRequest.model_validate(payload)


def make_diverse_request(**overrides: Any) -> DesignerRequest:
    payload: dict[str, Any] = {
        "round_id": "r001",
        "goal": {
            "target": "F2",
            "direction": "lower_dock",
            "soft_threshold": -9.4,
        },
        "global_constraints": {
            "mw": [0, 1000],
            "avoid_smarts": [],
            "avoid_elements": [],
        },
        "seed": {
            "seed_id": "D1",
            "mode": "diverse",
            "smiles": None,
            "instruction": "Different scaffold; keep druglike properties.",
            "keep_smarts": [],
            "avoid_smarts": ["[N+](=O)[O-]"],
            "sim_to_parent": None,
        },
        "n_for_this_seed": 2,
        "lineage": [],
        "retrieved_neighbors": [],
    }
    payload.update(overrides)
    return DesignerRequest.model_validate(payload)


def candidate_batch_json(request: DesignerRequest, smiles_list: list[str]) -> str:
    return json.dumps(
        {
            "round_id": request.round_id,
            "seed_id": request.seed.seed_id,
            "mode": request.seed.mode,
            "candidates": [
                {
                    "smiles": smi,
                    "parent_seed_id": request.seed.seed_id,
                    "mode": request.seed.mode,
                    "note": f"edit-{i}",
                }
                for i, smi in enumerate(smiles_list)
            ],
        }
    )


class FakeCompletions:
    def __init__(self, responses: list[str]):
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if not self.responses:
            raise RuntimeError("FakeCompletions exhausted")
        text = self.responses.pop(0)
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
            usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20, total_tokens=30),
        )


class FakeChat:
    def __init__(self, responses: list[str]):
        self.completions = FakeCompletions(responses)


class FakeClient:
    def __init__(self, responses: list[str]):
        self.chat = FakeChat(responses)


VALID = ["CCO", "CCCO", "CCCCO"]


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


def test_local_seed_requires_smiles_and_sim_band() -> None:
    with pytest.raises(ValidationError):
        SeedPacket(
            seed_id="E1",
            mode="local",
            smiles=None,
            instruction="x",
            sim_to_parent=(0.4, 0.8),
        )
    with pytest.raises(ValidationError):
        SeedPacket(
            seed_id="E1",
            mode="local",
            smiles="CCO",
            instruction="x",
            sim_to_parent=None,
        )


def test_n_for_this_seed_must_be_positive() -> None:
    with pytest.raises(ValidationError):
        make_local_request(n_for_this_seed=0)


def test_response_rejects_score_fields_via_extra_forbid() -> None:
    with pytest.raises(ValidationError):
        Candidate(
            smiles="CCO",
            parent_seed_id="E1",
            mode="local",
            note="x",
            dock=-9.0,  # type: ignore[call-arg]
        )


def test_response_lineage_must_match_seed() -> None:
    with pytest.raises(ValidationError):
        DesignerResponse(
            round_id="r001",
            seed_id="E1",
            mode="local",
            candidates=[
                Candidate(
                    smiles="CCO",
                    parent_seed_id="OTHER",
                    mode="local",
                    note="x",
                )
            ],
            meta=ResponseMeta(model="qwen3", attempts=1, requested=1, accepted=1),
        )


# ---------------------------------------------------------------------------
# Chemistry
# ---------------------------------------------------------------------------


def test_standardize_smiles_canonicalizes() -> None:
    a = standardize_smiles("CCO")
    b = standardize_smiles("OCC")
    assert a is not None and b is not None
    assert a == b


def test_standardize_rejects_invalid_and_disconnected() -> None:
    assert standardize_smiles("not-a-smiles") is None
    assert standardize_smiles("CCO.CCN") is None


def test_batch_dedupes_and_requires_exact_count() -> None:
    req = make_local_request(n_for_this_seed=2)
    result = validate_candidate_batch(
        [
            {"smiles": "CCO", "note": "a"},
            {"smiles": "OCC", "note": "dup"},
            {"smiles": "CCCO", "note": "b"},
        ],
        req,
    )
    assert len(result.accepted) == 2
    assert result.ok
    assert result.accepted[0].smiles == standardize_smiles("CCO")


def test_batch_wrong_count_fails() -> None:
    req = make_local_request(n_for_this_seed=3)
    result = validate_candidate_batch(
        [{"smiles": "CCO"}, {"smiles": "CCCO"}],
        req,
    )
    assert not result.ok
    assert any("need exactly 3" in r for r in result.reasons)


def test_invalid_keep_smarts_rejected_by_schema() -> None:
    with pytest.raises(ValidationError):
        make_local_request(seed={
            "seed_id": "E1",
            "mode": "local",
            "smiles": "CCO",
            "instruction": "x",
            "keep_smarts": ["not a valid smarts(((("],
            "avoid_smarts": [],
            "sim_to_parent": [0.3, 0.9],
        })


def test_keep_and_avoid_smarts_are_soft_guidance() -> None:
    req = make_local_request(
        n_for_this_seed=1,
        seed={
            "seed_id": "E1",
            "mode": "local",
            "smiles": "c1ccccc1O",
            "instruction": "keep phenol",
            "keep_smarts": ["c1ccccc1O"],
            "avoid_smarts": ["[N+](=O)[O-]"],
            "sim_to_parent": [0.2, 0.95],
        },
    )
    ok = validate_candidate_batch([{"smiles": "Oc1ccccc1", "note": "phenol"}], req)
    assert ok.ok and len(ok.accepted) == 1
    assert not ok.soft_warnings

    missing = validate_candidate_batch([{"smiles": "CCO", "note": "no phenol"}], req)
    assert missing.ok and len(missing.accepted) == 1
    assert any("soft keep miss" in w for w in missing.soft_warnings)

    avoided = validate_candidate_batch(
        [{"smiles": "O=[N+]([O-])c1ccc(O)cc1", "note": "nitro phenol"}],
        req,
    )
    assert avoided.ok and len(avoided.accepted) == 1
    assert any("soft avoid hit" in w for w in avoided.soft_warnings)


def test_allow_partial_returns_valid_subset() -> None:
    req = make_local_request(n_for_this_seed=3)
    client = FakeClient([candidate_batch_json(req, ["CCO", "notasmiles", "CCCO"])])
    resp = run_designer_for_seed(req, client=client, allow_partial=True, max_attempts=1)
    assert len(resp.candidates) == 2
    assert resp.meta.warnings
    assert resp.meta.accepted == 2


# ---------------------------------------------------------------------------
# Prompts
# ---------------------------------------------------------------------------


def test_local_prompt_includes_seed_and_mode_line() -> None:
    req = make_local_request()
    messages = build_designer_messages(req)
    assert messages[0]["role"] == "system"
    user = messages[1]["content"]
    assert req.seed.seed_id in user
    assert MODE_ONELINERS["local"] in user
    assert "n_for_this_seed" in user
    assert str(req.n_for_this_seed) in user
    assert "No score fields" in user


def test_diverse_prompt_uses_diverse_oneliner() -> None:
    req = make_diverse_request()
    user = build_designer_messages(req)[1]["content"]
    assert MODE_ONELINERS["diverse"] in user


def test_repair_message_includes_count_and_errors() -> None:
    req = make_local_request()
    msg = build_repair_user_message(req, ["JSON parse failed", "RDKit rejected: 'X'"])
    assert str(req.n_for_this_seed) in msg
    assert "JSON parse failed" in msg
    assert req.seed.seed_id in msg


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


def test_first_pass_success_one_call() -> None:
    req = make_local_request(n_for_this_seed=3)
    client = FakeClient([candidate_batch_json(req, VALID)])
    resp = run_designer_for_seed(req, client=client, model="fake-model")
    assert len(client.chat.completions.calls) == 1
    assert resp.meta.attempts == 1
    assert resp.meta.model == "fake-model"
    assert len(resp.candidates) == 3
    assert {c.smiles for c in resp.candidates} == {standardize_smiles(s) for s in VALID}
    assert all(c.parent_seed_id == "E1" for c in resp.candidates)
    dumped = resp.model_dump()
    assert "dock" not in dumped
    assert "chemprop" not in dumped


def test_malformed_json_triggers_one_repair() -> None:
    req = make_local_request(n_for_this_seed=3)
    client = FakeClient(
        [
            "not json at all",
            candidate_batch_json(req, VALID),
        ]
    )
    resp = run_designer_for_seed(req, client=client)
    assert len(client.chat.completions.calls) == 2
    assert resp.meta.attempts == 2
    assert len(resp.candidates) == 3
    repair_user = client.chat.completions.calls[1]["messages"][-1]["content"]
    assert "Previous JSON" in repair_user or "invalid" in repair_user.lower()


def test_invalid_smiles_triggers_repair() -> None:
    req = make_local_request(n_for_this_seed=3)
    bad = candidate_batch_json(req, ["notasmiles", "alsobad", "stillbad"])
    client = FakeClient([bad, candidate_batch_json(req, VALID)])
    resp = run_designer_for_seed(req, client=client)
    assert resp.meta.attempts == 2
    assert len(resp.candidates) == 3


def test_wrong_count_triggers_repair() -> None:
    req = make_local_request(n_for_this_seed=3)
    client = FakeClient(
        [
            candidate_batch_json(req, ["CCO", "CCCO"]),
            candidate_batch_json(req, VALID),
        ]
    )
    resp = run_designer_for_seed(req, client=client)
    assert resp.meta.attempts == 2
    assert len(resp.candidates) == 3


def test_retry_exhaustion_raises() -> None:
    req = make_local_request(n_for_this_seed=3)
    client = FakeClient(["{", "{"])
    with pytest.raises(DesignerGenerationError) as exc:
        run_designer_for_seed(req, client=client)
    assert len(client.chat.completions.calls) == 2
    assert exc.value.reasons


def test_allow_partial_keeps_prior_attempt_when_repair_unparseable() -> None:
    """Attempt 1: 2/3 valid (fails exact count). Attempt 2: bad JSON → keep the 2."""
    req = make_local_request(n_for_this_seed=3)
    client = FakeClient(
        [
            candidate_batch_json(req, ["CCO", "CCCO", "notasmiles"]),
            "not json at all {{{",
        ]
    )
    resp = run_designer_for_seed(req, client=client, allow_partial=True, max_attempts=2)
    assert len(client.chat.completions.calls) == 2
    assert resp.meta.attempts == 2
    assert resp.meta.accepted == 2
    assert len(resp.candidates) == 2
    assert any("repair unusable" in w for w in resp.meta.warnings)
    assert any("kept prior attempt" in w for w in resp.meta.warnings)


def test_allow_partial_keeps_valid_candidates_when_repair_adds_none() -> None:
    req = make_local_request(n_for_this_seed=3)
    client = FakeClient([
        candidate_batch_json(req, ["CCO", "notasmiles"]),
        candidate_batch_json(req, ["OCC", "notasmiles"]),
    ])
    response = run_designer_for_seed(req, client=client, allow_partial=True)
    assert [candidate.smiles for candidate in response.candidates] == ["CCO"]
    assert response.meta.requested == 3
    assert "partial batch: accepted 1/3" in response.meta.warnings


def test_nomination_survives_validation_and_repair() -> None:
    request = make_local_request(n_for_this_seed=2, nominate_local_candidate=True)
    first = json.loads(candidate_batch_json(request, ["CCO", "invalid"]))
    first["candidates"][0]["designer_nominee"] = True
    second = json.loads(candidate_batch_json(request, ["CCCO"]))
    second["candidates"][0]["designer_nominee"] = True
    client = FakeClient([json.dumps(first), json.dumps(second)])
    response = run_designer_for_seed(request, client=client)
    assert [candidate.designer_nominee for candidate in response.candidates] == [True, False]


# ---------------------------------------------------------------------------
# LangGraph adapter
# ---------------------------------------------------------------------------


def test_designer_node_in_parent_graph() -> None:
    pytest.importorskip("langgraph")
    from langgraph.graph import END, START, StateGraph

    req = make_local_request(n_for_this_seed=3)
    client = FakeClient([candidate_batch_json(req, VALID)])
    node = make_molecular_designer_node(client=client, model="fake-model")

    graph = StateGraph(DesignerNodeState)
    graph.add_node("molecular_designer", node)
    graph.add_edge(START, "molecular_designer")
    graph.add_edge("molecular_designer", END)
    app = graph.compile()

    result = app.invoke({"designer_request": req})
    response = result["designer_response"]
    assert response.seed_id == "E1"
    assert len(response.candidates) == 3
    assert response.meta.attempts == 1
