"""Reference adapters for Parts 1–3, adapted from the existing Merck notebooks."""
from __future__ import annotations

import csv
from importlib.metadata import version
import json
from pathlib import Path

from .contracts import Measurement
from .state import digest, file_hash


def _morgan_generator(settings):
    from rdkit.Chem import rdFingerprintGenerator
    return rdFingerprintGenerator.GetMorganGenerator(
        radius=settings["radius"], fpSize=settings["bits"], includeChirality=settings["include_chirality"])


class FixedGenerator:
    """Supply fixture or teammate-provided proposals without an LLM request."""
    def __init__(self, proposals):
        self.proposals = proposals
        self.signature = {"backend": "fixed_proposals", "sha256": digest(proposals)}

    def generate(self, context, workdir):
        return {"proposals": self.proposals[:context["max_proposals"]],
                "usage": {"api_calls": 0, "source": "fixed_fixture"}}


class RDKitChemistry:
    """Standardize structures and report eligibility without discarding rejection reasons."""
    def __init__(self, limits=None, reference_csv=None, exclude_reference=True, fingerprint=None):
        self.limits = {"min_mw": 40, "max_mw": 500, "max_heavy_atoms": 36,
                       "max_rotatable_bonds": 8, **(limits or {})}
        expected = {"min_mw", "max_mw", "max_heavy_atoms", "max_rotatable_bonds"}
        if set(self.limits) != expected or any(type(v) not in {float, int} or v < 0 for v in self.limits.values()):
            raise ValueError("Unknown or invalid chemical limits")
        if self.limits["min_mw"] > self.limits["max_mw"]:
            raise ValueError("Reversed molecular-weight limits")
        self.settings = fingerprint or {"radius": 2, "bits": 2048, "include_chirality": True}
        self.fpgen = _morgan_generator(self.settings)
        self.reference = set()
        if reference_csv:
            with Path(reference_csv).open() as handle:
                # Only molecular identity is used, never the outcome columns.
                self.reference = {r["standard_smiles"] for r in csv.DictReader(handle)}
        self.exclude_reference = exclude_reference
        self.signature = {"backend": "rdkit_week1_preprocessing_v1", "rdkit": version("rdkit"),
                          "limits": self.limits, "fingerprint": self.settings,
                          "reference_sha256": digest(sorted(self.reference)),
                          "reference_size": len(self.reference), "exclude_reference": exclude_reference,
                          "novelty_scope": "exact standardized SMILES membership in supplied reference CSV only"}

    def screen(self, smiles):
        # Invalid input raises; a parseable molecule that fails filters returns eligible=False.
        from rdkit import Chem, rdBase
        from rdkit.Chem import Descriptors
        from rdkit.Chem.MolStandardize import rdMolStandardize
        if not isinstance(smiles, str) or not smiles.strip() or len(smiles) > 2000:
            raise ValueError("invalid_smiles_field")
        with rdBase.BlockLogs():
            mol = Chem.MolFromSmiles(smiles)
        if mol is None or not mol.GetNumHeavyAtoms():
            raise ValueError("unparseable_or_empty_smiles")
        if any(a.GetAtomicNum() not in {1, 6, 7, 8, 9, 15, 16, 17, 35, 53} for a in mol.GetAtoms()):
            raise ValueError("unsupported_atom")
        reasons = []
        if len(Chem.GetMolFrags(mol)) != 1:
            reasons.append("disconnected_input")
        if any(label == "?" for _, label in Chem.FindMolChiralCenters(mol, includeUnassigned=True)):
            reasons.append("unspecified_tetrahedral_stereochemistry")
        # Match the saved week-1 model: Cleanup -> FragmentParent -> Uncharger.
        mol = rdMolStandardize.Cleanup(mol)
        mol = rdMolStandardize.FragmentParent(mol)
        mol = rdMolStandardize.Uncharger().uncharge(mol)
        Chem.SanitizeMol(mol)
        if Descriptors.NumRadicalElectrons(mol):
            reasons.append("radical")
        canonical = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
        properties = {"MolWt": float(Descriptors.MolWt(mol)), "HeavyAtomCount": mol.GetNumHeavyAtoms(),
                      "RotatableBonds": int(Descriptors.NumRotatableBonds(mol)),
                      "MolLogP": float(Descriptors.MolLogP(mol)), "TPSA": float(Descriptors.TPSA(mol))}
        if not self.limits["min_mw"] <= properties["MolWt"] <= self.limits["max_mw"]:
            reasons.append("molecular_weight_outside_limits")
        if properties["HeavyAtomCount"] > self.limits["max_heavy_atoms"]:
            reasons.append("heavy_atom_limit")
        if properties["RotatableBonds"] > self.limits["max_rotatable_bonds"]:
            reasons.append("rotatable_bond_limit")
        in_reference = canonical in self.reference
        if in_reference and self.exclude_reference:
            reasons.append("present_in_reference_catalog")
        return {"canonical_smiles": canonical, "eligible": not reasons, "reasons": reasons,
                "properties": properties, "in_reference_catalog": in_reference,
                "reference_catalog_size": len(self.reference)}

    def fingerprint(self, smiles):
        from rdkit import Chem
        return self.fpgen.GetFingerprint(Chem.MolFromSmiles(smiles))


