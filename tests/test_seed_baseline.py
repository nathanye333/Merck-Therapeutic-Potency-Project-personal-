"""Budgeted seed baselines with real chemistry/selection and deterministic test scores."""
from dataclasses import replace
import csv
from io import StringIO
import json
from pathlib import Path

import pytest
from rich.console import Console

from docking_selection.analysis import AnalysisConfig, SuccessCriteria, write_round_analysis
from docking_selection.bridge import read_run
from workflow_controller import Components, RoundConfig, run_round
from workflow_controller.__main__ import load_config, load_analysis
from workflow_controller.controller import molecule_id
from workflow_controller.terminal import TerminalOutput
from tests.test_controller import Docker
from tests.test_selection_integration import (
    LOCAL, SEED, ScriptedGenerator, TableDocker, TablePredictor, portfolio,
)
from workflow_controller.adapters import RDKitChemistry


@pytest.fixture
def experiment():
    chemistry = RDKitChemistry({"min_mw": 40, "max_mw": 500})
    seed = chemistry.screen(SEED)["canonical_smiles"]
    table = {chemistry.screen(s)["canonical_smiles"]: score for s, score in LOCAL.items()}
    table[seed] = -8.0
    generator = ScriptedGenerator([
        {"smiles": s, "parent_id": None, "hypothesis": "different reference, no chemical parent"}
        for s in LOCAL
    ])
    components = Components(generator, chemistry, TablePredictor(table),
                            portfolio(chemistry, mode_allocation=None), TableDocker(table))
    config = RoundConfig("baseline_test", max_proposals=4, docking_budget=5, docking_batch_size=4,
                         seeds=(SEED,), dock_seed_baseline=True)
    return config, components


def read_json(path):
    return json.loads(path.read_text())


def test_four_candidates_plus_seed_are_five_attempts_and_separate_metrics(tmp_path, experiment):
    config, components = experiment
    summary = run_round(config, components, tmp_path)
    directory = tmp_path / config.run_id / "round_001"
    seed_id = molecule_id(components.chemistry.screen(SEED)["canonical_smiles"])
    assert summary["status"] == "completed"
    assert len(components.docker.calls) == 5
    assert components.docker.calls[0] == components.chemistry.screen(SEED)["canonical_smiles"]
    assert summary["counts"]["proposed"] == summary["counts"]["selected"] == 4
    assert summary["counts"]["docking_attempts"] == summary["counts"]["docking_succeeded"] == 4
    assert summary["counts"]["seed_baseline_attempts"] == summary["counts"]["seed_baseline_succeeded"] == 1
    assert summary["counts"]["total_docking_attempts"] == summary["budget"]["used"] == 5
    assert summary["budget"]["remaining"] == 0
    assert read_json(directory / "seed_baseline.json") == summary["seed_baseline"]
    assert summary["seed_baseline"]["measurement"]["score"] == -8.5
    rows = read_json(directory / "candidates.json")
    for row in rows:
        assert row["proposal"]["parent_id"] is None and row["parent_improvement"] is None
        assert row["seed_baseline_id"] == seed_id
        assert row["seed_baseline_improvement"] == pytest.approx(-8.5 - row["docking"]["measurement"]["score"])
    with (directory / "candidates.csv").open() as handle:
        assert all(float(row["seed_baseline_improvement"]) > 0 for row in csv.DictReader(handle))
    with (directory / "docking_results.csv").open() as handle:
        assert sum(row["evaluation_role"] == "seed_baseline" for row in csv.DictReader(handle)) == 1

    run = read_run(tmp_path / config.run_id)
    assert len(run.records) == 4 and len(run.baseline_records) == 1
    analysis = write_round_analysis(tmp_path / config.run_id, 1,
                                    AnalysisConfig(success=SuccessCriteria(score_threshold=-8, require_novel=False)))
    assert len(analysis["ranking"]) == analysis["funnel"]["docked_ok"] == 4
    assert analysis["success"]["denominator_docked"] == analysis["success"]["n_success"] == 4
    assert analysis["funnel"]["docking_attempts"] == 4
    assert analysis["funnel"]["total_docking_attempts"] == analysis["cost"]["docking_attempts_this_round"] == 5
    assert analysis["improvement"]["seed_baseline"]["source"] == "docked_in_run"
    assert analysis["improvement"]["delta_vs_seed_baseline"] == pytest.approx(1.9)
    assert all(r["candidate_id"] != seed_id for r in analysis["elites"]["members"])
    assert all(r["candidate_id"] != seed_id for r in analysis["elites"]["promoted"])
    assert all(r["seed_baseline_id"] == seed_id for r in analysis["ranking"])


