"""``python -m docking_selection``: seeds, thresholds, check-dataset, and the analyze hook-up.

Runs against a synthetic DOCKSTRING-layout TSV (see ``test_docking_selection_dataset``) and fake
dockers; nothing needs DOCKSTRING, Open Babel, the controller, or the network.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import types
import urllib.request
from pathlib import Path

import pytest

import docking_selection.cli as cli
from docking_selection.cli import build_parser, main
from docking_selection.dockstring_data import DATASET_URL, DockstringDataset, select_seed_portfolio

from .test_docking_selection_dataset import (ACCEPTED, SMILES, FakeDocker, build_dataset_file, fixedh_key, inchikey,
                                             keyed_dataset, score_of)

SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture(scope="module")
def tsv(tmp_path_factory):
    return build_dataset_file(tmp_path_factory.mktemp("cli") / "dockstring-dataset.tsv")


def run(capsys, *argv):
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def forbid_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)


def hint_smiles(stderr):
    line = next(line for line in stderr.splitlines() if line.startswith("hint:"))
    return json.loads(line[line.index("["):line.rindex("]") + 1])


# --- seeds ---------------------------------------------------------------------------------------------


def test_seeds_prints_the_portfolio_and_a_paste_hint(capsys, tsv):
    code, out, err = run(capsys, "seeds", "--dataset", str(tsv), "--top-fraction", "0.3", "--diverse-fraction", "0.9",
                         "--n-elite", "3", "--n-diverse", "2")
    assert code == 0
    expected = select_seed_portfolio(DockstringDataset.load(tsv), n_elite=3, n_diverse=2, top_fraction=0.3,
                                     diverse_fraction=0.9)
    assert json.loads(out) == expected
    assert out == json.dumps(expected, indent=2, sort_keys=True) + "\n"  # indent 2, sorted keys, trailing newline
    elites, diverse = expected["roles"]["elite"], expected["roles"]["diverse"]
    assert len(elites) == 3 and len(diverse) == 2
    assert hint_smiles(err) == [s["smiles"] for s in elites + diverse]  # elite first
    assert "round" in err and "seeds" in err and err.count("\n") == 1


def test_seeds_uses_documented_defaults(capsys, tsv):
    code, out, err = run(capsys, "seeds", "--dataset", str(tsv))
    assert code == 0
    parameters = json.loads(out)["parameters"]
    assert (parameters["n_elite"], parameters["n_diverse"], parameters["top_fraction"],
            parameters["diverse_fraction"]) == (3, 3, 0.01, 0.1)
    assert json.loads(out)["target"] == "F2"
    # The top 1% of 40 molecules is one molecule, so fewer seeds than requested come back with a warning.
    assert json.loads(out)["warnings"]


def test_seeds_out_file_replaces_stdout_and_creates_directories(capsys, tsv, tmp_path):
    destination = tmp_path / "nested" / "seeds.json"
    code, out, err = run(capsys, "seeds", "--dataset", str(tsv), "--top-fraction", "0.3", "--out", str(destination))
    assert code == 0 and out == ""
    direct = run(capsys, "seeds", "--dataset", str(tsv), "--top-fraction", "0.3")[1]
    assert destination.read_text(encoding="utf-8") == direct
    assert f"wrote {destination}" in err and hint_smiles(err)
    assert [p.name for p in destination.parent.iterdir()] == ["seeds.json"]  # no temporary file left behind


def test_seeds_target_option_selects_the_column(capsys, tsv):
    code, out, _ = run(capsys, "seeds", "--dataset", str(tsv), "--target", "F10", "--top-fraction", "0.5")
    assert code == 0
    payload = json.loads(out)
    assert payload["target"] == "F10" and payload["dataset"]["target"] == "F10"
    # F10 = F2 + 1.5, so the best accepted molecule's score shifts by exactly that.
    assert payload["roles"]["elite"][0]["score"] == score_of(0) + 1.5


def test_unwritable_output_is_a_reported_error(capsys, tsv, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a directory")
    code, out, err = run(capsys, "seeds", "--dataset", str(tsv), "--out", str(blocker / "seeds.json"))
    assert code == 1 and out == "" and err.startswith("error: ") and err.count("\n") == 1


# --- thresholds ----------------------------------------------------------------------------------------


def test_thresholds_prints_hand_computed_percentiles_and_key_agreement(capsys, tsv):
    code, out, err = run(capsys, "thresholds", "--dataset", str(tsv))
    assert code == 0 and err == ""
    payload = json.loads(out)
    assert set(payload) == {"target", "rows", "percentiles", "units", "direction", "inchikey_agreement"}
    assert (payload["target"], payload["rows"], payload["units"], payload["direction"]) == (
        "F2", 40, "kcal/mol", "minimize")
    assert payload["percentiles"] == {"0.001": score_of(0), "0.01": score_of(0), "0.05": score_of(1),
                                      "0.1": score_of(3), "0.25": score_of(9), "0.5": score_of(19)}
    assert payload["inchikey_agreement"] == {"sampled": 40, "unparseable": 0, "exact_matches": 40,
                                             "connectivity_only_matches": 0, "mismatches": 0, "exact_fraction": 1.0,
                                             "key_flavor": "standard"}
    assert out == json.dumps(payload, indent=2, sort_keys=True) + "\n"


def _thresholds_run(capsys, path):
    code, out, err = run(capsys, "thresholds", "--dataset", str(path))
    return code, json.loads(out), err


def test_thresholds_reads_a_file_keyed_the_way_the_real_dataset_is_and_stays_quiet(capsys, tmp_path):
    # The real file's keys are non-standard (flag N, RDKit's -FixedH key); the old exact-key rule saw 0% agreement here.
    path = tmp_path / "fixedh.tsv"
    keyed_dataset(path, lambda name: fixedh_key(SMILES[name]))
    code, payload, err = _thresholds_run(capsys, path)
    agreement = payload["inchikey_agreement"]
    assert code == 0 and err == ""
    assert (agreement["exact_fraction"], agreement["key_flavor"]) == (1.0, "fixedh")


def test_thresholds_warns_on_stderr_when_identity_matching_is_unreliable(capsys, tmp_path):
    path = tmp_path / "foreign_keys.tsv"
    keyed_dataset(path, lambda name: "NOTAKEY-" + name)
    code, payload, err = _thresholds_run(capsys, path)
    assert code == 0 and payload["inchikey_agreement"]["exact_fraction"] == 0.0   # the JSON is still printed in full
    assert payload["inchikey_agreement"]["key_flavor"] == "none" and payload["percentiles"]
    assert err.count("\n") == 1 and err.startswith("warning: ")                  # one line, on stderr
    for needed in ("only 0%", "connectivity-only matches", "unavailable", "seeds", "analysis.seed_scores_file"):
        assert needed in err, needed


def test_thresholds_warns_when_no_sampled_molecule_could_be_parsed(capsys, tmp_path):
    path = tmp_path / "unparseable.tsv"
    path.write_text("inchikey\tsmiles\tF2\nAAAAAAAAAAAAAA-BBBBBBBBBB-N\tnot_a_smiles\t-4.0\n", encoding="utf-8")
    code, payload, err = _thresholds_run(capsys, path)
    assert code == 0 and payload["inchikey_agreement"]["exact_fraction"] is None
    assert err.count("\n") == 1 and err.startswith("warning: no sampled molecule could be parsed")
    assert "connectivity-only matches" in err and "analysis.seed_scores_file" in err


def test_thresholds_warning_threshold_is_ninety_percent_inclusive(capsys, tmp_path):
    names = ACCEPTED[:10]

    def agreement_run(bad):
        broken = set(names[:bad])
        path = tmp_path / f"bad{bad}.tsv"
        keyed_dataset(path, lambda name: "NOTAKEY-" + name if name in broken else inchikey(SMILES[name]), names)
        return _thresholds_run(capsys, path)

    assert agreement_run(0)[2] == ""
    code, payload, err = agreement_run(1)
    assert payload["inchikey_agreement"]["exact_fraction"] == 0.9 and err == ""           # exactly 90%: no warning
    code, payload, err = agreement_run(2)
    assert payload["inchikey_agreement"]["exact_fraction"] == 0.8 and "only 80%" in err   # below 90%: warned


def test_agreement_warning_helper_is_silent_at_or_above_ninety_percent():
    base = {"sampled": 200, "unparseable": 0}
    assert cli._agreement_warning({**base, "exact_fraction": 1.0}) is None
    assert cli._agreement_warning({**base, "exact_fraction": 0.9}) is None
    assert "only 89%" in cli._agreement_warning({**base, "exact_fraction": 0.89})
    assert "no sampled molecule" in cli._agreement_warning({**base, "unparseable": 200, "exact_fraction": None})


def test_a_malformed_dataset_file_is_a_one_line_error_not_a_traceback(capsys, tmp_path):
    huge = tmp_path / "huge.tsv"
    huge.write_text("inchikey\tsmiles\tF2\nAAAA\t" + "C" * 200_000 + "\t-2.0\n", encoding="utf-8")
    latin1 = tmp_path / "latin1.tsv"
    latin1.write_bytes("inchikey\tsmiles\tF2\nAAAA\tC\xe9C\t-1.0\n".encode("latin-1"))
    for path in (huge, latin1):
        for command in ("seeds", "thresholds"):
            code, out, err = run(capsys, command, "--dataset", str(path))
            assert code == 1 and out == "" and err.startswith("error: ") and err.count("\n") == 1, (path.name, command)
            assert path.name in err
    assert "malformed" in run(capsys, "thresholds", "--dataset", str(huge))[2]
    assert "not valid UTF-8" in run(capsys, "thresholds", "--dataset", str(latin1))[2]


def test_thresholds_for_another_target(capsys, tsv):
    code, out, _ = run(capsys, "thresholds", "--dataset", str(tsv), "--target", "F10")
    payload = json.loads(out)
    assert code == 0 and payload["target"] == "F10" and payload["rows"] == 43
    assert payload["percentiles"]["0.001"] == score_of(0) + 1.5


# --- dataset location, errors, and the no-implicit-download rule ----------------------------------------


@pytest.mark.parametrize("command", ["seeds", "thresholds", "check-dataset"])
def test_missing_dataset_is_a_one_line_hint_and_never_downloads(capsys, monkeypatch, tmp_path, command):
    forbid_network(monkeypatch)
    argv = [command, "--dataset", str(tmp_path / "missing.tsv")]
    if command == "check-dataset":
        argv += ["--workdir", str(tmp_path / "work")]
        monkeypatch.setattr(cli, "build_docker", lambda args: pytest.fail("the docker must not be built first"))
    code, out, err = run(capsys, *argv)
    assert code == 1 and out == ""
    assert err.count("\n") == 1 and err.startswith("error: ")
    assert f"python -m docking_selection {command} cannot run" in err
    assert DATASET_URL in err and "download_dataset(confirm=True)" in err and "missing.tsv" in err
    assert not (tmp_path / "work").exists()


def test_omitted_dataset_without_dockstring_says_where_to_look(capsys, monkeypatch):
    monkeypatch.setitem(sys.modules, "dockstring", None)
    monkeypatch.setitem(sys.modules, "dockstring.utils", None)
    code, out, err = run(capsys, "thresholds")
    assert code == 1 and out == "" and err.count("\n") == 1
    assert "thresholds needs the DOCKSTRING dataset" in err and "pass the dataset path explicitly" in err


def test_omitted_dataset_uses_dockstrings_default_location(capsys, monkeypatch, tsv, tmp_path):
    forbid_network(monkeypatch)
    location = tmp_path / "resources" / "dataset" / "dockstring-dataset.tsv"
    fake_utils = types.ModuleType("dockstring.utils")
    fake_utils.get_dataset_path = lambda: location
    monkeypatch.setitem(sys.modules, "dockstring", types.ModuleType("dockstring"))
    monkeypatch.setitem(sys.modules, "dockstring.utils", fake_utils)
    code, _, err = run(capsys, "thresholds")  # location exists in the fake library, the file does not
    assert code == 1 and str(location) in err and "cannot run" in err
    location.parent.mkdir(parents=True)
    location.write_bytes(tsv.read_bytes())
    code, out, _ = run(capsys, "thresholds")
    assert code == 0 and json.loads(out)["rows"] == 40


def test_unknown_target_column_is_a_clean_error(capsys, tsv):
    code, out, err = run(capsys, "seeds", "--dataset", str(tsv), "--target", "F99")
    assert code == 1 and out == "" and err.count("\n") == 1 and "F99" in err


def test_invalid_numeric_values_are_reported_not_tracebacks(capsys, tsv):
    for flag, value in [("--top-fraction", "0"), ("--diverse-fraction", "1.5"), ("--n-elite", "-1")]:
        code, out, err = run(capsys, "seeds", "--dataset", str(tsv), flag, value)
        assert code == 1 and out == "" and err.startswith("error: ") and err.count("\n") == 1


def test_usage_errors_exit_with_status_2(capsys, tsv, tmp_path):
    for argv in [[], ["frobnicate"], ["seeds", "--n-elite", "three", "--dataset", str(tsv)],
                 ["check-dataset", "--dataset", str(tsv)], ["seeds", "--no-such-flag"]]:
        code, out, err = run(capsys, *argv)
        assert code == 2 and out == "" and "usage:" in err, argv
    code, out, err = run(capsys, "--help")
    assert code == 0 and "seeds" in out and "thresholds" in out and "check-dataset" in out and "analyze" in out


def test_main_reads_sys_argv_when_called_without_arguments(capsys, monkeypatch, tsv):
    monkeypatch.setattr(sys, "argv", ["docking_selection", "thresholds", "--dataset", str(tsv)])
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["rows"] == 40


# --- check-dataset -------------------------------------------------------------------------------------


def test_check_dataset_docks_and_writes_the_comparison(capsys, monkeypatch, tsv, tmp_path):
    seen = {}
    dataset = DockstringDataset.load(tsv)

    def fake_build(args):
        seen["args"] = args
        return FakeDocker(dataset, offset=0.25)

    monkeypatch.setattr(cli, "build_docker", fake_build)
    destination = tmp_path / "check.json"
    code, out, err = run(capsys, "check-dataset", "--dataset", str(tsv), "--n", "5", "--rng-seed", "3",
                         "--workdir", str(tmp_path / "work"), "--out", str(destination))
    assert code == 0 and out == "" and f"wrote {destination}" in err
    args = seen["args"]
    assert (args.target, args.docking_seed, args.pH, args.num_cpus, args.timeout) == ("F2", 974528263, 7.4, 2, 300)
    result = json.loads(destination.read_text(encoding="utf-8"))
    assert (result["n_requested"], result["n_docked"], result["n_failed"], result["rng_seed"]) == (5, 5, 0, 3)
    assert result["stats"]["bias"] == pytest.approx(0.25) and result["stats"]["mae"] == pytest.approx(0.25)
    assert result["dataset"]["rows"] == 40 and "seed 974528263" in result["interpretation"]
    assert len(list((tmp_path / "work").iterdir())) == 5  # one directory per docked molecule
    # Same arguments, same sample (deterministic), now printed to stdout.
    code, out, _ = run(capsys, "check-dataset", "--dataset", str(tsv), "--n", "5", "--rng-seed", "3",
                       "--workdir", str(tmp_path / "work2"))
    assert code == 0 and json.loads(out)["pairs"] == result["pairs"]


def test_check_dataset_passes_docking_options_to_the_docker_factory(capsys, monkeypatch, tsv, tmp_path):
    seen = {}
    dataset = DockstringDataset.load(tsv)
    monkeypatch.setattr(cli, "build_docker", lambda args: seen.update(args=args) or FakeDocker(dataset, signature={"target": "F10"}))
    code, _, _ = run(capsys, "check-dataset", "--dataset", str(tsv), "--n", "2", "--workdir", str(tmp_path / "w"),
                     "--docking-seed", "7", "--pH", "6.5", "--num-cpus", "4", "--timeout", "120", "--target", "F10")
    assert code == 0
    args = seen["args"]
    assert (args.target, args.docking_seed, args.pH, args.num_cpus, args.timeout) == ("F10", 7, 6.5, 4, 120)


@pytest.mark.parametrize("omitted", ["endpoint", "units", "direction"])
def test_check_dataset_records_a_measurement_without_units_direction_or_endpoint_as_a_failure(
        capsys, monkeypatch, tsv, tmp_path, omitted):
    complete = {"score": -9.0, "endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize"}

    class Sloppy(FakeDocker):
        def dock(self, canonical_smiles, workdir):
            self.calls.append(canonical_smiles)
            measurement = dict(complete)
            if len(self.calls) == 2:
                del measurement[omitted]
            return {"measurement": measurement}

    dataset = DockstringDataset.load(tsv)
    monkeypatch.setattr(cli, "build_docker", lambda args: Sloppy(dataset))
    code, out, _ = run(capsys, "check-dataset", "--dataset", str(tsv), "--n", "3", "--workdir", str(tmp_path / "w"))
    result = json.loads(out)
    assert code == 0 and (result["n_docked"], result["n_failed"]) == (2, 1)
    assert [f["error_type"] for f in result["failures"]] == ["IncompatibleMeasurement"]


def test_check_dataset_reports_per_molecule_docking_failures_in_the_result(capsys, monkeypatch, tsv, tmp_path):
    dataset = DockstringDataset.load(tsv)
    monkeypatch.setattr(cli, "build_docker", lambda args: FakeDocker(dataset, fail=lambda call: call == 1))
    code, out, _ = run(capsys, "check-dataset", "--dataset", str(tsv), "--n", "3", "--workdir", str(tmp_path / "w"))
    result = json.loads(out)
    assert code == 0 and result["n_failed"] == 1 and result["n_docked"] == 2


def test_build_docker_uses_the_controllers_docker_with_lazy_import(monkeypatch):
    calls = {}

    class Docker:
        def __init__(self, **kwargs):
            calls.update(kwargs)

    controller = types.ModuleType("workflow_controller")
    docking = types.ModuleType("workflow_controller.docking")
    docking.DockstringDocker = Docker
    monkeypatch.setitem(sys.modules, "workflow_controller", controller)
    monkeypatch.setitem(sys.modules, "workflow_controller.docking", docking)
    args = argparse.Namespace(target="F2", docking_seed=974528263, pH=7.4, num_cpus=2, timeout=300)
    assert isinstance(cli.build_docker(args), Docker)
    assert calls == {
        "target": "F2",
        "seed": 974528263,
        "pH": 7.4,
        "num_cpus": 2,
        "timeout_seconds": 300,
    }


def test_check_dataset_without_the_controller_fails_only_that_command(capsys, monkeypatch, tsv, tmp_path):
    monkeypatch.setitem(sys.modules, "workflow_controller.docking", None)
    code, out, err = run(capsys, "check-dataset", "--dataset", str(tsv), "--workdir", str(tmp_path / "w"))
    assert code == 1 and out == "" and err.count("\n") == 1
    assert "check-dataset needs the workflow controller and DOCKSTRING" in err
    assert run(capsys, "thresholds", "--dataset", str(tsv))[0] == 0  # everything else still works


def test_check_dataset_docker_construction_failure_is_one_line(capsys, monkeypatch, tsv, tmp_path):
    class Docker:
        def __init__(self, **kwargs):
            raise RuntimeError("Use Linux, macOS, or WSL\nfor process-group cleanup")

    monkeypatch.setitem(sys.modules, "workflow_controller", types.ModuleType("workflow_controller"))
    docking = types.ModuleType("workflow_controller.docking")
    docking.DockstringDocker = Docker
    monkeypatch.setitem(sys.modules, "workflow_controller.docking", docking)
    code, out, err = run(capsys, "check-dataset", "--dataset", str(tsv), "--workdir", str(tmp_path / "w"))
    assert code == 1 and out == "" and err.count("\n") == 1
    assert err.startswith("error: cannot start the DOCKSTRING docker: Use Linux, macOS, or WSL for process-group cleanup")


# --- analyze hook-up (the analysis itself belongs to docking_selection.bridge) ---------------------------


def _commands(parser):
    return next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices


def test_analyze_is_a_registered_subcommand():
    assert set(_commands(build_parser())) == {"seeds", "thresholds", "check-dataset", "analyze"}
    assert "analyze" in _commands(build_parser(analyze_arguments=False))


def test_analyze_reports_a_failed_bridge_import_clearly(capsys, monkeypatch, tsv):
    monkeypatch.setitem(sys.modules, "docking_selection.bridge", None)  # simulates a missing/broken module
    code, out, err = run(capsys, "analyze", "--run-dir", "runs/x", "--round", "2")
    assert code == 1 and out == "" and err.count("\n") == 1
    assert err.startswith("error: the analyze command is unavailable") and "docking_selection.bridge" in err
    # The parser still builds, and the other commands never touch the bridge.
    assert "analyze" in _commands(build_parser())
    assert run(capsys, "thresholds", "--dataset", str(tsv))[0] == 0


def test_analyze_delegates_argument_registration_and_execution_to_the_bridge(capsys, monkeypatch):
    seen = {}
    bridge = types.ModuleType("docking_selection.bridge")

    def add_cli_arguments(parser):
        parser.add_argument("--run-dir", required=True)
        parser.add_argument("--elite-size", type=int, default=10)

    def run_cli(args):
        seen["args"] = args
        return 7

    bridge.add_cli_arguments, bridge.run_cli = add_cli_arguments, run_cli
    monkeypatch.setitem(sys.modules, "docking_selection.bridge", bridge)
    assert main(["analyze", "--run-dir", "runs/x", "--elite-size", "4"]) == 7
    assert (seen["args"].command, seen["args"].run_dir, seen["args"].elite_size) == ("analyze", "runs/x", 4)
    assert main(["analyze", "--elite-size", "4"]) == 2  # the bridge's own required argument is enforced by argparse
    assert "--run-dir" in capsys.readouterr().err


def test_errors_raised_by_the_bridge_are_reported_on_one_line(capsys, monkeypatch):
    bridge = types.ModuleType("docking_selection.bridge")
    bridge.add_cli_arguments = lambda parser: parser.add_argument("--run-dir")

    def run_cli(args):
        raise ValueError("No finished round found")

    bridge.run_cli = run_cli
    monkeypatch.setitem(sys.modules, "docking_selection.bridge", bridge)
    code, out, err = run(capsys, "analyze", "--run-dir", "x")
    assert (code, out, err) == (1, "", "error: No finished round found\n")


# --- the real entry point ------------------------------------------------------------------------------


def test_python_dash_m_entry_point(tsv, tmp_path):
    env = {**os.environ, "PYTHONPATH": str(SRC)}
    done = subprocess.run([sys.executable, "-m", "docking_selection", "thresholds", "--dataset", str(tsv)],
                          capture_output=True, text=True, cwd=tmp_path, env=env, timeout=120)
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["percentiles"]["0.1"] == score_of(3)
    usage = subprocess.run([sys.executable, "-m", "docking_selection"], capture_output=True, text=True, cwd=tmp_path,
                           env=env, timeout=120)
    assert usage.returncode == 2 and "usage:" in usage.stderr
    # Importing the package and CLI never pulls in the POSIX-only controller or the DOCKSTRING library.
    probe = subprocess.run([sys.executable, "-c", "import sys, docking_selection.cli; "
                            "print(sorted(m for m in sys.modules if m.split('.')[0] in {'dockstring', 'workflow_controller'}))"],
                           capture_output=True, text=True, cwd=tmp_path, env=env, timeout=120)
    assert probe.returncode == 0 and probe.stdout.strip() == "[]", probe.stderr


def test_seeds_warnings_reach_stderr_even_when_the_output_goes_to_a_file(capsys, tsv, tmp_path):
    # Asking for far more seeds than the dataset holds makes a short portfolio; --out must not hide that.
    out = tmp_path / "seeds.json"
    code, stdout, err = run(capsys, "seeds", "--dataset", str(tsv), "--n-elite", "50", "--n-diverse", "50",
                            "--top-fraction", "0.3", "--out", str(out))
    assert code == 0 and stdout == ""
    assert "warning:" in err
    assert json.loads(out.read_text(encoding="utf-8"))["warnings"], "the warning must also be recorded in the file"


def test_seeds_with_nothing_selected_does_not_print_an_empty_paste_hint(capsys, tsv):
    code, _, err = run(capsys, "seeds", "--dataset", str(tsv), "--n-elite", "0", "--n-diverse", "0")
    assert code == 0 and "hint:" not in err and "nothing to paste" in err
