"""Progress must distinguish new work from recovery without causing extra calls."""
from dataclasses import replace
import json
from unittest.mock import Mock, patch

import pytest

from tests.test_controller import Chemistry, Docker, Predictor, Selector, proposal
from workflow_controller.adapters import FixedGenerator
from workflow_controller.contracts import Components, Measurement, RoundConfig
from workflow_controller.controller import run_round
from workflow_controller.generation import NRPGenerator
from workflow_controller.state import ExperimentStore


@pytest.fixture
def setup():
    config = RoundConfig("progress_test", max_proposals=2, docking_budget=1, docking_batch_size=1)
    components = Components(FixedGenerator([proposal("a"), proposal("bb")]), Chemistry(),
                            Predictor(), Selector(), Docker())
    return config, components


def test_fresh_and_completed_round_progress_preserves_exports(tmp_path, setup):
    config, components = setup
    messages = []
    summary = run_round(config, components, tmp_path, progress=messages.append)
    assert messages[0].startswith("New experiment:")
    titles = ["[1/5] Generation", "[2/5] Chemistry screening", "[3/5] Scoring",
              "[4/5] Candidate selection", "[5/5] Docking"]
    positions = [next(i for i, message in enumerate(messages) if title in message) for title in titles]
    assert positions == sorted(positions)
    assert "fixed proposals; no LLM" in messages[1]
    assert "Docking 1/1 result: completed." in messages

    directory = tmp_path / config.run_id / "round_001"
    before = {p.name: p.read_bytes() for p in directory.glob("*.*")}
    messages.clear()
    with patch.object(components.generator, "generate", side_effect=AssertionError("unexpected generation")), \
            patch.object(components.predictor, "predict", side_effect=AssertionError("unexpected inference")), \
            patch.object(components.docker, "dock", side_effect=AssertionError("unexpected docking")):
        assert run_round(config, components, tmp_path, progress=messages.append) == summary
    assert messages[0].startswith("Loading saved results:")
    assert "No new LLM calls, scoring, or docking" in messages[1]
    assert "from the saved round" in messages[1]
    assert not any("running..." in message for message in messages)
    assert before == {p.name: p.read_bytes() for p in directory.glob("*.*")}


def test_progress_is_silent_for_library_callers(tmp_path, setup, capsys):
    run_round(*setup, tmp_path)
    assert capsys.readouterr() == ("", "")


def test_interrupted_docking_reports_recovery_without_new_calculation(tmp_path, setup):
    config, components = setup
    components.docker.interrupt = "A"
    components.docker.save_before_interrupt = True
    with pytest.raises(KeyboardInterrupt):
        run_round(config, components, tmp_path)
    messages = []
    summary = run_round(config, components, tmp_path, progress=messages.append)
    assert summary["status"] == "completed"
    assert messages[0].startswith("Resuming unfinished round:")
    assert any("Generation" in m and "using saved results" in m for m in messages)
    assert "Docking: recovering a reserved attempt; no new calculation." in messages
    assert components.docker.calls == ["A"]
    assert not any("Starting a new" in m for m in messages)


def test_failed_docking_is_not_reported_as_success(tmp_path, setup):
    config, components = setup
    components.docker.fail = "A"
    messages = []
    summary = run_round(config, components, tmp_path, progress=messages.append)
    assert summary["status"] == "completed_with_errors"
    assert "Docking 1/1 result: failed." in messages
    assert messages[-1] == "Round finished: completed_with_errors."


