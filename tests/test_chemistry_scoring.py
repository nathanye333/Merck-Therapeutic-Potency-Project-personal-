"""Tests for the shared chemistry scoring pipeline."""

from pathlib import Path
import sys

import pytest


# Allow tests to import packages directly from src/
REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_PATH = REPO_ROOT / "src"

if str(SRC_PATH) not in sys.path:
    sys.path.insert(0, str(SRC_PATH))


from chemistry_scoring import (  # noqa: E402
    BasicFilterConfig,
    run_chemistry_scoring_pipeline,
)
from chemistry_scoring.filters import (  # noqa: E402
    apply_basic_filters,
)
from chemistry_scoring.preprocessing import (  # noqa: E402
    preprocess_candidates,
)
import pandas as pd

from chemistry_scoring.scoring import (  # noqa: E402
    _resolve_prediction_column,
    resolve_chemprop_model_path,
)


def test_f2_prediction_column_aliases_pred_0():
    frame = pd.DataFrame({"smiles": ["CCO"], "pred_0": [-1.0]})
    assert _resolve_prediction_column(frame, "F2") == "pred_0"


def test_metadata_is_preserved():
    candidates = [
        {
            "smiles": "CCO",
            "parent_seed_id": "seed_01",
            "mode": "local",
            "note": "test metadata",
        }
    ]

    result = preprocess_candidates(candidates)[0]

    assert result["parent_seed_id"] == "seed_01"
    assert result["mode"] == "local"
    assert result["note"] == "test metadata"


def test_canonical_duplicate_detection():
    candidates = [
        {"smiles": "CCO"},
        {"smiles": "OCC"},
    ]

    results = preprocess_candidates(candidates)

    assert results[0]["canonical_smiles"] == "CCO"
    assert results[1]["canonical_smiles"] == "CCO"

    assert results[0]["duplicate"] is False
    assert results[1]["duplicate"] is True


def test_invalid_smiles_does_not_crash():
    candidates = [
        {"smiles": "not_a_smiles"},
    ]

    result = preprocess_candidates(candidates)[0]

    assert result["valid"] is False
    assert result["canonical_smiles"] is None
    assert result["duplicate"] is False


def test_basic_filter_records_reason():
    candidates = [
        {"smiles": "CCO"},
    ]

    processed = preprocess_candidates(candidates)

    filtered = apply_basic_filters(
        processed,
        BasicFilterConfig(),
    )

    result = filtered[0]

    # Ethanol is valid chemistry, but below the
    # current prototype MW range of 250-550 Da.
    assert result["valid"] is True
    assert result["passes_basic_filter"] is False

    assert any(
        "molecular_weight_out_of_range" in reason
        for reason in result["filter_reasons"]
    )


def test_multiple_fragments_are_filtered():
    candidates = [
        {"smiles": "CCO.[Na+]"},
    ]

    processed = preprocess_candidates(candidates)

    config = BasicFilterConfig(
        mw_range=None,
    )

    result = apply_basic_filters(
        processed,
        config,
    )[0]

    assert result["valid"] is True
    assert result["passes_basic_filter"] is False
    assert "multiple_fragments" in result["filter_reasons"]


def test_filter_can_be_configured():
    candidates = [
        {"smiles": "CCO"},
    ]

    processed = preprocess_candidates(candidates)

    config = BasicFilterConfig(
        mw_range=None,
        require_single_component=True,
    )

    result = apply_basic_filters(
        processed,
        config,
    )[0]

    assert result["passes_basic_filter"] is True


def test_end_to_end_chemprop_if_model_available():
    model_path = resolve_chemprop_model_path()
    if not model_path.exists():
        pytest.skip(
            f"Local ChemProp model is not available: {model_path}"
        )

    candidates = [
        {
            "smiles": "CCOc1ccc(cc1)C(=O)NCCc2ccccc2",
            "parent_seed_id": "seed_01",
            "mode": "local",
            "note": "integration test",
        }
    ]

    results = run_chemistry_scoring_pipeline(
        candidates,
        model_path=model_path,
    )

    result = results[0]

    assert result["valid"] is True
    assert result["duplicate"] is False
    assert result["passes_basic_filter"] is True

    score = result["predicted_f2_docking_score"]

    assert score is not None
    assert isinstance(score, float)
