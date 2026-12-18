"""Supplementary descriptors preserve the experiment ledger and remain reproducible."""
import csv
import json
from pathlib import Path
import sqlite3

import pytest

from workflow_controller import Components, RoundConfig, run_round
from workflow_controller.adapters import FixedGenerator, RDKitChemistry, DiverseSelector
from workflow_controller.demo import DemoDocker, DemoPredictor
from workflow_controller import molecule_metrics as metrics
from workflow_controller.state import ExperimentStore, encode


SEED = "COc1cccc(Nc2ncnc3ccccc23)c1"
VIEWS = Path(__file__).resolve().parents[1] / "examples/readable-views.sql"


def test_reference_scores_and_invalid_structure():
    # Fixed reference values from the installed RDKit implementation, independent
    # of the wrapper. Catch swapped columns/scales and accidental input changes.
    actual = metrics.calculate_metrics(SEED)
    assert actual["status"] == "completed" and actual["errors"] == {}
    assert actual["qed"] == pytest.approx(0.774783826983707, abs=1e-6)
    assert actual["sa_score"] == pytest.approx(1.714860481986058, abs=1e-6)
    for smiles in ("not a smiles", "", None):
        result = metrics.calculate_metrics(smiles)
        assert result["status"] == "failed"
        assert result["qed"] is result["sa_score"] is None


def test_one_metric_failure_preserves_the_other(monkeypatch):
    from rdkit.Contrib.SA_Score import sascorer

    def fail(_):
        raise ValueError("test calculation failure")

    monkeypatch.setattr(sascorer, "calculateScore", fail)
    result = metrics.calculate_metrics(SEED)
    assert result["status"] == "partial"
    assert result["qed"] == pytest.approx(0.774783826983707)
    assert result["sa_score"] is None
    assert result["errors"] == {"sa_score": "ValueError"}


def test_backfill_preserves_original_data_caches_and_installs_views(tmp_path, monkeypatch):
    path = tmp_path / "state.sqlite"
    store = ExperimentStore(path)
    config = RoundConfig("metrics")
    store.initialize(config, {})
    store.add_molecule(0, {"candidate_id": "seed", "canonical_smiles": SEED, "role": "seed"})
    store.add_molecule(1, {"candidate_id": "candidate", "canonical_smiles": "CCO", "proposal_id": "proposal_0001"})
    store.add_molecule(2, {"candidate_id": "later", "canonical_smiles": "CCCC"})
    store.set_stage(1, "seed_baseline", "completed", {"candidate_id": "seed"})
    store.reserve(1, "test_key", {"candidate_id": "candidate", "canonical_smiles": "CCO"}, 5)
    tables = ("run", "rounds", "stages", "molecules", "attempts", "events")
    before = {name: list(map(tuple, store.db.execute(f"SELECT * FROM {name}"))) for name in tables}
    store.close()

    assert metrics.main(["--database", str(path)]) == 0
    with sqlite3.connect(path) as db:
        after = {name: db.execute(f"SELECT * FROM {name}").fetchall() for name in tables}
        assert after == before
        assert db.execute("SELECT COUNT(*) FROM molecule_metrics").fetchone()[0] == 3
        db.executescript(VIEWS.read_text())
        db.executescript(VIEWS.read_text())  # Reapplying upgrades the same two views.
        seed = db.execute("SELECT qed,sa_score,metrics_status FROM molecule_results WHERE molecule_id='seed'").fetchone()
        assert seed == (0.775, 1.715, "completed")
        assert db.execute("SELECT COUNT(*) FROM molecule_results").fetchone()[0] == 3
        with pytest.raises(sqlite3.OperationalError, match="view"):
            db.execute("UPDATE molecule_results SET qed=0.5")

    directory = tmp_path / "round_001"
    rows = json.loads((directory / "molecule_metrics.json").read_text())
    assert {row["molecule_id"] for row in rows} == {"seed", "candidate"}  # No future round leakage.
    assert rows[0]["role"] == "seed"
    assert rows[0]["provenance"]["sa_score"]["direction"] == "minimize"
    assert len(rows[0]["provenance"]["sa_score"]["fragment_data_sha256"]) == 64
    with (directory / "molecule_metrics.csv").open() as handle:
        assert len(list(csv.DictReader(handle))) == 2
    exports_before = {p.name: p.read_bytes() for p in directory.iterdir()}

    def unexpected(_):
        pytest.fail("Unchanged metrics must be reused")

    monkeypatch.setattr(metrics, "calculate_metrics", unexpected)
    assert metrics.main(["--database", str(path)]) == 0
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == exports_before


def test_changed_structure_or_provenance_invalidates_metric_cache(tmp_path, monkeypatch):
    store = ExperimentStore(tmp_path / "state.sqlite")
    store.add_molecule(0, {"candidate_id": "seed", "canonical_smiles": SEED})
    assert metrics.update_metrics(store.db) == 1
    assert metrics.update_metrics(store.db) == 0
    with store.db:
        store.db.execute("UPDATE molecules SET payload=?", (encode({"canonical_smiles": "CCO"}),))
    assert metrics.update_metrics(store.db) == 1
    original = metrics.metric_provenance()
    monkeypatch.setattr(metrics, "metric_provenance", lambda: {**original, "rdkit_version": "test_changed_version"})
    assert metrics.update_metrics(store.db) == 1
    store.close()


def test_new_run_enriches_seed_and_candidates_and_resume_only_reads(tmp_path, monkeypatch):
    chemistry = RDKitChemistry()
    components = Components(FixedGenerator([{"smiles": "CCO", "hypothesis": "test", "parent_id": None}]),
                            chemistry, DemoPredictor(), DiverseSelector(chemistry), DemoDocker())
    config = RoundConfig("metrics_run", seeds=(SEED,), max_proposals=1, docking_budget=2,
                         docking_batch_size=1, dock_seed_baseline=True)
    summary = run_round(config, components, tmp_path)
    assert summary["status"] == "completed" and summary["budget"]["used"] == 2
    directory = tmp_path / config.run_id / "round_001"
    rows = json.loads((directory / "molecule_metrics.json").read_text())
    assert len(rows) == 2 and all(row["status"] == "completed" for row in rows)
    assert {row["role"] for row in rows} == {"seed", "candidate"}
    before = {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}

    def unexpected(_):
        pytest.fail("Resume must not recompute metrics")

    monkeypatch.setattr(metrics, "calculate_metrics", unexpected)
    assert run_round(config, components, tmp_path) == summary
    assert {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()} == before


def test_cli_does_not_create_a_missing_database(tmp_path):
    path = tmp_path / "missing.sqlite"
    with pytest.raises(SystemExit):
        metrics.main(["--database", str(path)])
    assert not path.exists()