def test_nrp_attempt_count_excludes_replayed_response(tmp_path, setup):
    config, components = setup
    messages = []
    payload = {"id": "progress-test", "model": "test-nrp", "usage": {"total_tokens": 12},
               "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                   "proposals": [proposal("a"), proposal("bb")],
               })}}]}
    client = Mock()
    def create(**kwargs):
        # The user sees the active stage before the actual network boundary.
        assert any("Generation (NRP LLM:" in m and "running..." in m for m in messages)
        return Mock(model_dump=Mock(return_value=payload))
    client.chat.completions.create.side_effect = create
    components = replace(components, generator=NRPGenerator(client=client))
    original = ExperimentStore.set_stage
    def interrupt(self, rid, name, status, value):
        if name == "generation" and status == "completed":
            raise KeyboardInterrupt()
        return original(self, rid, name, status, value)
    with patch.object(ExperimentStore, "set_stage", interrupt), pytest.raises(KeyboardInterrupt):
        run_round(config, components, tmp_path, progress=messages.append)
    assert "New NRP request attempts this invocation: 1." in messages
    messages.clear()
    summary = run_round(config, components, tmp_path, progress=messages.append)
    assert summary["status"] == "completed"
    assert "New NRP request attempts this invocation: 0." in messages
    client.chat.completions.create.assert_called_once()


def test_team_repair_reports_both_new_nrp_attempts(tmp_path, setup):
    from tests.test_team_integration import completion
    from workflow_controller.team_generation import TeamGenerator
    from workflow_controller.team_scoring import TeamChemistry
    config, components = setup
    chemistry = TeamChemistry({"min_mw": 40})
    client = Mock()
    client.chat.completions.create.side_effect = [completion(["invalid"]), completion(["CCO", "CCCO"])]
    components = replace(components, chemistry=chemistry,
                         generator=TeamGenerator(chemistry, client=client, max_attempts=2))
    messages = []
    summary = run_round(replace(config, seeds=("c1ccccc1",)), components, tmp_path, progress=messages.append)
    assert summary["status"] == "completed"
    assert "New NRP request attempts this invocation: 2." in messages
    assert client.chat.completions.create.call_count == 2


def test_batch_score_recovery_announces_saved_batch(tmp_path, setup):
    config, components = setup
    predictor = Mock(signature={"backend": "test_batch"})
    predictor.predict_many.return_value = [Measurement(-1, "F2", "kcal/mol"), Measurement(-2, "F2", "kcal/mol")]
    components = replace(components, predictor=predictor)
    original = ExperimentStore.set_stage
    def interrupt(self, rid, name, status, value):
        if name.startswith("prediction:") and status == "completed":
            raise KeyboardInterrupt()
        return original(self, rid, name, status, value)
    with patch.object(ExperimentStore, "set_stage", interrupt), pytest.raises(KeyboardInterrupt):
        run_round(config, components, tmp_path)
    messages = []
    assert run_round(config, components, tmp_path, progress=messages.append)["status"] == "completed"
    assert "Scoring batch (2 molecules): using saved results." in messages
    predictor.predict_many.assert_called_once()


def test_new_round_resets_docking_budget_and_runs_generation(tmp_path, setup):
    config, components = setup
    config = replace(config, docking_budget_scope="round")
    run_round(config, components, tmp_path)
    messages = []
    assert run_round(replace(config, round_id=2), components, tmp_path, progress=messages.append)["status"] == "completed"
    # A was docked in R1; previously undocked BB is eligible in R2.
    assert components.docker.calls == ["A", "BB"]
    assert messages[0].startswith("New round:")
    assert any("[1/5]" in m for m in messages)
    assert not any("budget exhausted; skipping generation" in m for m in messages)


def test_cli_enables_flushed_progress_on_stderr(tmp_path, setup, capsys):
    from workflow_controller.__main__ import main
    config, components = setup
    with patch("sys.argv", ["workflow_controller", "--config", "unused.json"]), \
            patch("workflow_controller.__main__.load_config", return_value=(config, components, tmp_path)), \
            patch("workflow_controller.__main__.load_analysis", return_value=None):
        assert main() == 0
        first = capsys.readouterr()
        assert "Checking configuration" in first.err and "NEW EXPERIMENT" in first.err
        assert "COMPLETED" in first.err and first.out == ""
        assert main() == 0
        resumed = capsys.readouterr()
        assert "LOADING SAVED RESULTS" in resumed.err and "No new LLM calls" in resumed.err
        assert "NRP LLM" not in resumed.err
