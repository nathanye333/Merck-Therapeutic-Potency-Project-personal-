"""Exercise Planner request reservations and parsing without network access."""
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from strategy_planner.planner import run_planner
from tests.test_strategy_planner import make_request
from workflow_controller.planner_calls import RecordedPlannerClient
from workflow_controller.planning import scorecard_from_analysis


def reply(text, finish="stop"):
    payload = {"id": "offline-reply", "model": "offline-model", "usage": {"total_tokens": 30},
               "choices": [{"finish_reason": finish, "message": {"content": text}}]}
    return SimpleNamespace(model_dump=lambda **kwargs: payload)


@pytest.mark.parametrize("finish", ["stop", "length"])
def test_parse_repair_is_counted_and_replayed(tmp_path, finish):
    request = make_request()
    soft = json.dumps({
        "stance": "diversify",
        "focus_lineage_ids": [],
        "avoid_lineage_ids": [],
        "knob_deltas": {"backtrack_max_fraction": 0.7},
        "rationale_short": "ok",
    })
    client = Mock()
    client.chat.completions.create.side_effect = [reply("{", finish), reply(soft)]
    for _ in range(2):
        recorded = RecordedPlannerClient(tmp_path, client=client, max_attempts=2)
        result = run_planner(request, client=recorded, max_attempts=2)
        assert result.meta["source"] == "rules_llm_soft" and result.meta["attempts"] == 2
        assert result.meta["soft_knob_proposal"]["stance"] == "diversify"
        assert recorded.usage()["api_calls"] == 2
        assert recorded.usage()["tokens"] == {"total_tokens": 60}
    assert client.chat.completions.create.call_count == 2
    assert client.chat.completions.create.call_args.kwargs["max_tokens"] == 6000


def test_retriable_transport_retries_then_keeps_rules_draft(tmp_path):
    """APITimeout/5xx must retry via run_planner, then keep rules draft — not abort."""
    class APITimeoutError(Exception):
        pass

    client = Mock()
    client.chat.completions.create.side_effect = APITimeoutError("timed out")
    recorded = RecordedPlannerClient(tmp_path, client=client, max_attempts=2)
    result = run_planner(make_request(), client=recorded, max_attempts=2)
    assert result.meta["source"] == "rules"
    assert client.chat.completions.create.call_count == 2
    assert recorded.usage()["api_calls"] == 2 and recorded.usage()["tokens"] is None
    # Orphaned reserved attempts must not be resent on resume.
    with pytest.raises(RuntimeError, match="no automatic retry"):
        run_planner(make_request(), client=RecordedPlannerClient(tmp_path, client=client))
    assert client.chat.completions.create.call_count == 2


@pytest.mark.parametrize("failure", [RuntimeError("SECRET"), KeyboardInterrupt()])
def test_missing_response_stops_and_is_never_resent(tmp_path, failure):
    client = Mock()
    client.chat.completions.create.side_effect = failure
    recorded = RecordedPlannerClient(tmp_path, client=client)
    with pytest.raises(KeyboardInterrupt if isinstance(failure, KeyboardInterrupt) else RuntimeError):
        run_planner(make_request(), client=recorded)
    with pytest.raises(RuntimeError, match="no automatic retry"):
        run_planner(make_request(), client=RecordedPlannerClient(tmp_path, client=client))
    assert client.chat.completions.create.call_count == 1
    assert recorded.usage()["api_calls"] == 1 and recorded.usage()["tokens"] is None
    assert not recorded.usage()["token_usage_complete"]
    assert "SECRET" not in "".join(p.read_text() for p in tmp_path.rglob("*.json"))


def test_changed_request_and_attempt_overflow_are_blocked(tmp_path):
    client = Mock()
    client.chat.completions.create.return_value = reply("{}")
    recorded = RecordedPlannerClient(tmp_path, client=client, max_attempts=1)
    recorded.create(model="one", messages=[])
    with pytest.raises(RuntimeError, match="attempt budget"):
        recorded.create(model="one", messages=[])
    with pytest.raises(RuntimeError, match="differs"):
        RecordedPlannerClient(tmp_path, client=client).create(model="two", messages=[])
    assert client.chat.completions.create.call_count == 1


def test_configured_env_is_used_only_on_first_request(tmp_path, monkeypatch):
    client = Mock()
    client.chat.completions.create.return_value = reply("{}")
    loader = Mock(return_value=client)
    monkeypatch.setattr("molecular_designer.designer.load_nrp_client", loader)
    env_path = tmp_path/'configured.env'
    for _ in range(2):
        RecordedPlannerClient(tmp_path, env_file=env_path).create(model="one", messages=[])
    loader.assert_called_once_with(env_path, key_name="NRP_LLM_API_KEY")
    assert client.chat.completions.create.call_count == 1


def test_scorecard_reads_current_analysis_and_preserves_zero():
    scorecard = scorecard_from_analysis({
        "funnel": {"validity_rate": 0.0, "docked_ok": 0},
        "parent_improvement": {"mean_delta": 0.0},
        "novelty": {"docked_this_round": {"fraction_novel_exact": 0.0}},
    })
    assert scorecard.validity == scorecard.novelty_rate == scorecard.mean_parent_relative_improvement == 0.0
    assert scorecard.n_docked == 0


@pytest.mark.parametrize("attempts", [1, 2])
def test_hard_deadline_records_failure_and_replays_without_resending(tmp_path, monkeypatch, attempts):
    from threading import Event

    from workflow_controller import nrp_llm_semaphore

    release = Event()
    monkeypatch.setenv("NRP_LLM_MAX_CONCURRENT", "0")
    monkeypatch.setattr(nrp_llm_semaphore, "nrp_llm_call_timeout_s", lambda: 0.25)
    client = Mock()
    client.chat.completions.create.side_effect = lambda **_: release.wait()
    request = make_request()
    try:
        recorded = RecordedPlannerClient(tmp_path, client=client, max_attempts=attempts)
        result = run_planner(request, client=recorded, max_attempts=attempts)
        assert result.meta["source"] == "rules"
        assert result.meta["llm_soft_failure_reasons"] == ["NRP transport error: TimeoutError"]
        for i in range(1, attempts + 1):
            path = tmp_path / f"attempt_{i:02d}"
            assert (path / "request.json").is_file()
            assert json.loads((path / "error.json").read_text())["error_type"] == "TimeoutError"
            assert not (path / "response.json").exists()

        replay = RecordedPlannerClient(tmp_path, client=client, max_attempts=attempts)
        assert run_planner(request, client=replay, max_attempts=attempts) == result
        assert client.chat.completions.create.call_count == attempts
    finally:
        release.set()
