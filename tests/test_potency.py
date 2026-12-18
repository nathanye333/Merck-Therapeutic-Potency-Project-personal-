"""Potency endpoint correctness, leakage boundaries, and append-only enrichment."""
from dataclasses import replace
import json
import math
from pathlib import Path
import sqlite3

import pytest

from workflow_controller import potency
from workflow_controller.potency_data import assay_exclusion, curate, group_split, pic50, standardize
from workflow_controller.state import ExperimentStore, encode
from workflow_controller.molecule_metrics import update_metrics


def example_activity(**changes):
    return {"activity_id": 1, "molecule_chembl_id": "CHEMBL1", "target_chembl_id": "CHEMBL204",
            "assay_chembl_id": "A1", "document_chembl_id": "D1", "assay_type": "B",
            "standard_type": "IC50", "standard_units": "nM", "standard_relation": "=",
            "standard_value": 10, "canonical_smiles": "CCO", **changes}


def example_assay(**changes):
    return {"assay_chembl_id": "A1", "target_chembl_id": "CHEMBL204", "confidence_score": 9,
            "assay_organism": "Homo sapiens", "assay_type": "B", "description": "Inhibition of human thrombin",
            **changes}


def test_units_and_exact_measurements_only():
    assert pic50(1) == 9 and pic50(1000) == 6 and pic50(10000) == 5
    for value, unit, relation in [(0, "nM", "="), (-1, "nM", "="), (True, "nM", "="),
                                   (float("nan"), "nM", "="), (10, "uM", "="), (100, "nM", ">")]:
        with pytest.raises(ValueError):
            pic50(value, unit, relation)


def test_curation_deduplicates_and_preserves_exclusion_evidence():
    a = example_activity()
    records = [a, a | {"activity_id": 2}, a | {"activity_id": 3, "standard_type": "Ki"},
               a | {"activity_id": 4, "canonical_smiles": "CCC", "standard_value": 1},
               a | {"activity_id": 5, "canonical_smiles": "CCC", "standard_value": 1000}]
    rows, audit = curate(records, [example_assay()])
    assert len(rows) == 1 and rows[0]["pic50"] == 8
    assert rows[0]["record_count"] == 1
    assert [r["reason"] for r in audit] == [None, "duplicate_structure_assay_value", "not_ic50",
                                           "conflicting_structure_measurements", "conflicting_structure_measurements"]
    for desc in ("human thrombin in plasma", "human thrombin platelet aggregation", "thrombin (unknown origin)",
                 "human thrombin mutant R97A", "human thrombin clotting assay"):
        assert assay_exclusion(a, example_assay(description=desc))
    assert assay_exclusion(a, example_assay(confidence_score=8))
    assert standardize("CC[NH3+].[Cl-]") == standardize("CCN")


def test_scaffold_and_connected_publication_groups_never_cross_splits():
    rows = [{"scaffold": f"scaffold_{i // 3}", "document_ids": [f"doc_{i // 4}"]} for i in range(48)]
    rows[4]["document_ids"].append("doc_0")  # Shared compound joins entire source groups.
    for key in ("scaffold", "document_ids"):
        split = group_split(rows, key)
        assert split == group_split(rows, key)
        assert sorted(sum(split.values(), [])) == list(range(48))
        groups = []
        for indices in split.values():
            groups.append({v for i in indices for v in (rows[i][key] if key == "document_ids" else [rows[i][key]])})
        assert not groups[0] & groups[1] and not groups[0] & groups[2] and not groups[1] & groups[2]


class FakePredictor:
    def __init__(self, model_id="model_v1", shift=0):
        self.manifest = {"model_id": model_id, "endpoint": "human_thrombin_pic50", "direction": "maximize"}
        self.calls, self.shift = [], shift

    def predict_many(self, smiles):
        self.calls.append(smiles)
        return [{"standardized_smiles": s, "predicted_pic50": (7 if s == "CCO" else 8) + self.shift,
                 "ensemble_sd": 0.2, "nearest_training_similarity": 0.3,
                 "applicability_status": "low_similarity"} for s in smiles]


def populate(path):
    store = ExperimentStore(path)
    from workflow_controller import RoundConfig
    store.initialize(RoundConfig("potency"), {})
    store.add_molecule(0, {"candidate_id": "seed", "canonical_smiles": "CCO", "role": "seed"})
    store.add_molecule(1, {"candidate_id": "candidate", "canonical_smiles": "CCN", "eligible": True,
                           "proposal_id": "proposal_0001"})
    store.add_molecule(2, {"candidate_id": "future", "canonical_smiles": "CCN"})
    store.set_stage(1, "seed_baseline", "completed", {"candidate_id": "seed"})
    return store


