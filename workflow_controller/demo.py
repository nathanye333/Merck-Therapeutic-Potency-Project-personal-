"""Synthetic scoring and docking for the offline demonstration."""
import json

from .contracts import Measurement
from .state import write_json


class DemoPredictor:
    signature = {"backend": "synthetic_demo_v1", "endpoint": "toy_score", "is_synthetic": True}

    def predict(self, canonical_smiles):
        return Measurement(-float(len(canonical_smiles)) / 10, "toy_score", "arbitrary")


class DemoDocker:
    signature = {"backend": "synthetic_demo_v1", "endpoint": "toy_score", "is_synthetic": True}

    def dock(self, canonical_smiles, workdir):
        result = {"measurement": Measurement(-float(len(canonical_smiles)) / 9, "toy_score", "arbitrary").to_dict(),
                  "artifacts": {}, "is_synthetic": True}
        write_json(workdir / "result.json", result)
        return result

    def recover(self, canonical_smiles, workdir):
        path = workdir / "result.json"
        return json.loads(path.read_text()) if path.exists() else None
