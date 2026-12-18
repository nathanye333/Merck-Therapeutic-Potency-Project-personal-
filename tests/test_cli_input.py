"""Interactive reruns must launch fresh work deliberately and remain resumable."""
from contextlib import nullcontext
from dataclasses import replace
from io import StringIO
import json
import shlex
import sys
from unittest.mock import Mock

import pytest
from rich.console import Console

from tests.test_controller import proposal
from tests.test_progress import setup
from workflow_controller.__main__ import _fresh_run, main
from workflow_controller.controller import run_round
from workflow_controller.generation import NRPGenerator
from workflow_controller.terminal import TerminalOutput


class Terminal(StringIO):
    def isatty(self):
        return True


@pytest.fixture
def cli(tmp_path, setup, monkeypatch):
    config, components = setup
    client = Mock()
    payload = {"id": "mock-nrp", "model": "mock-model", "usage": {"total_tokens": 12},
               "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({
                   "proposals": [proposal("a"), proposal("bb")],
               })}}]}
    client.chat.completions.create.return_value = Mock(model_dump=Mock(return_value=payload))
    components = replace(components, generator=NRPGenerator(client=client))
    path = tmp_path / "my config.json"
    path.write_text('{"untouched": true}')
    monkeypatch.setattr("workflow_controller.__main__.load_config", lambda *args: (config, components, tmp_path))
    monkeypatch.setattr("workflow_controller.__main__.load_analysis", lambda *args: None)
    stream = Terminal()
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setattr("workflow_controller.__main__.terminal_stream", lambda: nullcontext(stream))
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys, "argv", ["workflow_controller", "--config", str(path)])
    return config, components, client, path, stream


def test_menu_starts_separate_experiments_after_loading_saved_results(cli, tmp_path, monkeypatch):
    config, components, client, path, stream = cli
    run_round(config, components, tmp_path)
    old_files = {p: p.read_bytes() for p in (tmp_path / config.run_id / "round_001").glob("*.*")}
    answers = iter(["invalid", "n", "n", ""])
    monkeypatch.setattr("builtins.input", lambda *args: next(answers))
    assert main() == 0
    assert client.chat.completions.create.call_count == 3  # saved original + two deliberate new batches
    assert len(components.docker.calls) == 3
    new_runs = list(tmp_path.glob(f"{config.run_id}_*"))
    assert len(new_runs) == 2
    for directory in new_runs:
        summary = json.loads((directory / "round_001/summary.json").read_text())
        assert summary["generation_usage"]["api_calls"] == 1
        assert summary["budget"] == {
            "limit": 1, "used": 1, "remaining": 0, "unit": "docking_attempts", "scope": "run",
        }
        assert f"--run-id {directory.name} --round-id 1 --no-input" in stream.getvalue()
    assert old_files == {p: p.read_bytes() for p in old_files}
    assert path.read_text() == '{"untouched": true}'
    assert "LOADING SAVED RESULTS" in stream.getvalue()
    assert stream.getvalue().count("NEW EXPERIMENT") == 2
    assert "Type n for a new experiment" in stream.getvalue()


def test_new_run_flag_resets_round_and_prints_a_working_resume_command(cli, tmp_path, monkeypatch):
    config, components, client, path, stream = cli
    monkeypatch.setattr("workflow_controller.__main__.load_config",
                        lambda *args: (replace(config, round_id=5), components, tmp_path))
    sys.argv.extend(["--new-run", "--no-input"])
    assert main() == 0
    directory, = tmp_path.glob(f"{config.run_id}_*")
    assert (directory / "round_001/summary.json").is_file()
    assert not (directory / "round_005").exists()
    command = next(line for line in stream.getvalue().splitlines() if " -m workflow_controller " in line)
    tokens = shlex.split(command)
    assert tokens[tokens.index("--config") + 1] == str(path)  # filenames with spaces survive copy/paste
    monkeypatch.setattr(sys, "argv", ["workflow_controller", *tokens[3:]])
    assert main() == 0
    assert "LOADING SAVED RESULTS" in stream.getvalue()
    client.chat.completions.create.assert_called_once()
    assert len(components.docker.calls) == 1
    assert len(list(tmp_path.glob(f"{config.run_id}_*"))) == 1