class Week1Predictor:
    """Estimate F2 docking scores with the saved week-1 Morgan/XGBoost model."""
    def __init__(self, model_dir, target="F2"):
        from xgboost import XGBRegressor
        directory = Path(model_dir)
        manifest = json.loads((directory / "run_manifest.json").read_text())
        if manifest["target"] != target or target != "F2":
            raise ValueError("This saved-model adapter requires the F2 week-1 model")
        if manifest["versions"]["rdkit"] != version("rdkit"):
            raise ValueError("RDKit version differs from the saved model's feature environment")
        # Inference must use the same feature definition as training; no retraining happens here.
        self.settings = manifest["fingerprint"]
        self.generator = _morgan_generator(self.settings)
        model_path = directory / "f2_morgan_xgboost.json"
        self.model = XGBRegressor(n_jobs=2)
        self.model.load_model(model_path)
        if self.model.n_features_in_ != self.settings["bits"]:
            raise ValueError("Saved model and fingerprint dimensions disagree")
        self.signature = {"backend": "week1_morgan_xgboost", "model_sha256": file_hash(model_path),
                          "manifest_sha256": file_hash(directory / "run_manifest.json"),
                          "fingerprint": self.settings, "rdkit": version("rdkit"),
                          "xgboost": version("xgboost"), "numpy": version("numpy"),
                          "endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize",
                          "is_synthetic": False}

    def predict(self, canonical_smiles):
        import numpy as np
        from rdkit import Chem
        mol = Chem.MolFromSmiles(canonical_smiles)
        features = self.generator.GetFingerprintAsNumPy(mol).astype(np.uint8).reshape(1, -1)
        return Measurement(float(self.model.predict(features)[0]), "F2_docking_score", "kcal/mol")


class DiverseSelector:
    """Walk candidates in score order and keep those that meet the diversity threshold."""
    def __init__(self, chemistry, max_similarity=0.85):
        if not 0 < max_similarity <= 1:
            raise ValueError("max_similarity must be in (0, 1]")
        self.chemistry, self.max_similarity = chemistry, max_similarity
        self.signature = {"backend": "greedy_score_then_diversity_v1", "max_similarity": max_similarity,
                          "fingerprint": chemistry.settings}

    def select(self, candidates, limit):
        from rdkit import DataStructs
        if not candidates or not limit:
            return []
        endpoints = {(r["prediction"]["endpoint"], r["prediction"]["units"], r["prediction"]["direction"])
                     for r in candidates}
        if len(endpoints) != 1:
            raise ValueError("Cannot rank different prediction endpoints")
        multiplier = 1 if candidates[0]["prediction"]["direction"] == "minimize" else -1
        ordered = sorted(candidates, key=lambda r: (multiplier * r["prediction"]["score"], r["candidate_id"]))
        selected, fps = [], []
        for row in ordered:
            fp = self.chemistry.fingerprint(row["canonical_smiles"])
            # Compare with every selected molecule, not just the previous one in the ranking.
            nearest = max(DataStructs.BulkTanimotoSimilarity(fp, fps)) if fps else 0
            if nearest > self.max_similarity:
                continue
            fps.append(fp)
            selected.append({"candidate_id": row["candidate_id"],
                             "reason": f"Prediction rank with pairwise Tanimoto <= {self.max_similarity}; nearest selected={nearest:.3f}"})
            if len(selected) == limit:
                break
        return selected
