"""Adapters for the team's shared chemistry and batch ChemProp inference."""
from dataclasses import asdict
from importlib.metadata import version
import json
import math
from pathlib import Path

import chemistry_scoring
from chemistry_scoring.descriptors import DEFAULT_DESCRIPTOR_NAMES, expected_descriptor_dim_from_checkpoint
from chemistry_scoring.filters import BasicFilterConfig, apply_basic_filters
from chemistry_scoring.preprocessing import preprocess_candidates
from chemistry_scoring.scoring import _find_chemprop_executable, score_candidates_with_chemprop

from .adapters import RDKitChemistry
from .contracts import Measurement
from .state import digest, file_hash


def _source_signature():
    return digest({p.name: file_hash(p) for p in Path(chemistry_scoring.__file__).parent.glob("*.py")})


class TeamChemistry(RDKitChemistry):
    """Use shared canonicalization and filters, with controller-owned run deduplication.

    The base class supplies validated limits and Morgan fingerprints only. Team
    structures are canonicalized as supplied, without neutralization or stripping
    fragments. No reference dataset is assumed for novelty claims.
    """
    def __init__(self, limits=None):
        super().__init__({"min_mw": 200, "max_mw": 500, **(limits or {})})
        if not all(math.isfinite(v) for v in self.limits.values()):
            raise ValueError("Chemical limits must be finite")
        self.filter_config = BasicFilterConfig(
            mw_range=(self.limits["min_mw"], self.limits["max_mw"]),
            heavy_atom_range=(1, self.limits["max_heavy_atoms"]),
            max_rotatable_bonds=self.limits["max_rotatable_bonds"],
            exclude_radicals=True, require_assigned_stereochemistry=True,
        )
        filters = {k: sorted(v) if isinstance(v, frozenset) else v
                   for k, v in asdict(self.filter_config).items()}
        self.signature = {
            "backend": "team_chemistry_scoring_v1", "rdkit": version("rdkit"),
            "filters": filters, "fingerprint": self.settings,
            "source_sha256": _source_signature(), "adapter_sha256": file_hash(Path(__file__)),
            "novelty_scope": "deduplication within this run only; no external reference catalog",
        }

    def screen(self, smiles):
        if not isinstance(smiles, str) or not smiles.strip() or len(smiles) > 2000:
            raise ValueError("invalid_smiles_field")
        record = apply_basic_filters(preprocess_candidates([{"smiles": smiles}]), self.filter_config)[0]
        if not record["valid"] or not record.get("heavy_atom_count"):
            raise ValueError("unparseable_or_empty_smiles")
        fields = ("molecular_weight", "heavy_atom_count", "hbd", "hba", "rotatable_bonds",
                  "formal_charge", "fragment_count", "elements", "radical_electrons", "unassigned_stereocenters")
        return {"canonical_smiles": record["canonical_smiles"],
                "eligible": record["passes_basic_filter"], "reasons": record["filter_reasons"],
                "properties": {k: record[k] for k in fields}}


class ChempropPredictor:
    """Run the teammate's scorer once per batch using a verified model feature contract.

    The imported descriptor order was inferred upstream. Require training metadata
    tied to the exact checkpoint before using those descriptors for real scores.
    Version fields identify the validated inference environment; when original
    versions are unknown, document reference-prediction reproduction in metadata.
    """
    def __init__(self, model_path, metadata_path, prediction_column="F2", timeout_seconds=300):
        self.model_path = Path(model_path).resolve()
        if not self.model_path.is_file():
            raise FileNotFoundError(f"ChemProp checkpoint not found: {self.model_path}")
        metadata_path = Path(metadata_path).resolve()
        metadata = json.loads(metadata_path.read_text())
        if metadata.get("model_sha256") != file_hash(self.model_path):
            raise ValueError("Training metadata does not match the ChemProp checkpoint hash")
        if not isinstance(metadata.get("training_reference"), str) or not metadata["training_reference"].strip():
            raise ValueError("Provide the training code/data reference that confirms the feature order")
        if metadata.get("rdkit_version") != version("rdkit"):
            raise ValueError("RDKit differs from the validated model metadata")
        if (metadata.get("endpoint"), metadata.get("units"), metadata.get("direction")) != (
                "F2_docking_score", "kcal/mol", "minimize"):
            raise ValueError("ChemProp metadata must declare F2 docking scores in kcal/mol, minimize")
        names = metadata.get("descriptor_names")
        if names not in ([], list(DEFAULT_DESCRIPTOR_NAMES)):
            raise ValueError("Training descriptor order differs from chemistry_scoring.descriptors")
        self.chemprop_version = version("chemprop")
        if metadata.get("chemprop_version") != self.chemprop_version:
            raise ValueError("ChemProp version differs from the validated model metadata")
        dimension = expected_descriptor_dim_from_checkpoint(self.model_path)
        if dimension is None or dimension != len(names):
            raise ValueError("Cannot confirm checkpoint descriptor dimensions against training metadata")
        _find_chemprop_executable()  # Fail before an NRP request if scoring cannot launch.
        if not isinstance(prediction_column, str) or not prediction_column.strip():
            raise ValueError("prediction_column must be explicit")
        if isinstance(timeout_seconds, bool) or not math.isfinite(timeout_seconds) or timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive and finite")
        self.prediction_column, self.timeout_seconds = prediction_column, timeout_seconds
        self.signature = {
            "backend": "team_chemprop_batch_v1", "is_synthetic": False,
            "model_sha256": metadata["model_sha256"], "training_metadata": metadata,
            "chemprop": self.chemprop_version, "rdkit": version("rdkit"),
            "numpy": version("numpy"), "pandas": version("pandas"), "torch": version("torch"),
            "prediction_column": prediction_column, "timeout_seconds": timeout_seconds,
            "endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize",
            "source_sha256": _source_signature(), "adapter_sha256": file_hash(Path(__file__)),
        }

    def predict_many(self, canonical_smiles):
        # The controller has already screened and deduplicated these molecules.
        rows = [{"canonical_smiles": s, "valid": True, "duplicate": False,
                 "passes_basic_filter": True} for s in canonical_smiles]
        scored = score_candidates_with_chemprop(
            rows, model_path=self.model_path, prediction_column=self.prediction_column,
            timeout_seconds=self.timeout_seconds,
        )
        return [Measurement(row["predicted_f2_docking_score"], "F2_docking_score", "kcal/mol")
                for row in scored]
