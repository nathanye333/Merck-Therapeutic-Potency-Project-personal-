"""PortfolioSelector and the round analysis wired through the real controller, state, and CLI.

Uses real RDKit chemistry and the real SQLite ledger with fake predictor/docker components, so no
API, model, or DOCKSTRING installation is needed. The controller is POSIX-only (run lock).
"""
import csv
import json
from pathlib import Path
import sys

import pytest

pytest.importorskip("fcntl", reason="the controller's run lock is POSIX-only")

from workflow_controller import Components, Measurement, RoundConfig, run_round  # noqa: E402
from workflow_controller.__main__ import load_analysis, load_config, main  # noqa: E402
from workflow_controller.adapters import DiverseSelector, RDKitChemistry  # noqa: E402
from workflow_controller.controller import molecule_id  # noqa: E402
from workflow_controller.state import ExperimentStore, write_json  # noqa: E402

from docking_selection.analysis import AnalysisConfig, write_round_analysis  # noqa: E402
from docking_selection.bridge import read_run  # noqa: E402
from docking_selection.dockability import DockabilityChecker  # noqa: E402
from docking_selection.fingerprints import Fingerprinter, FingerprintSpec  # noqa: E402
from docking_selection.selector import PortfolioSelector, SelectionConfig  # noqa: E402

REPO = Path(__file__).resolve().parents[1]
SEED = "c1ccccc1N"  # aniline
# Local children of the seed (same benzene scaffold) are predicted best, so potency alone would fill every slot with them.
LOCAL = {"Nc1ccc(C)cc1": -9.9, "Nc1ccc(O)cc1": -9.8, "Nc1ccc(Cl)cc1": -9.7, "Nc1ccc(F)cc1": -9.6}
DIVERSE = {"c1ccc2[nH]ccc2c1": -8.0, "NC(=O)c1cccs1": -7.9, "Oc1cccc2ccccc12": -7.8, "NC(=O)C1CCCC1": -7.0}
PREDICTED = {**LOCAL, **DIVERSE}


class ScriptedGenerator:
    signature = {"backend": "scripted"}

    def __init__(self, proposals, responses=None):
        self.proposals, self.responses, self.calls = proposals, responses, 0

    def generate(self, context, workdir):
        self.calls += 1
        result = {"proposals": self.proposals, "usage": {"api_calls": 0}}
        if self.responses is not None:
            result["designer_responses"] = self.responses
        return result


class TablePredictor:
    signature = {"backend": "table_predictor"}

    def __init__(self, table):
        self.table, self.calls = table, 0

    def predict(self, smiles):
        self.calls += 1
        return Measurement(self.table[smiles], "F2_docking_score", "kcal/mol", "minimize")


class TableDocker:
    """Docks to the predicted score minus 0.5, so docking and prediction agree in rank."""
    signature = {"backend": "table_docker"}

    def __init__(self, table):
        self.table, self.calls = table, []

    def dock(self, smiles, workdir):
        self.calls.append(smiles)
        result = {"measurement": Measurement(self.table[smiles] - 0.5, "F2_docking_score", "kcal/mol").to_dict(),
                  "artifacts": {}}
        write_json(workdir / "result.json", result)
        return result

    def recover(self, smiles, workdir):
        path = workdir / "result.json"
        return json.loads(path.read_text()) if path.exists() else None


class SpySelector:
    """Wraps a real selector, counting calls and keeping the contexts it received."""
    uses_context = True

    def __init__(self, inner):
        self.inner, self.contexts, self.signature = inner, [], inner.signature

    def select_detailed(self, candidates, limit, context=None):
        self.contexts.append(context)
        return self.inner.select_detailed(candidates, limit, context)

    @property
    def reference(self):
        return self.inner.reference


@pytest.fixture
def chemistry():
    return RDKitChemistry({"min_mw": 40, "max_mw": 500})