@pytest.mark.parametrize("target", ["seed", "candidate"])
def test_failed_docking_is_charged_without_retry(tmp_path, experiment, target):
    config, components = experiment
    canonical = components.chemistry.screen(SEED if target == "seed" else next(iter(LOCAL)))["canonical_smiles"]
    docker = Docker(fail=canonical)
    components = replace(components, docker=docker)
    summary = run_round(config, components, tmp_path)
    assert summary["status"] == "completed_with_errors"
    assert summary["budget"]["used"] == len(docker.calls) == 5
    assert summary["counts"]["docking_succeeded"] == (4 if target == "seed" else 3)
    rows = read_json(tmp_path / config.run_id / "round_001/candidates.json")
    if target == "seed":
        assert summary["seed_baseline"]["status"] == "failed"
        assert all(r["seed_baseline_improvement"] is None for r in rows)
        analysis = write_round_analysis(tmp_path / config.run_id, 1)
        assert analysis["improvement"]["seed_baseline"] is None
        assert all(r["seed_baseline_improvement"] is None for r in analysis["ranking"])
    assert run_round(config, components, tmp_path) == summary
    assert len(docker.calls) == 5


@pytest.mark.parametrize("target", ["seed", "candidate"])
@pytest.mark.parametrize("saved_result", [False, True])
def test_interruption_recovers_without_spending_a_sixth_attempt(tmp_path, experiment, target, saved_result):
    config, components = experiment
    canonical = components.chemistry.screen(SEED if target == "seed" else next(iter(LOCAL)))["canonical_smiles"]
    docker = Docker(interrupt=canonical, save_before_interrupt=saved_result)
    components = replace(components, docker=docker)
    with pytest.raises(KeyboardInterrupt):
        run_round(config, components, tmp_path)
    summary = run_round(config, components, tmp_path)
    assert summary["status"] == ("completed" if saved_result else "completed_with_errors")
    assert len(docker.calls) == len(set(docker.calls)) == summary["budget"]["used"] == 5
    assert summary["counts"]["docking_succeeded"] == (3 if target == "candidate" and not saved_result else 4)
    if target == "seed":
        assert summary["seed_baseline"]["status"] == ("completed" if saved_result else "interrupted")
    assert components.generator.calls == 1


def test_resume_rebuilds_all_exports_without_new_work(tmp_path, experiment):
    config, components = experiment
    summary = run_round(config, components, tmp_path)
    directory = tmp_path / config.run_id / "round_001"
    write_round_analysis(tmp_path / config.run_id, 1)
    files = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    for name in files:
        (directory / name).unlink()
    assert run_round(config, components, tmp_path) == summary
    write_round_analysis(tmp_path / config.run_id, 1)
    assert files == {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}
    assert len(components.docker.calls) == 5
    assert components.generator.calls == 1 and components.predictor.calls == 4


def test_best_seed_is_not_reported_as_best_candidate(tmp_path, experiment):
    config, components = experiment
    components.docker.table[components.chemistry.screen(SEED)["canonical_smiles"]] = -20
    summary = run_round(config, components, tmp_path)
    seed_id = summary["seed_baseline"]["candidate_id"]
    assert summary["best_docked_this_round"]["candidate_id"] != seed_id
    assert summary["best_docked_in_run"]["candidate_id"] != seed_id
    analysis = write_round_analysis(tmp_path / config.run_id, 1)
    assert analysis["improvement"]["improved_vs_seed_baseline"] is False
    assert all(row["seed_baseline_improvement"] < 0 for row in analysis["ranking"])
    assert all(row["candidate_id"] != seed_id for row in analysis["elites"]["members"])


def test_rejected_seed_copy_does_not_inherit_baseline_docking(tmp_path, experiment):
    config, components = experiment
    components.generator.proposals[0]["smiles"] = SEED
    components.generator.proposals[1]["smiles"] = "not_a_smiles"
    summary = run_round(config, components, tmp_path)
    assert summary["counts"]["duplicates"] == summary["counts"]["invalid"] == 1
    assert summary["counts"]["docking_succeeded"] == 2 and summary["budget"]["used"] == 3
    rows = read_json(tmp_path / config.run_id / "round_001/candidates.json")
    assert all(row["docking"] is None and row["seed_baseline_improvement"] is None for row in rows[:2])


def test_local_parent_comparison_and_seed_reference_are_both_preserved(tmp_path, experiment):
    config, components = experiment
    seed_id = molecule_id(components.chemistry.screen(SEED)["canonical_smiles"])
    for row in components.generator.proposals:
        row["parent_id"] = seed_id
    run_round(config, components, tmp_path)
    rows = read_json(tmp_path / config.run_id / "round_001/candidates.json")
    assert all(row["parent_improvement"] == pytest.approx(row["seed_baseline_improvement"]) for row in rows)
    analysis = write_round_analysis(tmp_path / config.run_id, 1)
    assert all(row["parent_improvement"] == row["seed_baseline_improvement"] for row in analysis["ranking"])


