"""Offline checks for Savio input staging; no scientific packages or keys needed."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("savio_verify", ROOT / "scripts/savio/verify_runtime.py")
VERIFY = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(VERIFY)


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_demo_config_checks_real_fixture_and_controller_output_default(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    report = VERIFY.verify_config_inputs(ROOT / "configs/demo.json")
    assert report["files"]["proposals_file"] == str(ROOT / "examples/proposals.json")
    assert Path(report["output_root"]) == ROOT / "runs"
    assert report["minimum_cpus"] == 1


def test_team_paths_are_config_relative_and_seeds_override_does_not_hide_missing_input(tmp_path):
    config = tmp_path / "configs/live.json"
    write_json(tmp_path / "models/meta.json", {})
    write_json(tmp_path / "models/model.ckpt", {"fixture": True})
    data = {"mode": "team", "round": {"seeds_file": "seeds.json"},
            "scoring": {"model_path": "../models/model.ckpt", "metadata_path": "../models/meta.json"}}
    write_json(config, data)
    override = write_json(tmp_path / "override.json", {"seeds": ["CCO"]})
    with pytest.raises(ValueError, match="round.seeds_file"):
        VERIFY.verify_config_inputs(config, seeds_file=override)
    write_json(config.parent / "seeds.json", {"seeds": ["CCO"]})
    report = VERIFY.verify_config_inputs(config, seeds_file=override)
    assert Path(report["files"]["scoring.model_path"]) == tmp_path / "models/model.ckpt"
    assert Path(report["files"]["--seeds-file"]) == override
    assert Path(report["output_root"]) == tmp_path / "runs"


def test_dataset_omitted_path_uses_library_default_and_requires_usable_target_score(tmp_path, monkeypatch):
    config = write_json(tmp_path / "run.json", {"mode": "demo", "round": {"target": "F2"},
                                               "proposals_file": "proposals.json", "dockstring_dataset": {}})
    write_json(tmp_path / "proposals.json", {})
    dataset = tmp_path / "package/resources/dataset/dockstring-dataset.tsv"
    dataset.parent.mkdir(parents=True)
    monkeypatch.setattr(VERIFY, "_default_dataset_path", lambda: dataset)
    dataset.write_text("inchikey\tsmiles\tF2\nkey\tCCO\tNaN\n", encoding="utf-8")
    with pytest.raises(ValueError, match="no usable F2"):
        VERIFY.verify_config_inputs(config)
    dataset.write_text("inchikey\tsmiles\tF2\nkey\tCCO\t-7.2\n", encoding="utf-8")
    report = VERIFY.verify_config_inputs(config)
    assert report["dockstring_dataset"]["usable_score_found"] is True
    assert report["files"]["dockstring_dataset.path"] == str(dataset)


def test_explicit_optional_context_requires_supplied_datasets_but_not_documents(tmp_path):
    data = {"mode": "demo", "round": {}, "proposals_file": "proposals.json",
            "evaluation": {"context": {"dataset_dir": "evidence", "documents": ["missing.md"]}}}
    config = write_json(tmp_path / "config.json", data)
    write_json(tmp_path / "proposals.json", {})
    with pytest.raises(ValueError, match="context.dataset_dir/dataset.json"):
        VERIFY.verify_config_inputs(config)
    write_json(tmp_path / "evidence/dataset.json", {})
    write_json(tmp_path / "evidence/splits.json", {})
    report = VERIFY.verify_config_inputs(config)
    assert len(report["warnings"]) == 1
    assert "document" in report["warnings"][0]
    data["evaluation"]["context"]["assay_snapshot_dir"] = "assays"
    write_json(config, data)
    with pytest.raises(ValueError, match="activity.json"):
        VERIFY.verify_config_inputs(config)


def test_missing_optional_cluster_inputs_preserve_existing_planner_fallback(tmp_path):
    data = {"mode": "demo", "round": {"target": "F2"}, "proposals_file": "proposals.json",
            "dockstring_dataset": {"path": "dataset.tsv", "cluster_split_path": "missing.tsv",
                                   "basin_index_path": "empty.jsonl"}}
    config = write_json(tmp_path / "config.json", data)
    write_json(tmp_path / "proposals.json", {})
    (tmp_path / "dataset.tsv").write_text("inchikey\tsmiles\tF2\nkey\tCCO\t-7.2\n", encoding="utf-8")
    (tmp_path / "empty.jsonl").touch()
    report = VERIFY.verify_config_inputs(config)
    assert len(report["warnings"]) == 2
    assert all("existing fallback" in warning for warning in report["warnings"])
    assert "dockstring_dataset.cluster_split_path" not in report["files"]
    assert "dockstring_dataset.basin_index_path" not in report["files"]


def test_potency_requires_entire_bundle_and_prevents_member_path_escape(tmp_path):
    data = {"mode": "demo", "round": {}, "proposals_file": "proposals.json",
            "potency": {"model_dir": "model"}}
    config = write_json(tmp_path / "config.json", data)
    write_json(tmp_path / "proposals.json", {})
    manifest = tmp_path / "model/manifest.json"
    write_json(manifest, {"members": [{"file": "member0.pt"}]})
    with pytest.raises(ValueError, match="member0.pt"):
        VERIFY.verify_config_inputs(config)
    write_json(manifest, {"members": [{"file": "../outside.pt"}]})
    with pytest.raises(ValueError, match="escapes"):
        VERIFY.verify_config_inputs(config)


def test_live_allocation_accounts_for_docking_concurrency_and_existing_potency_threads(tmp_path):
    data = {"mode": "team", "round": {},
            "scoring": {"model_path": "model.pt", "metadata_path": "metadata.json"},
            "docking": {"num_cpus": 2, "max_workers": 3}}
    config = write_json(tmp_path / "config.json", data)
    write_json(tmp_path / "model.pt", {})
    write_json(tmp_path / "metadata.json", {})
    assert VERIFY.verify_config_inputs(config)["minimum_cpus"] == 6
    data["docking"]["max_workers"] = 1
    data["potency"] = {"model_dir": "potency"}
    write_json(config, data)
    write_json(tmp_path / "potency/manifest.json", {"members": [{"file": "member.pt"}]})
    for name in ("member.pt", "evaluation.json", "training_reference.json"):
        write_json(tmp_path / "potency" / name, {})
    assert VERIFY.verify_config_inputs(config)["minimum_cpus"] == 4


def test_cli_inputs_can_run_with_only_standard_library():
    completed = subprocess.run([sys.executable, "-S", str(ROOT / "scripts/savio/verify_runtime.py"),
                                "--mode", "inputs", "--config", str(ROOT / "configs/demo.json")],
                               capture_output=True, text=True)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["status"] == "ok"


def test_round_input_preflight_rejects_an_undersized_slurm_allocation(tmp_path, monkeypatch):
    data = {"mode": "team", "round": {},
            "scoring": {"model_path": "model.pt", "metadata_path": "metadata.json"},
            "docking": {"num_cpus": 2, "max_workers": 3}}
    config = write_json(tmp_path / "config.json", data)
    write_json(tmp_path / "model.pt", {})
    write_json(tmp_path / "metadata.json", {})
    monkeypatch.setenv("SLURM_CPUS_PER_TASK", "4")
    with pytest.raises(ValueError, match="needs at least 6"):
        VERIFY.main(["--mode", "inputs", "--config", str(config)])