def make_proposals(chemistry):
    seed_id = molecule_id(chemistry.screen(SEED)["canonical_smiles"])
    canonical = {s: chemistry.screen(s)["canonical_smiles"] for s in PREDICTED}
    proposals = [{"smiles": s, "parent_id": seed_id if s in LOCAL else None, "hypothesis": "scripted"} for s in PREDICTED]
    responses = [
        {"seed_id": seed_id, "mode": "local", "candidates": [
            {"smiles": canonical[s], "parent_seed_id": seed_id, "mode": "local", "note": ""} for s in LOCAL]},
        {"seed_id": "other_seed", "mode": "diverse", "candidates": [
            {"smiles": canonical[s], "parent_seed_id": "other_seed", "mode": "diverse", "note": ""} for s in DIVERSE]},
    ]
    return proposals, responses, {canonical[s]: score for s, score in PREDICTED.items()}


def portfolio(chemistry, **overrides):
    settings = {"max_per_scaffold": None, "max_similarity": 1.0,
                "mode_allocation": {"local": 0.5, "diverse": 0.5}, "require_dockable": True, **overrides}
    return SpySelector(PortfolioSelector(
        FingerprintSpec.from_settings(chemistry.settings), SelectionConfig(**settings),
        dockability=DockabilityChecker(check_embedding=False)))


def build(tmp_path, chemistry, selector=None, run_id="sel", **config):
    proposals, responses, table = make_proposals(chemistry)
    generator = ScriptedGenerator(proposals, responses)
    predictor, docker = TablePredictor(table), TableDocker(table)
    selector = selector or portfolio(chemistry)
    components = Components(generator, chemistry, predictor, selector, docker)
    round_config = RoundConfig(run_id, max_proposals=20, docking_budget=config.pop("budget", 6),
                               docking_batch_size=3, seeds=(SEED,), **config)
    return round_config, components, generator, predictor, docker, selector


def test_quotas_reach_the_controller_and_report_is_saved(tmp_path, chemistry):
    config, components, generator, predictor, docker, selector = build(tmp_path, chemistry)
    summary = run_round(config, components, tmp_path)
    assert summary["status"] == "completed" and summary["counts"]["eligible"] == 8
    # Quotas {local: 1.5, diverse: 1.5} -> largest remainder gives the tie to "diverse" (name order): 2 diverse + 1 local,
    # even though every local molecule out-predicts every diverse one.
    docked = set(docker.calls)
    assert len(docked) == 3 and sum(s in {chemistry.screen(m)["canonical_smiles"] for m in DIVERSE} for s in docked) == 2
    assert chemistry.screen("Nc1ccc(C)cc1")["canonical_smiles"] in docked  # the best local one
    rows = {r["canonical_smiles"]: r for r in json.loads((tmp_path / "sel/round_001/candidates.json").read_text())}
    assert all(rows[s]["selection_reason"].startswith("portfolio_v1 | mode=") for s in docked)
    with (tmp_path / "sel/round_001/candidates.csv").open() as handle:
        reasons = [r["selection_reason"] for r in csv.DictReader(handle) if r["selected"] == "True"]
    assert len(reasons) == 3
    # The selector's report is persisted as its own stage, for the Critic.
    store = ExperimentStore(tmp_path / "sel/state.sqlite")
    report = store.payload(1, "selection_report")
    store.close()
    assert report["counts"]["selected"] == 3 and report["quotas"] == {"diverse": 2, "local": 1}
    assert {m for m in report["modes"]} == {"local", "diverse"}
    # Resuming reuses the saved selection: no component, and not the selector, is called again.
    assert run_round(config, components, tmp_path) == summary
    assert (generator.calls, predictor.calls, len(docker.calls), len(selector.contexts)) == (1, 8, 3, 1)


