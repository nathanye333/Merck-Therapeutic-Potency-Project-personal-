import json

from workflow_controller import critic_investigation as ci
from workflow_controller import critic_tools as ct


def test_trend_data_reaches_final_critic():
    trend = {
        "addendum": "Assess cross-round trends.",
        "data": {
            "goal_kpis": {
                "n_lineages": 3,
            },
        },
    }

    evidence = {
        "policy": {"source": "test"},
        "context:trend_packet": trend,
    }

    report = {
        "molecules": [],
        "critic_context": {
            "evidence": evidence,
        },
    }

    visible = ct.initial_evidence(evidence)

    req = ci.final_request(
        visible,
        [],
        {
            "model": "qwen3-small",
            "max_output_tokens": 6000,
        },
        report,
    )

    payload = json.loads(req["messages"][1]["content"])

    # The existing code already passes the instructions.
    assert "Assess cross-round trends." in req["messages"][0]["content"]

    # But does the Critic receive the actual trend data?
    assert (
        payload["evidence"]["context:trend_packet"]["data"]
        ["goal_kpis"]["n_lineages"] == 3
    )