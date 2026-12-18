"""Local CheMeleon fine-tuning, baselines, and locked scaffold/publication evaluation.

Uses Chemprop's graph encoder and regression head with an explicit PyTorch loop.
Target scaling is fitted on training rows only and saved alongside every model.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from importlib.metadata import version
import json
from pathlib import Path
import random
import time

import numpy as np
from rdkit import DataStructs
from scipy.stats import spearmanr
from sklearn.ensemble import RandomForestRegressor
import torch
from chemprop import data, featurizers, models, nn

from .potency_data import PREPROCESSING, fingerprint
from .state import digest, file_hash, write_json

HEAD = {"hidden_dim": 256, "n_layers": 1, "dropout": 0.1}


def make_model(encoder_config):
    mp = nn.BondMessagePassing(**encoder_config)
    return models.MPNN(mp, nn.MeanAggregation(), nn.RegressionFFN(input_dim=mp.output_dim, **HEAD))


def dataset(smiles):
    return data.MoleculeDataset([data.MoleculeDatapoint.from_smi(s) for s in smiles],
                               featurizer=featurizers.SimpleMoleculeMolGraphFeaturizer())


def loader(ds, indices=None, shuffle=False, seed=17):
    subset = ds if indices is None else data.MoleculeDataset([ds.data[i] for i in indices], featurizer=ds.featurizer)
    return data.build_dataloader(subset, batch_size=32, shuffle=shuffle, seed=seed,
                                 num_workers=0, drop_last=False)


def infer(model, ds, indices=None, embeddings=False):
    model.eval()
    output = []
    with torch.inference_mode():
        for batch in loader(ds, indices):
            output.append((model.fingerprint(batch.bmg, batch.V_d, batch.X_d) if embeddings else
                           model(batch.bmg, batch.V_d, batch.X_d)).cpu())
    return torch.cat(output)


def regression_metrics(actual, predicted):
    actual, predicted = np.asarray(actual), np.asarray(predicted)
    correlation = float(spearmanr(actual, predicted).statistic) if len(set(predicted)) > 1 else None
    if correlation is not None and not np.isfinite(correlation):
        correlation = None
    return {"n": len(actual), "mae": float(np.mean(np.abs(actual - predicted))),
            "rmse": float(np.sqrt(np.mean((actual - predicted) ** 2))), "spearman": correlation}


def train_member(ds, y, split, foundation, output, *, frozen, seed, max_epochs, patience,
                 embeddings=None):
    random.seed(seed)
    np.random.seed(seed)
    torch.manual_seed(seed)
    model = make_model(foundation["hyper_parameters"])
    model.message_passing.load_state_dict(foundation["state_dict"])
    train, val = split["train"], split["validation"]
    mean, scale = float(y[train].mean()), float(y[train].std())
    if scale < 1e-8:
        raise ValueError("No training label variation")
    labels = torch.tensor((y - mean) / scale, dtype=torch.float32).reshape(-1, 1)
    if frozen:
        for p in model.message_passing.parameters():
            p.requires_grad_(False)
        if embeddings is None:
            embeddings = infer(model, ds, embeddings=True)
        optimizer = torch.optim.AdamW(model.predictor.parameters(), lr=1e-3, weight_decay=1e-4)
    else:
        optimizer = torch.optim.AdamW([
            {"params": model.message_passing.parameters(), "lr": 1e-5},
            {"params": model.predictor.parameters(), "lr": 1e-3}], weight_decay=1e-4)
    best_mae, best_state, stale, history = float("inf"), None, 0, []
    start = time.monotonic()
    # DataLoader preserves this order; randomization is explicit and matches labels.
    for epoch in range(max_epochs):
        model.train()
        order = np.random.permutation(train).tolist()
        losses = []
        if frozen:
            batches = [(embeddings[idx], labels[idx]) for idx in
                       [order[j:j + 32] for j in range(0, len(order), 32)]]
            for x, target in batches:
                optimizer.zero_grad(set_to_none=True)
                loss = torch.nn.functional.mse_loss(model.predictor(x), target)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
                optimizer.step()
                losses.append(float(loss.detach()))
        else:
            offset = 0
            for batch in loader(ds, order):
                optimizer.zero_grad(set_to_none=True)
                pred = model(batch.bmg, batch.V_d, batch.X_d)
                target = labels[order[offset:offset + len(pred)]]
                offset += len(pred)
                loss = torch.nn.functional.mse_loss(pred, target)
                loss.backward()
                torch.nn.utils.clip_grad_norm_(model.parameters(), 5.0)
                optimizer.step()
                losses.append(float(loss.detach()))
        model.eval()
        with torch.inference_mode():
            pred = (model.predictor(embeddings[val]) if frozen else infer(model, ds, val)).flatten().numpy()
        mae = regression_metrics(y[val], pred * scale + mean)["mae"]
        history.append({"epoch": epoch + 1, "train_mse_scaled": float(np.mean(losses)), "validation_mae": mae})
        print(json.dumps({"member": output.name, **history[-1]}), flush=True)
        if mae < best_mae - 1e-5:
            best_mae, best_state, stale = mae, deepcopy(model.state_dict()), 0
        else:
            stale += 1
        if stale >= patience:
            break
    if best_state is None:
        raise ValueError("Training failed to produce a finite validation score")
    model.load_state_dict(best_state)
    payload = {"state_dict": best_state, "encoder_config": foundation["hyper_parameters"],
               "head_config": HEAD, "target_mean": mean, "target_scale": scale,
               "seed": seed, "frozen_encoder": frozen}
    torch.save(payload, output)
    write_json(output.with_suffix(".history.json"), {"history": history, "elapsed_seconds": time.monotonic() - start})
    return {"file": output.name, "sha256": file_hash(output), "seed": seed, "frozen_encoder": frozen,
            "validation_mae": best_mae, "epochs": len(history)}, model, mean, scale


def baseline_predictions(rows, y, split):
    fps = [fingerprint(r["smiles"]) for r in rows]
    x = np.asarray(fps, dtype=np.float32)
    train = split["train"]
    rf = RandomForestRegressor(n_estimators=300, min_samples_leaf=2, max_features=0.5,
                               random_state=17, n_jobs=4).fit(x[train], y[train])
    predictions, similarities = {}, {}
    for label in ("validation", "test"):
        ids = split[label]
        sims = np.array([DataStructs.BulkTanimotoSimilarity(fps[i], [fps[j] for j in train]) for i in ids])
        predictions[label] = {"mean": np.repeat(y[train].mean(), len(ids)),
                              "nearest_neighbor": y[np.array(train)[sims.argmax(axis=1)]],
                              "random_forest": rf.predict(x[ids])}
        similarities[label] = sims.max(axis=1)
    return predictions, similarities


def predict_member(model, mean, scale, ds, indices):
    return infer(model, ds, indices).flatten().numpy() * scale + mean


def evaluate(dataset_dir, foundation_path, output, max_epochs=30, patience=6):
    dataset_dir, foundation_path, output = map(Path, (dataset_dir, foundation_path, output))
    if output.exists() and any(output.iterdir()):
        raise FileExistsError("Use a new experiment directory to preserve the locked evaluation")
    output.mkdir(parents=True, exist_ok=True)
    torch.set_num_threads(4)
    rows = json.loads((dataset_dir / "dataset.json").read_text())
    splits = json.loads((dataset_dir / "splits.json").read_text())
    curation = json.loads((dataset_dir / "curation_report.json").read_text())
    if curation["preprocessing"] != PREPROCESSING:
        raise ValueError("Dataset preprocessing differs from the inference implementation")
    if curation["dataset_sha256"] != file_hash(dataset_dir / "dataset.json") or \
            curation["splits_sha256"] != file_hash(dataset_dir / "splits.json"):
        raise ValueError("Dataset or split assignments changed after curation")
    protocol = {"max_epochs": max_epochs, "patience": patience, "seeds": [17, 29, 43],
                "selection": "lowest scaffold-validation MAE: frozen versus full fine-tuning, seed 17",
                "publication_protocol": "fixed frozen encoder, seed 17; publication validation selects epoch only",
                "acceptance": "ensemble test MAE below mean and nearest neighbor, <= 1.05 * random forest MAE; positive Spearman",
                "purpose": "research annotations only; never used for automatic docking selection",
                "dataset_sha256": curation["dataset_sha256"], "splits_sha256": curation["splits_sha256"],
                "foundation_sha256": file_hash(foundation_path)}
    write_json(output / "protocol.json", protocol)  # Written before any test evaluation.
    foundation = torch.load(foundation_path, weights_only=True, map_location="cpu")
    ds, y = dataset([r["smiles"] for r in rows]), np.array([r["pic50"] for r in rows])
    initial = make_model(foundation["hyper_parameters"])
    initial.message_passing.load_state_dict(foundation["state_dict"])
    embeddings = infer(initial, ds, embeddings=True)
    del initial
    split = splits["scaffold"]
    alternatives = []
    for frozen in (True, False):
        info, model, mean, scale = train_member(ds, y, split, foundation,
            output / ("frozen_17.pt" if frozen else "finetuned_17.pt"), frozen=frozen, seed=17,
            max_epochs=max_epochs, patience=patience, embeddings=embeddings)
        alternatives.append(info)
        del model
    selected = min(alternatives, key=lambda m: m["validation_mae"])
    write_json(output / "selection.json", {"alternatives": alternatives, "selected": selected})
    members = [selected]
    for seed in (29, 43):
        info, model, mean, scale = train_member(ds, y, split, foundation,
            output / f"ensemble_{seed}.pt", frozen=selected["frozen_encoder"], seed=seed,
            max_epochs=max_epochs, patience=patience, embeddings=embeddings)
        members.append(info)
        del model
    write_json(output / "ensemble_members.json", members)
    return finalize_evaluation(dataset_dir, foundation_path, output, selected, members, protocol)


def finalize_evaluation(dataset_dir, foundation_path, output, selected, members, protocol, *, publication_dir=None):
    """Evaluate completed members; also supports recovery without repeating training.

    A separately completed, fixed-publication run can supply its checkpoint. Its
    predictions/metrics are recomputed on the saved split, not trusted from a report.
    """
    dataset_dir, foundation_path, output = map(Path, (dataset_dir, foundation_path, output))
    rows = json.loads((dataset_dir / "dataset.json").read_text())
    splits = json.loads((dataset_dir / "splits.json").read_text())
    curation = json.loads((dataset_dir / "curation_report.json").read_text())
    for path, key in ((dataset_dir / "dataset.json", "dataset_sha256"),
                      (dataset_dir / "splits.json", "splits_sha256"), (foundation_path, "foundation_sha256")):
        if file_hash(path) != protocol[key]:
            raise ValueError("Evaluation inputs differ from the saved training protocol")
    if curation["preprocessing"] != PREPROCESSING:
        raise ValueError("Evaluation preprocessing differs from the curated dataset")
    ds, y = dataset([r["smiles"] for r in rows]), np.array([r["pic50"] for r in rows])
    split = splits["scaffold"]
    max_epochs, patience = protocol["max_epochs"], protocol["patience"]
    # Test labels are accessed for metrics only after model/configuration selection.
    baseline, similarities = baseline_predictions(rows, y, split)
    ensemble = {label: [] for label in ("validation", "test")}
    for info in members:
        if file_hash(output / info["file"]) != info["sha256"]:
            raise ValueError("Ensemble checkpoint changed before evaluation")
        payload = torch.load(output / info["file"], weights_only=True, map_location="cpu")
        model = make_model(payload["encoder_config"])
        model.load_state_dict(payload["state_dict"])
        for label in ensemble:
            ensemble[label].append(predict_member(model, payload["target_mean"], payload["target_scale"], ds, split[label]))
    metrics, test_predictions = {}, []
    for label in ensemble:
        mean_prediction = np.mean(ensemble[label], axis=0)
        metrics[label] = {k: regression_metrics(y[split[label]], v) for k, v in baseline[label].items()}
        metrics[label]["chemeleon_ensemble"] = regression_metrics(y[split[label]], mean_prediction)
        if label == "test":
            spread = np.std(ensemble[label], axis=0, ddof=1)
            test_predictions = [{"structure_id": rows[i]["structure_id"], "actual_pic50": float(y[i]),
                "predicted_pic50": float(mean_prediction[j]), "ensemble_sd": float(spread[j]),
                "nearest_training_similarity": float(similarities[label][j])} for j, i in enumerate(split[label])]
    score = metrics["test"]["chemeleon_ensemble"]
    passed = bool(score["mae"] < min(metrics["test"][n]["mae"] for n in ("mean", "nearest_neighbor"))
                  and score["mae"] <= metrics["test"]["random_forest"]["mae"] * 1.05
                  and (score["spearman"] or 0) > 0)
    # Keep this configuration fixed: using scaffold-validation labels to choose
    # its architecture could indirectly consult publication-test molecules.
    pub_split = splits["publication"]
    pub_baseline, _ = baseline_predictions(rows, y, pub_split)
    if publication_dir is None:
        foundation = torch.load(foundation_path, weights_only=True, map_location="cpu")
        info, model, mean, scale = train_member(ds, y, pub_split, foundation, output / "publication_17.pt",
            frozen=True, seed=17, max_epochs=max_epochs, patience=patience)
    else:
        import shutil
        source = Path(publication_dir) / "publication_17.pt"
        payload = torch.load(source, weights_only=True, map_location="cpu")
        if not payload["frozen_encoder"] or payload["seed"] != 17:
            raise ValueError("Publication check must use the fixed frozen configuration")
        mean, scale = payload["target_mean"], payload["target_scale"]
        if not np.allclose([mean, scale], [y[pub_split["train"]].mean(), y[pub_split["train"]].std()]):
            raise ValueError("Publication checkpoint scaling differs from the source split")
        model = make_model(payload["encoder_config"])
        model.load_state_dict(payload["state_dict"])
        shutil.copyfile(source, output / "publication_17.pt")
        shutil.copyfile(source.with_suffix(".history.json"), output / "publication_17.history.json")
    publication_metrics = {k: regression_metrics(y[pub_split["test"]], v) for k, v in pub_baseline["test"].items()}
    publication_metrics["chemeleon_frozen_single"] = regression_metrics(y[pub_split["test"]],
        predict_member(model, mean, scale, ds, pub_split["test"]))
    # Similarity strata describe observed test error; they are not confidence intervals.
    bins = []
    for lo, hi in ((0, 0.4), (0.4, 0.6), (0.6, 0.8), (0.8, 1.000001)):
        subset = [r for r in test_predictions if lo <= r["nearest_training_similarity"] < hi]
        bins.append({"lower": lo, "upper": hi, "n": len(subset), "mae":
                     float(np.mean([abs(r["actual_pic50"] - r["predicted_pic50"]) for r in subset])) if subset else None})
    report = {"scaffold": metrics, "publication_test": publication_metrics, "similarity_bins": bins,
              "benchmark_passed": passed, "deployment_status": "research_only",
              "interpretation": "Public biochemical IC50 predictions; mixed assay conditions. Ensemble SD is model disagreement, not calibrated uncertainty.",
              "protocol": protocol, "selected_frozen_encoder": selected["frozen_encoder"]}
    write_json(output / "evaluation.json", report)
    write_json(output / "test_predictions.json", test_predictions)
    reference = [{"structure_id": rows[i]["structure_id"], "smiles": rows[i]["smiles"]} for i in split["train"]]
    write_json(output / "training_reference.json", reference)
    manifest = {"schema_version": 1, "inference_contract_version": 1, "endpoint": "human_thrombin_pic50", "target": "CHEMBL204",
                "uniprot": "P00734", "units": "-log10(M)", "direction": "maximize",
                "preprocessing": PREPROCESSING, "head_config": HEAD, "members": members,
                "foundation_url": "https://zenodo.org/records/15460715/files/chemeleon_mp.pt",
                "foundation_sha256": protocol["foundation_sha256"], "dataset_sha256": protocol["dataset_sha256"],
                "splits_sha256": protocol["splits_sha256"], "training_code_sha256": file_hash(__file__),
                "preprocessing_code_sha256": file_hash(Path(__file__).with_name("potency_data.py")),
                "versions": {key: version(key) for key in ("chemprop", "torch", "rdkit", "numpy", "scikit-learn")},
                "files": {name: file_hash(output / name) for name in ("evaluation.json", "training_reference.json")},
                "deployment_status": "research_only", "benchmark_passed": passed}
    manifest["model_id"] = "f2_pic50_" + digest(manifest)[:20]
    write_json(output / "manifest.json", manifest)
    print(json.dumps({"model_id": manifest["model_id"], "evaluation": report}, indent=2), flush=True)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", required=True, type=Path)
    parser.add_argument("--foundation", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--max-epochs", type=int, default=30)
    parser.add_argument("--patience", type=int, default=6)
    args = parser.parse_args(argv)
    if args.max_epochs < 1 or args.patience < 1:
        parser.error("epochs and patience must be positive")
    evaluate(args.dataset, args.foundation, args.output, args.max_epochs, args.patience)


if __name__ == "__main__":
    main()
