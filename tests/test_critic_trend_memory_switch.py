from workflow_controller.evaluation import build_evaluator
import json

import pytest

from tests.test_evaluation import populated
from workflow_controller import critic_investigation as ci
from workflow_controller import critic_tools as ct
from workflow_controller.critic import evidence_for


def test_critic_trend_memory_can_be_disabled():
    evaluator = build_evaluator({
        "method": "exploratory_pareto",
        "use_trend_memory": False,
    })

    assert evaluator.use_trend_memory is False


def test_critic_trend_memory_defaults_to_enabled():
    evaluator = build_evaluator({
        "method": "exploratory_pareto",
    })

    assert evaluator.use_trend_memory is True


@pytest.mark.parametrize("enabled", [False, True])
def test_trend_memory_switch_controls_critic_evidence(
    tmp_path, monkeypatch, enabled
):
    captured = []

    # Replace the actual Critic run with a local test double.
    # No real LLM API calls are made.
    def fake_critic_run(
        db, report, directory, *, config, critic_settings, **kwargs
    ):
        available = evidence_for(report)
        visible = ct.initial_evidence(available)

        request = ci.final_request(
            visible, [], critic_settings, report
        )

        payload = json.loads(
            request["messages"][1]["content"]
        )

        captured.append({
            "available": available,
            "visible": payload["evidence"],
            "system": request["messages"][0]["content"],
        })

        return {"status": "skipped"}

    monkeypatch.setattr(ci, "run", fake_critic_run)

    evaluator = build_evaluator({
        "method": "exploratory_pareto",
        "critic": {
            "model": "qwen3-small",
            "max_output_tokens": 6000,
        },
        "context": {},
        "investigation": {"max_hops": 0},
        "critic_interval": 1,
        "use_trend_memory": enabled,
    })

    with populated(tmp_path) as store:
        result = evaluator.run(
            store.db,
            1,
            tmp_path / "round_001",
        )

    # Critic must still run in both conditions.
    assert len(captured) == 1
    assert not result.get("critic_skipped", False)

    # Trend Memory visibility must follow the switch.
    evidence = captured[0]["visible"]
    assert ("context:trend_packet" in evidence) is enabled

    # Trend-specific instructions should also follow the switch.
    system = captured[0]["system"]
    assert ("Trend Critic (interval review)" in system) is enabled

    if enabled:
        packet = evidence["context:trend_packet"]["data"]
        assert "goal_kpis" in packet
        assert "edit_trends" in packet
        assert "lineage_history" in packet
