"""Console modes must preserve results, show failures, and capture subprocess noise."""
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from rich.console import Console

from tests.test_progress import setup
from workflow_controller.__main__ import main
from workflow_controller.terminal import TerminalOutput, capture_diagnostics, save_diagnostics


@pytest.mark.parametrize("mode", ["compact", "verbose", "json"])
def test_cli_modes_keep_library_noise_out_of_compact_and_json(tmp_path, setup, monkeypatch, capfd, mode):
    config, components = setup
    original = components.predictor.predict

    def noisy_predict(smiles):
        print("python-diagnostic")
        os.write(2, b"native-diagnostic\n")
        subprocess.run([sys.executable, "-c", "print('child-diagnostic')"], check=True)
        return original(smiles)

    monkeypatch.setattr(components.predictor, "predict", noisy_predict)
    monkeypatch.setattr("workflow_controller.__main__.load_config", lambda *args: (config, components, tmp_path))
    monkeypatch.setattr("workflow_controller.__main__.load_analysis", lambda *args: None)
    flags = [] if mode == "compact" else [f"--{mode}"]
    monkeypatch.setattr(sys, "argv", ["workflow_controller", "--config", "unused.json", *flags])
    assert main() == 0
    output = capfd.readouterr()
    directory = tmp_path / config.run_id / "round_001"
    saved = json.loads((directory / "summary.json").read_text())
    if mode == "json":
        assert json.loads(output.out) == saved  # no progress or library output contaminates stdout
        assert "NEW EXPERIMENT" not in output.err
    else:
        assert "COMPLETED" in output.err
    if mode == "verbose":
        assert all(word in output.out + output.err for word in ("python-diagnostic", "native-diagnostic", "child-diagnostic"))
        assert not list(directory.glob("logs/*.log"))
    else:
        assert not any(word in output.out + output.err for word in ("python-diagnostic", "native-diagnostic", "child-diagnostic"))
        logs = list(directory.glob("logs/*.log"))
        assert len(logs) == 1
        assert all(word in logs[0].read_text() for word in ("python-diagnostic", "native-diagnostic", "child-diagnostic"))


def test_diagnostic_capture_restores_streams_on_interrupt(tmp_path, capfd):
    with pytest.raises(KeyboardInterrupt):
        with capture_diagnostics() as path:
            print("inside-python")
            os.write(2, b"inside-native\n")
            raise KeyboardInterrupt()
    print("after-python")
    os.write(2, b"after-native\n")
    output = capfd.readouterr()
    assert output.out == "after-python\n" and output.err == "after-native\n"
    saved = save_diagnostics(path, tmp_path)
    assert "inside-python" in saved.read_text() and "inside-native" in saved.read_text()


def test_result_card_matches_prediction_by_molecule_and_fits_narrow_terminals(tmp_path):
    # The top predicted molecule was excluded: its -9 score must not be paired with the docked one.
    measurement = {"score": -8.4, "endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize"}
    (tmp_path / "candidates.json").write_text(json.dumps([
        {"candidate_id": "excluded", "prediction": {**measurement, "score": -9}},
        {"candidate_id": "docked", "prediction": {**measurement, "score": -8.191}},
    ]))
    summary = {"status": "completed", "is_synthetic": False, "compute_seconds_recorded": 46.9,
               "counts": {"proposed": 4, "valid_proposals": 4, "predicted": 4, "docking_succeeded": 1},
               "best_predicted": {"candidate_id": "excluded"},
               "best_docked_this_round": {"candidate_id": "docked", "measurement": measurement},
               "generation_usage": {"api_calls": 1, "tokens": {"total_tokens": 1326}},
               "budget": {"limit": 1, "used": 1, "remaining": 0}}
    analysis = {"selection": {"excluded": [{"candidate_id": "excluded", "reasons": ["not_dockable:embedding_failed"]}]}}
    stream = StringIO()
    console = Console(file=stream, width=46, color_system=None)
    display = TerminalOutput(stream, console=console)
    display.event("", kind="run", heading="Loading saved results", run_id="test", round_id=1, saved=True)
    display.finish(summary, tmp_path, analysis=analysis)
    text = stream.getvalue()
    assert "-8.191" in text and "-8.400" in text and "-9.000" not in text
    assert "No new LLM calls" in text and "SAVED TOTALS" in text
    assert "3D embedding failed" in " ".join(text.split())
    assert "\x1b" not in text
    assert max(len(line) for line in text.splitlines()) <= 46


