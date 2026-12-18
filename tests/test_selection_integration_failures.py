"""Failure, recovery, and configuration paths of the selection hook in the controller.

Shares its fixtures with test_selection_integration.py (and so is skipped where the controller cannot import).
"""
import json
import shutil
import sys

import pytest

from .test_selection_integration import (  # noqa: E402  (importing it also skips this module without fcntl)
    DiverseSelector, ExperimentStore, REPO, SpySelector, build, chemistry, load_analysis, load_config, main,
    portfolio, read_run, run_round, write_demo_config)


def stage_state(tmp_path, run_id):
    store = ExperimentStore(tmp_path / run_id / "state.sqlite")
    try:
        return {"selection": store.stage(1, "selection"), "report": store.stage(1, "selection_report"),
                "used": len(store.attempts())}
    finally:
        store.close()


# --- the crash window and failing selectors -------------------------------------------------------------------


def test_crash_between_saving_the_report_and_completing_selection_resumes_cleanly(tmp_path, chemistry, monkeypatch):
    config, components, generator, predictor, docker, selector = build(tmp_path, chemistry, run_id="crash")
    original = ExperimentStore.set_stage

    def crash_when_selection_would_complete(self, rid, name, status, payload):
        if name == "selection" and status == "completed":
            raise KeyboardInterrupt()
        return original(self, rid, name, status, payload)

    with monkeypatch.context() as scoped:
        scoped.setattr(ExperimentStore, "set_stage", crash_when_selection_would_complete)
        with pytest.raises(KeyboardInterrupt):
            run_round(config, components, tmp_path)
    interrupted = stage_state(tmp_path, "crash")
    # The report was saved first and the selection was not: nothing was docked, and the report must not stand in for a selection.
    assert interrupted["report"]["status"] == "completed" and interrupted["selection"]["status"] != "completed"
    assert interrupted["used"] == 0 and docker.calls == []
    assert read_run(tmp_path / "crash").rounds[1]["selection_report"] is None
    resumed = run_round(config, components, tmp_path)
    assert resumed["status"] == "completed" and resumed["counts"]["docking_succeeded"] == 3
    assert (generator.calls, predictor.calls, len(docker.calls), len(selector.contexts)) == (1, 8, 3, 2)
    # The recovered run equals a run that never crashed.
    control, control_components, *_ = build(tmp_path, chemistry, run_id="control")
    run_round(control, control_components, tmp_path)
    clean, recovered = stage_state(tmp_path, "control"), stage_state(tmp_path, "crash")
    assert clean["selection"]["payload"] == recovered["selection"]["payload"]
    assert clean["report"]["payload"] == recovered["report"]["payload"]
    assert read_run(tmp_path / "crash").rounds[1]["selection_report"] == clean["report"]["payload"]


class Exploding(SpySelector):
    def select_detailed(self, candidates, limit, context=None):
        raise RuntimeError("selector failure")


class NonFiniteReport(SpySelector):
    def select_detailed(self, candidates, limit, context=None):
        selection, report = self.inner.select_detailed(candidates, limit, context)
        return selection, {**report, "broken": float("nan")}


@pytest.mark.parametrize("selector_class,error", [(Exploding, RuntimeError), (NonFiniteReport, ValueError)])
def test_a_failing_selector_fails_the_round_before_any_docking_slot_is_spent(tmp_path, chemistry, selector_class, error):
    selector = selector_class(portfolio(chemistry).inner)
    config, components, _, _, docker, _ = build(tmp_path, chemistry, selector=selector, run_id="bad")
    with pytest.raises(error):
        run_round(config, components, tmp_path)
    summary = json.loads((tmp_path / "bad/round_001/summary.json").read_text())
    assert summary["status"] == "failed" and summary["budget"]["used"] == 0 and docker.calls == []
    assert stage_state(tmp_path, "bad")["selection"]["status"] == "failed"


def test_a_context_aware_selector_without_select_detailed_gets_the_context(tmp_path, chemistry):
    seen = []

    class Plain:
        uses_context = True
        signature = {"backend": "plain_context"}

        def select(self, candidates, limit, context=None):
            seen.append(context)
            return [{"candidate_id": c["candidate_id"], "reason": "plain"} for c in candidates[:limit]]

    config, components, *_ = build(tmp_path, chemistry, selector=Plain(), run_id="plain")
    summary = run_round(config, components, tmp_path)
    assert summary["counts"]["selected"] == 3 and len(seen) == 1
    assert set(seen[0]) == {"round_id", "target", "seeds", "generation", "attempts"}
    assert stage_state(tmp_path, "plain")["report"] is None  # no select_detailed, so no report stage


# --- configuration --------------------------------------------------------------------------------------------


