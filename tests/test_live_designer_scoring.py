"""Opt-in live test: LLM Designer -> chemistry + ChemProp scoring.

Run explicitly (not part of default pytest):
  pytest -m live tests/test_live_designer_scoring.py

Requires:
  - NRP_LLM_API_KEY in the environment or .env
  - ChemProp model via CHEMPROP_MODEL_PATH, or the built-in fallback
"""

from __future__ import annotations

import os
from pathlib import Path
import sys

import pytest
from dotenv import load_dotenv

# Allow tests to import packages directly from src/
REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PATH = REPO_ROOT / "src"

if str(SRC_PATH) not in sys.path:
    sys.path.insert(0, str(SRC_PATH))

from chemistry_scoring import run_chemistry_scoring_pipeline  # noqa: E402
from chemistry_scoring.scoring import resolve_chemprop_model_path  # noqa: E402
from molecular_designer.designer import run_designer_for_seed  # noqa: E402
from molecular_designer.schemas import DesignerRequest  # noqa: E402

pytestmark = pytest.mark.live


def _require_api_key() -> None:
    load_dotenv(Path(".env"))
    key = (os.getenv("NRP_LLM_API_KEY") or "").strip().strip('"').strip("'")
    if not key:
        pytest.skip("NRP_LLM_API_KEY not set; skipping live Designer+scoring test")


def _require_chemprop_model() -> Path:
    model_path = resolve_chemprop_model_path()
    if not model_path.exists():
        pytest.skip(
            f"Local ChemProp model is not available: {model_path}"
        )
    return model_path


def test_live_designer_then_chemistry_scoring() -> None:
    _require_api_key()
    model_path = _require_chemprop_model()

    request = DesignerRequest.model_validate(
        {
            "round_id": "live-designer-scoring",
            "goal": {
                "target": "F2",
                "direction": "lower_dock",
                "soft_threshold": -9.4,
            },
            "global_constraints": {
                "mw": [250, 550],
                "avoid_smarts": [],
                "avoid_elements": [],
            },
            "seed": {
                "seed_id": "E1",
                "mode": "local",
                "smiles": "CC(C)NCC(O)COc1cccc2ccccc12",
                "instruction": (
                    "Small SAR edits around the ethanolamine linker; "
                    "keep the naphthalene."
                ),
                "keep_smarts": ["c1ccc2ccccc2c1", "[CX4][NX3]"],
                "avoid_smarts": ["[N+](=O)[O-]"],
                "sim_to_parent": [0.35, 0.85],
            },
            "n_for_this_seed": 2,
            "lineage": [],
            "retrieved_neighbors": [],
        }
    )

    designer_resp = run_designer_for_seed(request)

    assert len(designer_resp.candidates) == request.n_for_this_seed

    # Designer Candidate.model_dump() matches chemistry_scoring input shape.
    candidates = [c.model_dump() for c in designer_resp.candidates]
    for cand in candidates:
        assert "smiles" in cand
        assert cand["parent_seed_id"] == request.seed.seed_id
        assert cand["mode"] == request.seed.mode

    scored = run_chemistry_scoring_pipeline(
        candidates,
        model_path=model_path,
    )

    assert len(scored) == len(candidates)

    for original, result in zip(candidates, scored):
        # Original Designer metadata is preserved.
        assert result["smiles"] == original["smiles"]
        assert result["parent_seed_id"] == original["parent_seed_id"]
        assert result["mode"] == original["mode"]
        assert result["note"] == original["note"]

        # Chemistry scoring fields are present.
        assert "valid" in result
        assert "duplicate" in result
        assert "passes_basic_filter" in result
        assert "filter_reasons" in result
        assert "predicted_f2_docking_score" in result

        if (
            result["valid"]
            and not result["duplicate"]
            and result["passes_basic_filter"]
        ):
            score = result["predicted_f2_docking_score"]
            assert score is not None
            assert isinstance(score, float)
        else:
            assert result["predicted_f2_docking_score"] is None