def test_selector_context_carries_provenance_seeds_and_earlier_attempts(tmp_path, chemistry):
    config, components, generator, _, docker, selector = build(tmp_path, chemistry)
    run_round(config, components, tmp_path)
    first = selector.contexts[0]
    assert first["round_id"] == 1 and first["target"] == "F2" and first["attempts"] == []
    assert [s["role"] for s in first["seeds"]] == ["seed"]
    assert {r["mode"] for r in first["generation"]["designer_responses"]} == {"local", "diverse"}
    # A second round sees round 1's completed dockings as history.
    generator.proposals = [{"smiles": "CCOc1ccccc1C(=O)N", "parent_id": None, "hypothesis": "round two"}]
    generator.responses = None
    components.predictor.table["CCOc1ccccc1C(=O)N"] = -7.5
    components.docker.table["CCOc1ccccc1C(=O)N"] = -7.5
    from dataclasses import replace
    run_round(replace(config, round_id=2), components, tmp_path)
    second = selector.contexts[1]
    assert second["round_id"] == 2 and len(second["attempts"]) == 3
    assert {a["status"] for a in second["attempts"]} == {"completed"}
    assert "designer_responses" not in second["generation"]


def test_legacy_selector_is_still_called_with_two_arguments(tmp_path, chemistry):
    class Legacy:
        signature = {"backend": "legacy"}

        def select(self, candidates, limit):
            return [{"candidate_id": c["candidate_id"], "reason": "legacy"} for c in candidates[:limit]]

    config, components, *_ = build(tmp_path, chemistry, selector=Legacy(), run_id="legacy")
    summary = run_round(config, components, tmp_path)
    assert summary["counts"]["selected"] == 3
    store = ExperimentStore(tmp_path / "legacy/state.sqlite")
    assert store.stage(1, "selection_report") is None  # no report from a selector that has none
    store.close()


def test_analysis_from_a_real_ledger_matches_the_controller_summary(tmp_path, chemistry):
    config, components, *_ = build(tmp_path, chemistry, run_id="ledger")
    summary = run_round(config, components, tmp_path)
    run_dir = tmp_path / "ledger"
    fingerprinter = Fingerprinter(FingerprintSpec.from_settings(chemistry.settings))
    analysis = write_round_analysis(run_dir, 1, AnalysisConfig(), fingerprinter=fingerprinter)
    best = summary["best_docked_this_round"]
    assert analysis["ranking"][0]["candidate_id"] == best["candidate_id"]
    assert analysis["ranking"][0]["score"] == best["measurement"]["score"]
    assert analysis["funnel"]["docked_ok"] == summary["counts"]["docking_succeeded"] == 3
    assert analysis["funnel"]["eligible"] == summary["counts"]["eligible"]
    assert analysis["improvement"]["improved"] is True and analysis["improvement"]["rounds_since_improvement"] == 0
    assert analysis["selection"]["quotas"] == {"diverse": 2, "local": 1}
    # Every docked molecule has a mode recovered from the Designer's per-seed records.
    assert {r["mode"] for r in analysis["ranking"]} == {"local", "diverse"}
    assert analysis["elites"]["size"] == 3
    # Predictions were within 0.5 of docking by construction.
    assert analysis["surrogate_agreement"]["n"] == 3
    # Files are written once and rebuilt byte-for-byte from the ledger.
    names = ["docking_analysis.json", "docking_ranking.csv", "elites.json"]
    before = {n: (run_dir / "round_001" / n).read_bytes() for n in names}
    write_round_analysis(run_dir, 1, AnalysisConfig(), fingerprinter=fingerprinter)
    assert before == {n: (run_dir / "round_001" / n).read_bytes() for n in names}
    # The same facts come from a live controller connection (sqlite3.Row factory) as from the file.
    store = ExperimentStore(run_dir / "state.sqlite")
    try:
        live = read_run(store.db)
        assert [r.candidate_id for r in live.records] == [r.candidate_id for r in read_run(run_dir).records]
    finally:
        store.close()


def write_demo_config(tmp_path, **blocks):
    config = {"mode": "demo",
              "round": {"run_id": "demo_sel", "round_id": 1, "max_proposals": 20, "docking_budget": 3,
                        "docking_batch_size": 3, "seed": 42, "seeds": ["c1ccccc1"]},
              "proposals_file": str(REPO / "examples" / "proposals.json"), "output_root": "runs", **blocks}
    path = tmp_path / "demo.json"
    path.write_text(json.dumps(config))
    return path


