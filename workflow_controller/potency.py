"""Versioned, supplementary human thrombin pIC50 predictions for local run databases."""
from __future__ import annotations

import argparse
from contextlib import closing
import csv
from importlib.metadata import version
import io
import json
import math
from pathlib import Path
import sqlite3

from .potency_data import PREPROCESSING, fingerprint, standardize
from .state import digest, encode, file_hash, now, run_lock, write_json, write_text

INFERENCE_CONTRACT_VERSION = 1


def ensure_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS potency_models (
            model_id TEXT PRIMARY KEY, manifest TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS potency_active_model (
            id INTEGER PRIMARY KEY CHECK(id=1), model_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS molecule_potency_predictions (
            molecule_id TEXT NOT NULL, model_id TEXT NOT NULL, input_sha256 TEXT NOT NULL,
            canonical_smiles TEXT NOT NULL, standardized_smiles TEXT,
            predicted_pic50 REAL, ensemble_sd REAL, nearest_training_similarity REAL,
            applicability_status TEXT NOT NULL, prediction_status TEXT NOT NULL,
            error_type TEXT, created_at TEXT NOT NULL,
            PRIMARY KEY(molecule_id, model_id, input_sha256),
            CHECK(prediction_status IN ('completed','failed','excluded')),
            CHECK(ensemble_sd IS NULL OR ensemble_sd >= 0),
            CHECK(nearest_training_similarity IS NULL OR nearest_training_similarity BETWEEN 0 AND 1)
        );
    """)


def applicability(similarity, report):
    if similarity < 0.4:
        return "low_similarity"
    if not report["benchmark_passed"]:
        return "benchmark_not_passed"
    source = report.get("publication_test", {})
    source_model = source.get("chemeleon_frozen_single")
    if source_model and ((source_model.get("spearman") or 0) <= 0 or source_model["mae"] >= source["mean"]["mae"]):
        return "source_generalization_unproven"
    cell = next((b for b in report["similarity_bins"] if b["lower"] <= similarity < b["upper"]), None)
    if not cell or cell["n"] < 15 or cell["mae"] is None or cell["mae"] > 1.0:
        return "insufficient_validation"
    return "within_evaluated_similarity_range"


class PotencyPredictor:
    """Validate an immutable local bundle; load weights lazily only for new predictions."""
    def __init__(self, model_dir):
        self.directory = Path(model_dir).resolve()
        self.manifest = json.loads((self.directory / "manifest.json").read_text())
        meta = self.manifest
        if meta.get("schema_version") != 1 or meta.get("inference_contract_version") != INFERENCE_CONTRACT_VERSION or (meta.get("endpoint"), meta.get("target"),
                meta.get("units"), meta.get("direction")) != (
                    "human_thrombin_pic50", "CHEMBL204", "-log10(M)", "maximize"):
            raise ValueError("Expected a human thrombin pIC50 bundle")
        expected = "f2_pic50_" + digest({k: v for k, v in meta.items() if k != "model_id"})[:20]
        if meta.get("model_id") != expected:
            raise ValueError("Model manifest identity mismatch")
        if meta.get("preprocessing") != PREPROCESSING or meta.get("preprocessing_code_sha256") != file_hash(
                Path(__file__).with_name("potency_data.py")):
            raise ValueError("Model preprocessing differs from this runtime")
        for name in ("chemprop", "torch", "rdkit"):
            if meta["versions"][name] != version(name):
                raise ValueError(f"Potency runtime version mismatch: {name}")
        if len(meta.get("members", [])) < 2:
            raise ValueError("Potency uncertainty requires at least two ensemble members")
        for entry in meta["members"]:
            self._verify(entry["file"], entry["sha256"])
        if set(meta.get("files", {})) != {"evaluation.json", "training_reference.json"}:
            raise ValueError("Missing potency evaluation/reference artifact contracts")
        for name, signature in meta["files"].items():
            self._verify(name, signature)
        self.report = json.loads((self.directory / "evaluation.json").read_text())
        self.references = json.loads((self.directory / "training_reference.json").read_text())
        if not self.references:
            raise ValueError("Missing training reference for applicability evaluation")
        self.models = None

    def _verify(self, name, signature):
        path = (self.directory / name).resolve()
        if not path.is_relative_to(self.directory) or file_hash(path) != signature:
            raise ValueError(f"Potency artifact identity mismatch: {name}")

    def predict_many(self, smiles):
        import numpy as np
        import torch
        from rdkit import DataStructs
        from .potency_training import HEAD, dataset, infer, make_model
        if self.manifest["head_config"] != HEAD:
            raise ValueError("Incompatible potency head architecture")
        torch.set_num_threads(4)
        if self.models is None:
            self.models = []
            for member in self.manifest["members"]:
                self._verify(member["file"], member["sha256"])
                payload = torch.load(self.directory / member["file"], weights_only=True, map_location="cpu")
                model = make_model(payload["encoder_config"])
                model.load_state_dict(payload["state_dict"])
                if payload["target_scale"] <= 0 or not all(math.isfinite(payload[k]) for k in ("target_scale", "target_mean")):
                    raise ValueError("Invalid potency target scaling")
                self.models.append((model, payload["target_mean"], payload["target_scale"]))
        ds = dataset(smiles)
        values = np.array([infer(model, ds).flatten().numpy() * scale + mean
                           for model, mean, scale in self.models])
        if values.shape != (len(self.models), len(smiles)) or not np.isfinite(values).all():
            raise ValueError("Invalid potency prediction shape or values")
        refs = [fingerprint(r["smiles"]) for r in self.references]
        results = []
        for i, smi in enumerate(smiles):
            similarity = max(DataStructs.BulkTanimotoSimilarity(fingerprint(smi), refs))
            results.append({"standardized_smiles": smi, "predicted_pic50": float(values[:, i].mean()),
                            "ensemble_sd": float(values[:, i].std(ddof=1)),
                            "nearest_training_similarity": similarity,
                            "applicability_status": applicability(similarity, self.report)})
        return results


def update_predictions(db, predictor, round_id=None):
    ensure_schema(db)
    model_id, manifest = predictor.manifest["model_id"], encode(predictor.manifest)
    old = db.execute("SELECT manifest FROM potency_models WHERE model_id=?", (model_id,)).fetchone()
    if old and old[0] != manifest:
        raise ValueError("Model identity collision")
    with db:
        db.execute("INSERT OR IGNORE INTO potency_models VALUES (?,?)", (model_id, manifest))
        db.execute("INSERT OR REPLACE INTO potency_active_model VALUES (1,?)", (model_id,))
    pending, results = [], []
    for cid, first_round, payload in db.execute("SELECT id,first_round,payload FROM molecules ORDER BY id").fetchall():
        if round_id is not None and first_round > round_id:
            continue
        record = json.loads(payload)
        original = record.get("canonical_smiles")
        key = digest(original)
        if db.execute("SELECT 1 FROM molecule_potency_predictions WHERE molecule_id=? AND model_id=? AND input_sha256=?",
                      (cid, model_id, key)).fetchone():
            continue
        base = {"molecule_id": cid, "model_id": model_id, "input_sha256": key,
                "canonical_smiles": original if isinstance(original, str) else "",
                "standardized_smiles": None, "predicted_pic50": None, "ensemble_sd": None,
                "nearest_training_similarity": None, "applicability_status": "unavailable",
                "prediction_status": "failed", "error_type": None, "created_at": now()}
        if record.get("eligible") is False and record.get("role") != "seed":
            results.append(base | {"prediction_status": "excluded", "error_type": "ineligible_molecule"})
            continue
        try:
            smi = standardize(original)
        except Exception as exc:
            results.append(base | {"error_type": type(exc).__name__})
            continue
        pending.append(base | {"standardized_smiles": smi})
    if pending:
        try:
            # Deduplicate standardized parents without changing controller molecule IDs.
            unique = list(dict.fromkeys(r["standardized_smiles"] for r in pending))
            predictions = predictor.predict_many(unique)
            if len(predictions) != len(unique) or any(p["standardized_smiles"] != s for p, s in zip(predictions, unique)):
                raise ValueError("Potency batch molecule mapping mismatch")
            for p in predictions:
                if not all(math.isfinite(p[k]) for k in ("predicted_pic50", "ensemble_sd", "nearest_training_similarity")):
                    raise ValueError("Nonfinite potency output")
                if p["ensemble_sd"] < 0 or not 0 <= p["nearest_training_similarity"] <= 1:
                    raise ValueError("Invalid potency uncertainty or similarity")
            by_smiles = dict(zip(unique, predictions))
            results.extend(row | by_smiles[row["standardized_smiles"]] | {"prediction_status": "completed"}
                           for row in pending)
        except Exception as exc:
            results.extend(row | {"error_type": type(exc).__name__} for row in pending)
    with db:
        db.executemany("""INSERT INTO molecule_potency_predictions VALUES
            (:molecule_id,:model_id,:input_sha256,:canonical_smiles,:standardized_smiles,:predicted_pic50,
             :ensemble_sd,:nearest_training_similarity,:applicability_status,:prediction_status,:error_type,:created_at)
            """, results)
    return len(results)


def export_predictions(db, directory, round_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='potency_active_model'").fetchone():
        return
    active = db.execute("SELECT model_id FROM potency_active_model WHERE id=1").fetchone()
    if not active:
        return
    model_id = active[0]
    cursor = db.execute("""SELECT p.*,m.first_round,m.payload FROM molecule_potency_predictions p
        JOIN molecules m ON m.id=p.molecule_id
        WHERE p.model_id=? AND m.first_round<=? AND p.canonical_smiles=json_extract(m.payload,'$.canonical_smiles')
        ORDER BY m.first_round,m.id""", (model_id, round_id))
    rows = [dict(zip([d[0] for d in cursor.description], row)) for row in cursor.fetchall()]
    for row in rows:
        molecule = json.loads(row.pop("payload"))
        row["role"] = molecule.get("role", "candidate")
    # A reference belongs to this round; never pick an arbitrary seed in a multi-seed run.
    ref = db.execute("SELECT payload FROM stages WHERE round_id=? AND name='seed_baseline' AND status='completed'",
                     (round_id,)).fetchone()
    seed_id = json.loads(ref[0]).get("candidate_id") if ref else None
    seed = next((r for r in rows if r["molecule_id"] == seed_id and r["prediction_status"] == "completed"), None)
    for row in rows:
        row["pic50_vs_seed"] = (row["predicted_pic50"] - seed["predicted_pic50"]
            if seed and row["molecule_id"] != seed_id and row["prediction_status"] == "completed" else None)
    write_json(directory / "potency_predictions.json", rows)
    metadata = json.loads(db.execute("SELECT manifest FROM potency_models WHERE model_id=?", (model_id,)).fetchone()[0])
    write_json(directory / "potency_model.json", metadata)
    if rows:
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
        write_text(directory / "potency_predictions.csv", buffer.getvalue())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--model-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    path = args.database.resolve()
    if not path.is_file():
        parser.error("Database must already exist")
    predictor = PotencyPredictor(args.model_dir)
    with run_lock(path.parent), closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=30)) as db:
        if not all(db.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (name,)).fetchone()
                   for name in ("molecules", "rounds", "stages")):
            parser.error("Expected a controller database")
        count = update_predictions(db, predictor)
        for (rid,) in db.execute("SELECT id FROM rounds ORDER BY id").fetchall():
            export_predictions(db, path.parent / f"round_{rid:03d}", rid)
        statuses = dict(db.execute("SELECT prediction_status,COUNT(*) FROM molecule_potency_predictions WHERE model_id=? GROUP BY prediction_status",
                                   (predictor.manifest["model_id"],)).fetchall())
    print(json.dumps({"computed": count, "model_id": predictor.manifest["model_id"], "statuses": statuses}))
    return 1 if statuses.get("failed") else 0


if __name__ == "__main__":
    raise SystemExit(main())