@pytest.mark.parametrize("overrides", [
    {"dock_seed_baseline": "yes"}, {"dock_seed_baseline": 1}, {"seeds": ()},
    {"seeds": (SEED, "CCC")}, {"docking_budget": 0},
])
def test_bad_baseline_configuration_fails_before_work(experiment, overrides):
    config, components = experiment
    with pytest.raises(ValueError):
        replace(config, **overrides)
    assert components.generator.calls == 0 and not components.docker.calls


def test_legacy_config_and_saved_run_still_resume(tmp_path, experiment):
    config, components = experiment
    config = replace(config, dock_seed_baseline=False)
    assert "dock_seed_baseline" not in config.to_dict()
    summary = run_round(config, components, tmp_path)
    assert len(components.docker.calls) == 4 and "seed_baseline" not in summary
    assert run_round(config, components, tmp_path) == summary
    assert len(components.docker.calls) == 4


@pytest.mark.parametrize("budget, expected_candidates", [(1, 0), (2, 1)])
def test_baseline_consumes_shared_budget_before_candidates(tmp_path, experiment, budget, expected_candidates):
    config, components = experiment
    summary = run_round(replace(config, docking_budget=budget), components, tmp_path)
    assert summary["budget"]["used"] == len(components.docker.calls) == budget
    assert summary["counts"]["docking_succeeded"] == expected_candidates
    assert components.generator.calls == (0 if budget == 1 else 1)


def test_seed_is_reused_in_later_round_and_old_analysis_is_unchanged(tmp_path, experiment):
    config, components = experiment
    config = replace(config, docking_budget=9)
    run_round(config, components, tmp_path)
    first = write_round_analysis(tmp_path / config.run_id, 1)
    # A later round contains four new, valid candidates under the same frozen settings.
    for proposal, smiles in zip(components.generator.proposals, ["CCOc1ccccc1", "CCN(CC)CC", "CCOC(=O)c1ccccc1", "CCc1ccc(O)cc1"]):
        proposal["smiles"] = smiles
        canonical = components.chemistry.screen(smiles)["canonical_smiles"]
        components.docker.table[canonical] = -7.0
        components.predictor.table[canonical] = -7.0
    summary = run_round(replace(config, round_id=2), components, tmp_path)
    assert summary["budget"]["used"] == len(components.docker.calls) == 9
    assert summary["counts"]["seed_baseline_attempts"] == 0
    assert summary["counts"]["docking_attempts"] == 4
    assert summary["seed_baseline"]["round_id"] == 1
    assert write_round_analysis(tmp_path / config.run_id, 1) == first
    second = write_round_analysis(tmp_path / config.run_id, 2)
    assert second["seed_baseline"]["candidate_id"] == first["seed_baseline"]["candidate_id"]
    assert all(row["seed_baseline_improvement"] == -1.0 for row in second["ranking"])


def test_changed_docking_settings_cannot_reuse_baseline(tmp_path, experiment):
    config, components = experiment
    run_round(config, components, tmp_path)
    components.docker.signature = {**components.docker.signature, "seed": 999}
    with pytest.raises(ValueError, match="component version changed"):
        run_round(config, components, tmp_path)
    assert len(components.docker.calls) == 5


def test_incompatible_baseline_does_not_produce_comparisons(tmp_path, experiment):
    config, components = experiment
    original = components.docker.dock
    seed = components.chemistry.screen(SEED)["canonical_smiles"]

    def dock(smiles, workdir):
        result = original(smiles, workdir)
        if smiles == seed:
            result["measurement"]["endpoint"] = "other_target"
        return result

    components.docker.dock = dock
    run_round(config, components, tmp_path)
    rows = read_json(tmp_path / config.run_id / "round_001/candidates.json")
    assert all(row["seed_baseline_improvement"] is None for row in rows)
    with pytest.raises(ValueError, match="different docking endpoints"):
        write_round_analysis(tmp_path / config.run_id, 1)


def test_offline_example_runs_and_terminal_distinguishes_baseline(tmp_path):
    root = Path(__file__).resolve().parents[1]
    path = root / "configs/demo-seed-baseline.json"
    config, components, _ = load_config(path)
    analysis_args = load_analysis(path, config, components)
    stream = StringIO()
    output = TerminalOutput(stream, console=Console(file=stream, color_system=None))
    summary = run_round(config, components, tmp_path, progress=output)
    directory = tmp_path / config.run_id / "round_001"
    analysis = write_round_analysis(tmp_path / config.run_id, 1, **analysis_args)
    output.finish(summary, directory, analysis=analysis)
    assert summary["counts"]["docking_succeeded"] == 4 and summary["budget"]["used"] == 5
    assert "SEED BASELINE" in stream.getvalue() and "Improvement vs seed" in stream.getvalue()
    assert "4 proposed" in stream.getvalue() and "4 docked" in stream.getvalue()
    assert output.rows["Baseline"]["state"] == "done"