def test_failed_dock_has_no_success_marker():
    stream = StringIO()
    display = TerminalOutput(stream, console=Console(file=stream, color_system=None))
    display.event("", kind="docking", total=1)
    display.event("", kind="stage", stage="docking:one", state="done", seconds=1.0,
                  payload={"status": "failed", "error_type": "TimeoutError"})
    assert "0 succeeded" in stream.getvalue() and "1 failed" in stream.getvalue()
    assert display.rows["Docking"]["state"] == "failed"
    assert display.problems == ["Docking: TimeoutError"]


def test_interactive_dashboard_updates_and_restores_the_cursor():
    stream = StringIO()
    console = Console(file=stream, width=80, force_terminal=True, color_system="standard",
                      _environ={"TERM": "xterm-256color"})
    display = TerminalOutput(stream, console=console)
    display.event("", kind="run", heading="New experiment", run_id="preview", round_id=1, saved=False)
    try:
        assert display.live is not None
        display.event("", kind="stage", stage="planning", state="running", detail="NRP planner · qwen3")
        display.event(
            "",
            kind="stage",
            stage="planning",
            state="done",
            seconds=12.5,
            payload={"workers": [{}] * 10, "meta": {"source": "llm"}},
        )
        display.event("", kind="stage", stage="generation", state="running", detail="NRP LLM")
        display.event("", kind="usage", calls=1)
        display.event("", kind="stage", stage="generation", state="done", seconds=2.0,
                      payload={"proposals": [{}, {}, {}, {}]})
    finally:
        display.stop()
    text = stream.getvalue()
    assert "NEW EXPERIMENT" in text and "4 proposals" in text
    assert "Planning" in text and "12.5s" in text and "10 workers" in text
    assert "\x1b[?25h" in text  # the cursor is visible again


def test_planning_skipped_when_generation_starts_without_planner():
    stream = StringIO()
    display = TerminalOutput(stream, console=Console(file=stream, color_system=None))
    display.event("", kind="stage", stage="generation", state="running", detail="NRP LLM")
    assert display.rows["Planning"]["state"] == "skipped"
    assert display.rows["Planning"]["detail"] == "planner disabled"


def test_analysis_event_records_elapsed_seconds():
    stream = StringIO()
    display = TerminalOutput(stream, console=Console(file=stream, color_system=None))
    display.enable_analysis()
    display.event("", kind="analysis", state="running", detail="building reports")
    display.event("", kind="analysis", state="done", detail="3 reports saved", seconds=1.25)
    assert display.rows["Analysis"]["state"] == "done"
    assert display.rows["Analysis"]["seconds"] == 1.25


def test_evaluation_and_critic_rows_track_elapsed_seconds():
    stream = StringIO()
    display = TerminalOutput(stream, console=Console(file=stream, color_system=None))
    display.enable_analysis()
    display.enable_evaluation(critic=True)
    assert list(display.rows)[-3:] == ["Evaluation", "Critic", "Analysis"]
    display.event("", kind="stage", stage="evaluation", state="running", detail="multi-metric scorecard")
    display.event("", kind="stage", stage="evaluation", state="done", seconds=0.4, detail="2 on Pareto front")
    display.event("", kind="stage", stage="critic", state="running", detail="investigation + evaluator")
    display.event("", kind="stage", stage="critic", state="done", seconds=12.0,
                  detail="completed · audit=acceptable")
    assert display.rows["Evaluation"]["seconds"] == 0.4
    assert display.rows["Critic"]["seconds"] == 12.0
    assert display.rows["Critic"]["detail"] == "completed · audit=acceptable"


def test_invalid_config_remains_visible_and_returns_failure(tmp_path, monkeypatch, capsys):
    config = tmp_path / "invalid.json"
    config.write_text('{"unexpected": true}')
    monkeypatch.setattr(sys, "argv", ["workflow_controller", "--config", str(config)])
    assert main() == 1
    output = capsys.readouterr()
    assert "ATTENTION" in output.err and "Unknown top-level configuration fields" in output.err
    assert output.out == ""


def test_interrupted_analysis_does_not_look_like_a_fully_completed_workflow(tmp_path, monkeypatch, capsys):
    from tests.test_selection_integration import write_demo_config
    path = write_demo_config(tmp_path, analysis={"elite_size": 5})
    monkeypatch.setattr(sys, "argv", ["workflow_controller", "--config", str(path)])

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr("docking_selection.analysis.write_round_analysis", interrupt)
    assert main() == 130
    output = capsys.readouterr()
    assert "ANALYSIS INCOMPLETE" in output.err and "Interrupted" in output.err
    summary = json.loads((tmp_path / "runs/demo_sel/round_001/summary.json").read_text())
    assert summary["status"] == "completed"  # the completed scientific work remains recoverable
