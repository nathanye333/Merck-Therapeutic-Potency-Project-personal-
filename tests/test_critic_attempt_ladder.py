"""Planner-aligned Critic/Evaluator in-process attempt ladder."""
from types import SimpleNamespace

import pytest

from tests.test_critic_investigation import Scripted, execute, hop, report_for
from tests.test_evaluation import populated
from workflow_controller import critic, critic_investigation as ci, critic_trace
from workflow_controller.state import encode


def test_validate_settings_accepts_planner_ladder():
    settings = critic.validate_settings({
        "model": "qwen3",
        "repair_model": "qwen3-small",
        "max_attempts": 2,
        "enable_thinking": True,
        "reasoning_effort": "medium",
        "max_output_tokens": 4000,
    })
    assert settings["model"] == "qwen3"
    assert settings["repair_model"] == "qwen3-small"
    assert settings["max_attempts"] == 2


def test_apply_attempt_switches_to_repair_model_without_thinking():
    base = ci.request("sys", {"schema": {"title": "Hop"}}, "qwen3", 1000, enable_thinking=True, reasoning_effort="medium")
    settings = critic.validate_settings({
        "model": "qwen3", "repair_model": "qwen3-small", "max_attempts": 2,
        "enable_thinking": True, "reasoning_effort": "medium", "max_output_tokens": 1000,
    })
    first = ci.apply_attempt(base, settings, 1)
    second = ci.apply_attempt(base, settings, 2)
    assert first["model"] == "qwen3" and first["extra_body"] == {"reasoning_effort": "medium"}
    assert second["model"] == "qwen3-small"
    assert second["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}


def test_hop_disables_thinking_while_final_keeps_it():
    settings = critic.validate_settings({
        "model": "qwen3", "repair_model": "qwen3-small", "max_attempts": 2,
        "enable_thinking": True, "reasoning_effort": "medium", "max_output_tokens": 1000,
    })
    recorder = ci.Recorder(SimpleNamespace(), "iid", {"max_hops": 1, "auditor": {
        "model": "qwen3-small", "repair_model": "qwen3-small", "max_attempts": 2,
        "enable_thinking": False, "reasoning_effort": "low", "max_output_tokens": 1000,
    }}, critic_settings=settings)
    hop = recorder.settings_for("hop")
    final = recorder.settings_for("final")
    audit = recorder.settings_for("audit")
    assert hop["enable_thinking"] is False and hop["model"] == "qwen3"
    assert final["enable_thinking"] is True and final["reasoning_effort"] == "medium"
    assert audit["enable_thinking"] is False and audit["model"] == "qwen3-small"
    report = {"molecules": [], "evaluation_id": "e"}
    req = ci.hop_request(report, {}, {}, [], {"max_hops": 1, "max_hop_output_tokens": 500}, settings)
    assert req["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}


def test_invalid_response_retries_with_repair_model(tmp_path):
    failures = {"n": 0}

    def alter(client, title, value, raw):
        if title != "Hop":
            return
        failures["n"] += 1
        if failures["n"] == 1:
            raw["choices"][0]["message"]["content"] = "{"
            return
        raw["choices"][0]["message"]["content"] = encode(hop())

    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report, alter=alter)
        settings = {
            "model": "qwen3",
            "repair_model": "qwen3-small",
            "max_attempts": 2,
            "enable_thinking": True,
            "reasoning_effort": "medium",
            "max_output_tokens": 6000,
        }
        result = ci.run(
            store.db, report, tmp_path, config={"max_hops": 1},
            critic_settings=settings, client=client, mode="replay",
        )
        assert result["status"] == "completed"
        assert [r["model"] for r in client.requests[:2]] == ["qwen3", "qwen3-small"]
        # Hop never uses thinking even when critic.enable_thinking is true.
        assert client.requests[0]["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
        assert client.requests[1]["extra_body"] == {"chat_template_kwargs": {"enable_thinking": False}}
        call = critic_trace.calls_for(store.db, result["investigation_id"])[0]
        attempt = (call["request"] and __import__("json").loads(call["request"]).get("attempt")) or {}
        assert attempt.get("attempt") == 2 and attempt.get("repair") is True


def test_failed_request_still_not_resent_on_resume(tmp_path):
    def alter(client, title, value, raw):
        if title == "Hop":
            raise ConnectionError("transient")

    with populated(tmp_path) as store:
        report = report_for(store, tmp_path)
        client = Scripted(report, alter=alter)
        settings = {
            "model": "qwen3",
            "repair_model": "qwen3-small",
            "max_attempts": 2,
            "enable_thinking": False,
            "max_output_tokens": 6000,
        }
        first = ci.run(
            store.db, report, tmp_path, config={"max_hops": 1},
            critic_settings=settings, client=client, mode="replay",
        )
        assert first["status"] == "incomplete" and first["stop_reason"] == "request_error"
        assert len(client.requests) == 2  # in-process ladder
        second = ci.run(
            store.db, report, tmp_path, config={"max_hops": 1},
            critic_settings=settings, client=client, mode="replay",
        )
        assert second == first
        assert len(client.requests) == 2  # no resume retry