def test_load_config_defaults_to_the_part4_selector(tmp_path):
    path = write_demo_config(tmp_path)
    config, components, _ = load_config(path)
    assert isinstance(components.selector, DiverseSelector)
    assert load_analysis(path, config, components) is None


def test_load_config_builds_the_portfolio_selector_from_the_selection_block(tmp_path):
    path = write_demo_config(tmp_path, selection={
        "weights": {"potency": 1, "diversity": 0, "novelty": 0}, "max_per_scaffold": 3,
        "mode_allocation": {"local": 1}, "check_embedding": False})
    _, components, _ = load_config(path)
    assert isinstance(components.selector, PortfolioSelector)
    assert components.selector.signature["config"]["max_per_scaffold"] == 3
    assert components.selector.signature["config"]["w_diversity"] == 0
    assert components.selector.signature["dockability"]["check_embedding"] is False
    for bad in [{"surprise": 1}, {"weights": {"luck": 1}}, {"weights": 5}]:
        with pytest.raises(ValueError):
            load_config(write_demo_config(tmp_path, selection=bad))


def test_selection_settings_cannot_change_inside_a_saved_run(tmp_path):
    path = write_demo_config(tmp_path, selection={"check_embedding": False})
    config, components, root = load_config(path)
    summary = run_round(config, components, root)
    path = write_demo_config(tmp_path, selection={"check_embedding": False, "max_per_scaffold": 4})
    changed_config, changed_components, _ = load_config(path)
    with pytest.raises(ValueError, match="use a new run_id"):
        run_round(changed_config, changed_components, root)
    saved = json.loads((root / config.run_id / "round_001/summary.json").read_text())
    assert saved == summary


def test_load_analysis_validates_and_resolves_thresholds(tmp_path):
    path = write_demo_config(tmp_path, analysis={"elite_size": 4, "success_score_threshold": -2.5})
    config, components, _ = load_config(path)
    analysis = load_analysis(path, config, components)
    assert analysis["config"].elite.max_size == 4 and analysis["config"].success.score_threshold == -2.5
    assert analysis["dataset"] is None and analysis["reference"] is None
    for bad in [{"elite_size": 4, "nonsense": 1},
                {"elite_score_threshold": -9, "elite_dataset_top_fraction": 0.01},
                {"success_dataset_top_fraction": 0.01}]:
        path = write_demo_config(tmp_path, analysis=bad)
        config, components, _ = load_config(path)
        with pytest.raises(ValueError):
            load_analysis(path, config, components)


def test_command_line_runs_selection_and_writes_the_analysis(tmp_path, monkeypatch, capsys):
    path = write_demo_config(
        tmp_path, selection={"max_per_scaffold": 2, "check_embedding": False},
        analysis={"elite_size": 5, "success_score_threshold": -3.0})
    monkeypatch.setattr(sys, "argv", ["workflow_controller", "--config", str(path)])
    assert main() == 0
    output = capsys.readouterr()
    assert "docking_analysis.json" in output.err and output.out == ""
    steps = ["NEW EXPERIMENT", "Generation", "Chemistry", "Scoring",
             "Selection", "Docking", "Analysis", "3 reports saved"]
    positions = [output.err.index(step) for step in steps]
    assert positions == sorted(positions)
    round_dir = tmp_path / "runs/demo_sel/round_001"
    analysis = json.loads((round_dir / "docking_analysis.json").read_text())
    assert analysis["funnel"]["docked_ok"] == 3 and analysis["round_id"] == 1
    assert any("synthetic" in note.lower() for note in analysis["notes"])  # the demo's scores are synthetic
    names = ("summary.json", "config.json", "candidates.json", "candidates.csv", "docking_results.csv", "events.jsonl",
             "docking_analysis.json", "docking_ranking.csv", "elites.json")
    first = {name: (round_dir / name).read_bytes() for name in names}
    from workflow_controller.adapters import FixedGenerator
    from workflow_controller.demo import DemoPredictor, DemoDocker

    def unexpected(*args, **kwargs):
        pytest.fail("a completed round must not generate, score, select, or dock again")

    for component, method in [(FixedGenerator, "generate"), (DemoPredictor, "predict"),
                              (PortfolioSelector, "select_detailed"), (DemoDocker, "dock")]:
        monkeypatch.setattr(component, method, unexpected)
    assert main() == 0
    resumed = capsys.readouterr()
    assert "LOADING SAVED RESULTS" in resumed.err and "No new LLM calls" in resumed.err
    assert "3 reports saved" in resumed.err and "fixed proposals" not in resumed.err
    assert {name: (round_dir / name).read_bytes() for name in names} == first


