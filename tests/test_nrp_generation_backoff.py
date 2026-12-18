import pytest

from workflow_controller.nrp_generation_backoff import run_designer_with_backoff
from workflow_controller.state import write_json


@pytest.mark.parametrize("failures", [2, 3])
def test_backoff_retries_only_failed_workers_after_majority_failure(tmp_path, monkeypatch, failures):
    from workflow_controller import nrp_generation_backoff

    waits = []
    monkeypatch.setattr(nrp_generation_backoff.time, "sleep", waits.append)
    sent = []
    calls = 0

    def generate():
        nonlocal calls
        calls += 1
        for i in range(4):
            worker = tmp_path / f"worker_{i + 1:03d}"
            attempt = worker / "attempt_01"
            attempt.mkdir(parents=True, exist_ok=True)
            request = attempt / "request.json"
            if request.exists():
                continue
            sent.append((calls, i))
            write_json(request, {})
            if i < failures and calls < 3:
                write_json(attempt / "error.json", {"error_type": "APITimeoutError"})
                proposals = []
            else:
                write_json(attempt / "response.json", {"usage": {"total_tokens": 1}})
                proposals = [{"smiles": "CC"}]
            write_json(worker / "designer_response.json", {"candidates": proposals})
        return {}

    result = run_designer_with_backoff(tmp_path, generate, notify=lambda _: None)
    if failures == 2:
        assert calls == 1 and not waits
        return
    assert calls == 3
    assert waits == pytest.approx([15, 30], abs=1)
    assert [i for wave, i in sent if wave > 1] == [0, 1, 2] * 2
    assert result["usage"]["api_calls"] == 10
    assert result["usage"]["tokens"] == {"total_tokens": 4}
    assert (tmp_path / "backoff_01" / "worker_001" / "attempt_01" / "error.json").is_file()