def test_dataset_block_rules_are_strict(tmp_path):
    base = {"path": "missing.tsv"}
    for bad in [{**base, "bogus": 1}, {**base, "use_as_reference": "false"}, {**base, "use_as_reference": 0},
                {**base, "reference_top_n": 0}, {**base, "reference_top_n": "5"}, {"path": ""}, {"path": 7}]:
        with pytest.raises(ValueError):
            load_config(write_demo_config(tmp_path, selection={"check_embedding": False}, dockstring_dataset=bad))
    # Without a selection block the Part 4 selector has no use for a novelty reference: say so instead of ignoring it.
    with pytest.raises(ValueError, match="needs a selection block"):
        load_config(write_demo_config(tmp_path, dockstring_dataset={"path": "x.tsv", "use_as_reference": True}))
    # A dataset used only by the analysis is fine, and a typo in it is still caught.
    _, components, _ = load_config(write_demo_config(tmp_path, dockstring_dataset={"path": "x.tsv",
                                                                                   "use_as_reference": False}))
    assert isinstance(components.selector, DiverseSelector)
    with pytest.raises(ValueError):
        load_config(write_demo_config(tmp_path, dockstring_dataset={"path": "x.tsv", "typo": 1}))


def test_boolean_options_must_be_booleans(tmp_path):
    for selection in [{"check_embedding": "false"}, {"check_embedding": 0}, {"require_dockable": "no"},
                      {"exclude_reference_members": 1}]:
        with pytest.raises(ValueError):
            load_config(write_demo_config(tmp_path, selection=selection))
    path = write_demo_config(tmp_path, analysis={"require_novel": "no"})
    config, components, _ = load_config(path)
    with pytest.raises(ValueError):
        load_analysis(path, config, components)


def test_the_selection_preflight_inherits_the_controllers_heavy_atom_limit(tmp_path):
    path = write_demo_config(tmp_path, limits={"min_mw": 40, "max_mw": 500, "max_heavy_atoms": 12,
                                               "max_rotatable_bonds": 8}, selection={"check_embedding": False})
    _, components, _ = load_config(path)
    assert components.selector.signature["dockability"]["max_heavy_atoms"] == 12


def test_dataset_derived_thresholds_refuse_synthetic_scores(tmp_path):
    tsv = tmp_path / "ds.tsv"
    tsv.write_text("inchikey\tsmiles\tF2\nAAAAAAAAAAAAAA-BBBBBBBBSA-N\tCCO\t-5.0\nCCCCCCCCCCCCCC-DDDDDDDDSA-N\tCCN\t-6.0\n")
    path = write_demo_config(tmp_path, dockstring_dataset={"path": str(tsv), "use_as_reference": False},
                             analysis={"elite_dataset_top_fraction": 0.5})
    config, components, _ = load_config(path)
    with pytest.raises(ValueError, match="synthetic"):
        load_analysis(path, config, components)


# --- the command line -----------------------------------------------------------------------------------------


def test_the_offline_demo_selection_config_runs_end_to_end(tmp_path, monkeypatch, capsys):
    shutil.copytree(REPO / "configs", tmp_path / "configs")
    shutil.copytree(REPO / "examples", tmp_path / "examples")
    monkeypatch.setattr(sys, "argv", ["workflow_controller", "--config", str(tmp_path / "configs/demo-selection.json")])
    assert main() == 0
    assert "3 reports saved" in capsys.readouterr().err
    report = json.loads((tmp_path / "runs/demo_selection/round_001/docking_analysis.json").read_text())
    assert report["selection"]["counts"]["selected"] == 3 and report["funnel"]["docked_ok"] == 3
    # The demo's fixed proposals carry no provenance, and the report says the quotas could not be applied.
    assert report["selection"]["warnings"]


def test_a_failure_of_only_the_analysis_step_says_so_and_a_rerun_retries_only_it(tmp_path, monkeypatch, capsys):
    path = write_demo_config(tmp_path, selection={"check_embedding": False}, analysis={"elite_size": 5})
    monkeypatch.setattr(sys, "argv", ["workflow_controller", "--config", str(path)])
    import docking_selection.analysis as analysis_module
    real = analysis_module.write_round_analysis

    def fail(*args, **kwargs):
        raise OSError("disk full (simulated)")

    monkeypatch.setattr(analysis_module, "write_round_analysis", fail)
    assert main() == 1
    err = capsys.readouterr().err
    assert "and saved" in err and "analysis step failed" in err and "disk full" in err
    monkeypatch.setattr(analysis_module, "write_round_analysis", real)
    assert main() == 0
    assert (tmp_path / "runs/demo_sel/round_001/docking_analysis.json").exists()