def test_backfill_caching_versions_and_readable_parent_comparison(tmp_path):
    store = populate(tmp_path / "state.sqlite")
    tables = ("run", "rounds", "stages", "molecules", "attempts", "events")
    before = {t: list(map(tuple, store.db.execute(f"SELECT * FROM {t}"))) for t in tables}
    predictor = FakePredictor()
    assert potency.update_predictions(store.db, predictor, 1) == 2
    assert potency.update_predictions(store.db, predictor, 1) == 0
    assert len(predictor.calls) == 1
    potency.export_predictions(store.db, tmp_path, 1)
    rows = json.loads((tmp_path / "potency_predictions.json").read_text())
    assert len(rows) == 2 and rows[1]["pic50_vs_seed"] == 1
    assert rows[0]["pic50_vs_seed"] is None
    update_metrics(store.db)
    sql = (Path(__file__).resolve().parents[1] / "examples/readable-views.sql").read_text()
    store.db.executescript(sql)
    assert tuple(store.db.execute("SELECT predicted_pic50,pic50_vs_seed FROM molecule_results WHERE molecule_id='candidate'").fetchone()) == (8, 1)
    newer = FakePredictor("model_v2", 1)
    assert potency.update_predictions(store.db, newer, 1) == 2
    assert store.db.execute("SELECT COUNT(*) FROM molecule_potency_predictions").fetchone()[0] == 4
    assert store.db.execute("SELECT predicted_pic50 FROM molecule_results WHERE molecule_id='candidate'").fetchone()[0] == 9
    assert {t: list(map(tuple, store.db.execute(f"SELECT * FROM {t}"))) for t in tables} == before
    with pytest.raises(sqlite3.OperationalError):
        store.db.execute("UPDATE molecule_results SET predicted_pic50=9")
    # Changed structures cannot reuse or display the previous prediction.
    with store.db:
        store.db.execute("UPDATE molecules SET payload=? WHERE id='candidate'", (encode({"canonical_smiles": "CCCC"}),))
    assert store.db.execute("SELECT predicted_pic50 FROM molecule_results WHERE molecule_id='candidate'").fetchone()[0] is None
    assert potency.update_predictions(store.db, newer, 1) == 1
    store.close()


def test_failed_or_misordered_batch_never_attaches_wrong_scores(tmp_path):
    store = populate(tmp_path / "state.sqlite")
    predictor = FakePredictor()
    original = predictor.predict_many
    predictor.predict_many = lambda smiles: list(reversed(original(smiles)))
    assert potency.update_predictions(store.db, predictor, 1) == 2
    results = store.db.execute("SELECT prediction_status,predicted_pic50 FROM molecule_potency_predictions").fetchall()
    assert all(tuple(r) == ("failed", None) for r in results)
    assert potency.update_predictions(store.db, predictor, 1) == 0
    store.close()


def test_applicability_never_calls_ensemble_sd_confidence():
    report = {"benchmark_passed": True, "similarity_bins": [{"lower": 0.4, "upper": 0.6, "n": 20, "mae": 0.8}]}
    assert potency.applicability(0.2, report) == "low_similarity"
    assert potency.applicability(0.5, report) == "within_evaluated_similarity_range"
    assert potency.applicability(0.9, report) == "insufficient_validation"
    assert potency.applicability(0.5, report | {"benchmark_passed": False}) == "benchmark_not_passed"
    report["publication_test"] = {"chemeleon_frozen_single": {"mae": 1, "spearman": -0.1}, "mean": {"mae": 1.2}}
    assert potency.applicability(0.5, report) == "source_generalization_unproven"


def test_model_contract_and_missing_database_fail_closed(tmp_path):
    with pytest.raises(SystemExit):
        potency.main(["--database", str(tmp_path / "missing.sqlite"), "--model-dir", str(tmp_path)])
    assert not (tmp_path / "missing.sqlite").exists()
    (tmp_path / "manifest.json").write_text(json.dumps({"endpoint": "F2_docking_score"}))
    with pytest.raises(ValueError, match="pIC50"):
        potency.PotencyPredictor(tmp_path)


def test_completed_round_can_add_potency_without_repeating_scientific_work(tmp_path):
    from workflow_controller import Components, RoundConfig, run_round
    from workflow_controller.adapters import FixedGenerator, RDKitChemistry, DiverseSelector
    from workflow_controller.demo import DemoDocker, DemoPredictor
    chemistry = RDKitChemistry()
    components = Components(FixedGenerator([{"smiles": "CCN", "hypothesis": "test", "parent_id": None}]),
                            chemistry, DemoPredictor(), DiverseSelector(chemistry), DemoDocker())
    config = RoundConfig("potency_resume", seeds=("CCO",), max_proposals=1, docking_budget=2,
                         docking_batch_size=1, dock_seed_baseline=True)
    first = run_round(config, components, tmp_path)
    p = FakePredictor()
    components = replace(components, potency=p)
    assert run_round(config, components, tmp_path) == first
    assert len(p.calls) == 1
    assert run_round(config, components, tmp_path) == first
    assert len(p.calls) == 1
    rows = json.loads((tmp_path / config.run_id / "round_001/potency_predictions.json").read_text())
    assert len(rows) == 2 and {r["role"] for r in rows} == {"seed", "candidate"}