FUZZ_POOL = [
    "CC(=O)Oc1ccccc1C(=O)O", "Cn1cnc2c1c(=O)n(C)c(=O)n2C", "c1ccc2[nH]ccc2c1", "CC(C)Cc1ccc(C(C)C(=O)O)cc1",
    "COc1ccc(cc1)C(=O)Nc1ccc(Cl)cc1", "COc1ccc(cc1)C(=O)Nc1ccc(F)cc1", "COc1ccc(cc1)C(=O)Nc1ccc(C)cc1",
    "Cc1ccc(cc1)S(=O)(=O)Nc1ccccc1", "OC(=O)CCc1c[nH]c2ccccc12", "c1ccc2c(c1)ccc1ccccc12",
    "O=C1CCCN1c1ccc(cc1)S(N)(=O)=O", "CCCCCC(=O)O", "CCCCCCN", "Clc1ccccc1CCN", "Clc1ccccc1CCCN", "Fc1ccccc1CCCN",
    "c1ccccc1CCN", "c1ccccc1CCCN", "NC(=O)c1cccs1", "Oc1cccc2ccccc12", "CC(=O)Nc1ccc(O)cc1", "CC(=O)Nc1ccc(OC)cc1",
    "c1ccncc1CCN", "COc1ccccc1CCN", "CCNC(=O)c1ccccc1", "CNC(=O)c1ccccc1", "NC(=O)c1ccccc1", "OC(=O)c1ccccc1O",
]


@pytest.mark.parametrize("direction", ["minimize", "maximize"])
def test_potency_only_portfolio_matches_the_real_part4_selector_on_random_inputs(chemistry, direction):
    """Not a reimplementation: the controller's own DiverseSelector, over seeded random candidate sets with many tied scores."""
    import random
    rng = random.Random(2024 if direction == "minimize" else 2025)
    spec = FingerprintSpec.from_settings(chemistry.settings)
    checked = 0
    for _ in range(120):
        smiles = rng.sample(FUZZ_POOL, rng.randint(4, len(FUZZ_POOL)))
        rows = [{"candidate_id": f"id_{rng.randrange(10 ** 6):06d}_{i}", "canonical_smiles": chemistry.screen(s)["canonical_smiles"],
                 "prediction": {"score": round(rng.uniform(-10, -5), 1), "endpoint": "F2_docking_score",
                                "units": "kcal/mol", "direction": direction}} for i, s in enumerate(smiles)]
        limit, cap = rng.randint(1, 8), rng.choice([1.0, 0.85, 0.6, 0.4])
        expected = [s["candidate_id"] for s in DiverseSelector(chemistry, cap).select(rows, limit)]
        portfolio_only = PortfolioSelector(spec, SelectionConfig(
            w_potency=1.0, w_diversity=0.0, w_novelty=0.0, max_similarity=cap, max_per_scaffold=None,
            require_dockable=False))
        assert [s["candidate_id"] for s in portfolio_only.select(rows, limit)] == expected
        checked += len(expected)
    assert checked > 200  # the comparison selected a meaningful number of molecules, not mostly empty lists
