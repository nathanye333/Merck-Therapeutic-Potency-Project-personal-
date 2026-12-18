"""Small native Chemprop fixtures verify training/inference without downloaded weights."""
import json
from importlib.metadata import version
from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.native


def test_test_labels_cannot_change_training_and_bundle_reproduces_predictions(tmp_path):
    torch = pytest.importorskip("torch")
    pytest.importorskip("chemprop")
    from chemprop import nn
    from workflow_controller.potency_data import PREPROCESSING
    from workflow_controller.potency_training import HEAD, dataset, infer, train_member
    from workflow_controller.potency import PotencyPredictor
    from workflow_controller.state import digest, file_hash, write_json

    torch.set_num_threads(2)
    torch.manual_seed(123)
    # Tiny random fixture encoder; verifies plumbing, never scientific accuracy.
    config = {"d_v": 72, "d_e": 14, "d_h": 16, "depth": 2}
    mp = nn.BondMessagePassing(**config)
    foundation = {"hyper_parameters": config, "state_dict": mp.state_dict()}
    smiles = ["CCO", "CCN", "CCC", "CCCC", "CCOC", "CCNC", "CCCO", "CCCCO"]
    ds = dataset(smiles)
    y = np.array([5.0, 6.0, 7.0, 8.0, 6.2, 7.1, 8.1, 5.9])
    split = {"train": [0, 1, 2, 3], "validation": [4, 5], "test": [6, 7]}
    first, model, mean, scale = train_member(ds, y, split, foundation, tmp_path / "first.pt",
        frozen=False, seed=17, max_epochs=2, patience=2)
    expected = infer(model, ds).flatten().numpy() * scale + mean
    changed = y.copy()
    changed[split["test"]] = [1000, -1000]
    second, second_model, second_mean, second_scale = train_member(ds, changed, split, foundation,
        tmp_path / "second.pt", frozen=False, seed=17, max_epochs=2, patience=2)
    assert mean == second_mean == 6.5 and scale == second_scale
    np.testing.assert_array_equal(expected, infer(second_model, ds).flatten().numpy() * scale + mean)
    write_json(tmp_path / "training_reference.json", [{"smiles": smiles[i]} for i in split["train"]])
    write_json(tmp_path / "evaluation.json", {"benchmark_passed": False, "similarity_bins": []})
    from workflow_controller import potency_data
    manifest = {"schema_version": 1, "inference_contract_version": 1, "endpoint": "human_thrombin_pic50",
                "target": "CHEMBL204", "units": "-log10(M)", "direction": "maximize",
                "preprocessing": PREPROCESSING, "preprocessing_code_sha256": file_hash(potency_data.__file__),
                "head_config": HEAD, "members": [first, second],
                "versions": {k: version(k) for k in ("torch", "chemprop", "rdkit")},
                "files": {name: file_hash(tmp_path / name) for name in ("evaluation.json", "training_reference.json")}}
    manifest["model_id"] = "f2_pic50_" + digest(manifest)[:20]
    write_json(tmp_path / "manifest.json", manifest)
    predictor = PotencyPredictor(tmp_path)
    actual = predictor.predict_many(smiles)
    np.testing.assert_allclose([r["predicted_pic50"] for r in actual], expected, atol=1e-5)
    assert all(r["ensemble_sd"] == pytest.approx(0) for r in actual)
    assert actual[0]["nearest_training_similarity"] == 1.0
    assert actual[0]["applicability_status"] == "benchmark_not_passed"

    # Exercise final evaluation and bundle construction on the tiny fixture.
    from workflow_controller.potency_training import finalize_evaluation
    dataset_dir = tmp_path / "dataset"
    dataset_dir.mkdir()
    write_json(dataset_dir / "dataset.json", [{"structure_id": str(i), "smiles": s, "pic50": float(y[i])}
                                               for i, s in enumerate(smiles)])
    write_json(dataset_dir / "splits.json", {"scaffold": split, "publication": split})
    write_json(dataset_dir / "curation_report.json", {"preprocessing": PREPROCESSING})
    torch.save(foundation, tmp_path / "foundation.pt")
    pub = tmp_path / "publication"
    pub.mkdir()
    train_member(ds, y, split, foundation, pub / "publication_17.pt", frozen=True,
                 seed=17, max_epochs=2, patience=2)
    protocol = {"max_epochs": 2, "patience": 2, "dataset_sha256": file_hash(dataset_dir / "dataset.json"),
                "splits_sha256": file_hash(dataset_dir / "splits.json"),
                "foundation_sha256": file_hash(tmp_path / "foundation.pt")}
    finalized = finalize_evaluation(dataset_dir, tmp_path / "foundation.pt", tmp_path, first,
                                    [first, second], protocol, publication_dir=pub)
    assert finalized["deployment_status"] == "research_only"
    after = PotencyPredictor(tmp_path).predict_many(smiles)
    np.testing.assert_allclose([r["predicted_pic50"] for r in after], expected, atol=1e-5)
    with pytest.raises(ValueError, match="inputs differ"):
        finalize_evaluation(dataset_dir, tmp_path / "foundation.pt", tmp_path, first,
                            [first, second], protocol | {"dataset_sha256": "wrong"}, publication_dir=pub)
    with (tmp_path / "first.pt").open("ab") as f:
        f.write(b"tampered")
    with pytest.raises(ValueError, match="identity mismatch"):
        PotencyPredictor(tmp_path)
