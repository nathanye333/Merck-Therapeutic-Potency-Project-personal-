"""Highlight-reel Critic scorecard selection."""
from workflow_controller.critic import response_schema, validate_response
from workflow_controller.critic_scorecard import highlight_scorecard, settings
from workflow_controller.state import encode


def _row(row_id, *, status="complete", pareto="dominated", docking=None, qed=0.5, sa=3.0,
         vs_seed=None, role="candidate"):
    return {
        "row_id": row_id,
        "label": row_id,
        "molecule_id": "mol_" + row_id,
        "smiles": "C",
        "role": role,
        "evaluation_status": status,
        "metrics": {
            "docking_score": docking,
            "qed": qed,
            "sa_score": sa,
            "predicted_pic50": None,
        },
        "potency_use": "unavailable",
        "pareto_status": pareto,
        "dominated_by": ["other"] if pareto == "dominated" else [],
        "docking_vs_seed": vs_seed,
        "pic50_vs_seed": None,
        "warnings": ["pIC50 unavailable or incompatible", "extra warning dropped"],
        "review_reason": "test",
    }


def _report(molecules):
    candidates = [m for m in molecules if m["role"] == "candidate"]
    return {
        "round_id": 1,
        "evaluation_id": "evaluation_test",
        "policy": {"version": 1},
        "conclusion": "Computational trade-offs only. Experimental potency improvement is not established.",
        "limitations": ["pIC50 does not participate in this shortlist."],
        "validation": None,
        "potency_model": None,
        "molecules": molecules,
        "counts": {
            "candidates": len(candidates),
            "complete": sum(m["evaluation_status"] == "complete" for m in candidates),
            "candidate_shortlist": sum(m["pareto_status"] == "on_front" for m in candidates),
            "references": sum(m["role"] == "seed_reference" for m in molecules),
        },
        "input_snapshot": {"round_id": 1, "molecules": molecules},
    }


def test_settings_defaults_and_full_escape():
    assert settings(None)["scorecard"] == "highlight"
    assert settings({"scorecard": "full"})["scorecard"] == "full"


def test_highlight_keeps_seed_front_dominated_worst_failed_and_negative_vs_seed():
    molecules = [
        _row("seed_reference", role="seed_reference", status="complete", pareto="unavailable", docking=-9.0),
        _row("front_a", pareto="on_front", docking=-12.0, qed=0.4),
        _row("front_b", pareto="on_front", docking=-11.5, qed=0.7),
        _row("dom_good", pareto="dominated", docking=-11.0),  # dominated docked -> keep
        _row("mid_1", pareto="dominated", docking=-10.0),
        _row("mid_2", pareto="dominated", docking=-9.5),
        _row("mid_3", pareto="dominated", docking=-9.0),
        _row("mid_4", pareto="dominated", docking=-8.5),
        _row("worstish", pareto="dominated", docking=-7.0),  # among worst-k after dom kept
        _row("fail_1", status="incomplete", pareto="unavailable", docking=None),
        _row("fail_2", status="incomplete", pareto="unavailable", docking=None),
        _row("worse_seed", pareto="dominated", docking=-8.0, vs_seed=-1.5),
        _row("excluded", status="excluded", pareto="unavailable", docking=None),
    ]
    # mid_* are complete dominated docked — plan includes ALL dominated docked.
    view = highlight_scorecard(_report(molecules))
    ids = {m["row_id"] for m in view["molecules"]}
    assert "seed_reference" in ids
    assert {"front_a", "front_b"} <= ids
    assert "dom_good" in ids
    assert "fail_1" in ids and "fail_2" in ids
    assert view["highlight"]["mode"] == "highlight"
    assert view["highlight"]["full_candidates"] == 12
    assert view["highlight"]["omitted"] >= 1
    assert "excluded" in view["highlight"]["omitted_by_bucket"]["other"]
    assert any("highlight reel" in line for line in view["limitations"])
    # Compacted warnings keep at most two entries.
    front = next(m for m in view["molecules"] if m["row_id"] == "front_a")
    assert len(front["warnings"]) <= 2


def test_full_mode_keeps_every_candidate():
    molecules = [_row(f"c{i}", docking=-10 + i * 0.1) for i in range(8)]
    view = highlight_scorecard(_report(molecules), {"scorecard": "full"})
    assert view["highlight"]["mode"] == "full"
    assert view["highlight"]["included"] == 8
    assert view["highlight"]["omitted"] == 0
    assert len([m for m in view["molecules"] if m["role"] == "candidate"]) == 8


def test_critic_schema_and_validation_use_highlight_candidates_only():
    molecules = [
        _row("front_a", pareto="on_front", docking=-12.0),
        _row("mid_pack", pareto="dominated", docking=-9.0),
        _row("fail_1", status="incomplete", pareto="unavailable", docking=None),
    ]
    # Force a tiny reel: no dominated-docked flood; worst_k=0 so mid_pack omitted if we
    # don't treat it specially — but dominated docked ARE included by policy.
    view = highlight_scorecard(_report(molecules), {"worst_k": 0, "failed_k": 1, "negative_vs_seed_k": 0})
    candidate_ids = [m["row_id"] for m in view["molecules"] if m["role"] == "candidate"]
    assert "front_a" in candidate_ids
    assert "fail_1" in candidate_ids
    assert "mid_pack" in candidate_ids  # dominated docked always kept
    schema = response_schema(view)
    assert schema["properties"]["candidates"]["minItems"] == len(candidate_ids)
    payload = {
        "outcome": "exploratory_only",
        "findings": [{
            "category": "reliability",
            "text": "Highlight reel only.",
            "evidence_ids": ["policy", "molecule:front_a"],
        }],
        "candidates": [{
            "row_id": rid,
            "action": "investigate" if rid == "front_a" else "deprioritize",
            "rationale": "Fixture.",
            "evidence_ids": ["molecule:" + rid],
        } for rid in candidate_ids],
        "next_steps": [{
            "action": "propose_next_round",
            "rationale": "Continue from the highlight reel.",
            "evidence_ids": ["policy"],
        }],
    }
    # Build evidence as Critic would see it.
    evidence = {"policy": view["policy"], "round": {"counts": view["counts"],
                "conclusion": view["conclusion"], "limitations": view["limitations"]},
                "validation": {"model_id": None, "deployment_status": None,
                               "metrics": "Validation details unavailable",
                               "publication_protocol": "Separate fixed frozen single-model stress test, not the deployed ensemble."}}
    for row in view["molecules"]:
        evidence["molecule:" + row["row_id"]] = row
    validated = validate_response(encode(payload), view, evidence)
    assert {c["row_id"] for c in validated["candidates"]} == set(candidate_ids)