@pytest.mark.parametrize("disable", ["--json", "--no-input", "stdin", "stdout", "stderr"])
def test_scripts_and_explicit_flags_never_prompt(cli, monkeypatch, capsys, disable):
    _, _, client, _, stream = cli
    if disable.startswith("--"):
        sys.argv.append(disable)
    else:
        handle = stream if disable == "stderr" else getattr(sys, disable)
        monkeypatch.setattr(handle, "isatty", lambda: False)
    monkeypatch.setattr(TerminalOutput, "next_batch", lambda *args: pytest.fail("unexpected input prompt"))
    assert main() == 0
    client.chat.completions.create.assert_called_once()
    if disable == "--json":
        assert json.loads(capsys.readouterr().out)["status"] == "completed"


def test_interrupted_new_run_keeps_its_id_and_does_not_offer_more_work(cli, tmp_path, monkeypatch):
    _, _, client, _, stream = cli
    client.chat.completions.create.side_effect = KeyboardInterrupt()
    sys.argv.append("--new-run")
    monkeypatch.setattr(TerminalOutput, "next_batch", lambda *args: pytest.fail("prompt after interrupt"))
    assert main() == 130
    assert "Use the load/resume command above" in stream.getvalue()
    command = next(line for line in stream.getvalue().splitlines() if " -m workflow_controller " in line)
    monkeypatch.setattr(sys, "argv", ["workflow_controller", *shlex.split(command)[3:]])
    assert main() == 1  # Unknown request outcome is not retried, even with a saved resume command.
    client.chat.completions.create.assert_called_once()
    assert len(list(tmp_path.glob("*/state.sqlite"))) == 1


@pytest.mark.parametrize("answer", ["", EOFError(), KeyboardInterrupt()])
def test_menu_exit_does_not_start_work_and_shows_team_request_limits(setup, monkeypatch, answer):
    config, _ = setup
    stream = StringIO()
    display = TerminalOutput(stream, console=Console(file=stream, width=80, color_system=None))
    response = Mock(side_effect=answer) if isinstance(answer, BaseException) else Mock(return_value=answer)
    monkeypatch.setattr("builtins.input", response)
    assert not display.next_batch(replace(config, seeds=("CCO", "CCCO")),
                                  {"backend": "team_molecular_designer_v1", "model": "qwen3-small",
                                   "max_attempts_per_seed": 2})
    assert "up to 4 new request(s)" in stream.getvalue()
    assert "Docking budget per run: 1" in stream.getvalue()


def test_fixed_proposals_menu_does_not_claim_new_molecules_or_llm_calls(setup, monkeypatch):
    config, components = setup
    stream = StringIO()
    monkeypatch.setattr("builtins.input", lambda *args: "n")
    assert TerminalOutput(stream).next_batch(config, components.generator.signature)
    assert "Evaluate supplied proposals again" in stream.getvalue()
    assert "no LLM calls or new molecules" in stream.getvalue()
    assert "Generate another batch" not in stream.getvalue()


def test_fresh_ids_fit_validation_and_skip_existing_directories(setup, tmp_path, monkeypatch):
    config, _ = setup
    config = replace(config, run_id="a" * 80)
    (tmp_path / f"{'a' * 67}_{'b' * 12}").mkdir()
    monkeypatch.setattr("workflow_controller.__main__.uuid4", Mock(side_effect=[Mock(hex="b" * 32), Mock(hex="c" * 32)]))
    fresh = _fresh_run(config, tmp_path)
    assert len(fresh.run_id) == 80 and fresh.run_id.endswith("c" * 12)
    assert fresh.round_id == 1


@pytest.mark.parametrize("flags", [["--new-run", "--run-id", "named"], ["--new-run", "--round-id", "2"]])
def test_conflicting_run_flags_fail_before_generation(cli, monkeypatch, flags):
    _, _, client, _, _ = cli
    sys.argv.extend(flags)
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 2
    client.chat.completions.create.assert_not_called()


@pytest.mark.parametrize("flags", [["--run-id", ""], ["--round-id", "0"]])
def test_invalid_run_overrides_do_not_fall_back_to_the_configured_run(cli, flags):
    _, _, client, _, stream = cli
    sys.argv.extend(flags)
    assert main() == 1
    assert "ValueError" in stream.getvalue()
    client.chat.completions.create.assert_not_called()
