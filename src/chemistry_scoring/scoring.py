"""ChemProp F2 surrogate scoring."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any

from dotenv import dotenv_values
import numpy as np
import pandas as pd

from chemistry_scoring.descriptors import (
    compute_chemprop_descriptor_matrix,
    expected_descriptor_dim_from_checkpoint,
)


REPO_ROOT = Path(__file__).resolve().parents[2]

# Used when neither model_path nor CHEMPROP_MODEL_PATH is set.
FALLBACK_MODEL_PATH = (
    REPO_ROOT / "models" / "chemprop_f2_full_cluster.ckpt"
)

# Backward-compatible alias for the built-in fallback path.
DEFAULT_MODEL_PATH = FALLBACK_MODEL_PATH

CHEMPROP_MODEL_PATH_ENV = "CHEMPROP_MODEL_PATH"
CHEMPROP_PREDICTION_COLUMN_ENV = "CHEMPROP_PREDICTION_COLUMN"


def _config_value(name: str) -> str | None:
    """Read the requested setting without exporting unrelated dotenv values."""
    value = os.environ.get(name)
    if value is None:
        value = dotenv_values(REPO_ROOT / ".env", interpolate=False).get(name)
    return value.strip() if value else None


def resolve_chemprop_model_path(
    model_path: str | Path | None = None,
) -> Path:
    """
    Resolve the ChemProp model path.

    Precedence:
      1. explicit model_path argument
      2. CHEMPROP_MODEL_PATH env var (from environment or .env)
      3. FALLBACK_MODEL_PATH
    """
    if model_path is not None:
        path = Path(model_path)
    else:
        env_value = _config_value(CHEMPROP_MODEL_PATH_ENV)
        path = (
            Path(env_value)
            if env_value
            else FALLBACK_MODEL_PATH
        )

    if not path.is_absolute():
        path = (REPO_ROOT / path).resolve()

    return path


def _resolve_prediction_column(
    predictions: pd.DataFrame,
    prediction_column: str | None,
) -> str:
    if prediction_column is None:
        prediction_column = _config_value(CHEMPROP_PREDICTION_COLUMN_ENV)

    if prediction_column:
        if prediction_column not in predictions.columns:
            # ChemProp 2.x single-target checkpoints emit pred_0; F2 is our endpoint alias.
            if prediction_column == "F2" and "pred_0" in predictions.columns:
                return "pred_0"
            raise ValueError(f"Configured prediction column is missing: {prediction_column}")
        return prediction_column

    for candidate in ("F2", "pred_0"):
        if candidate in predictions.columns:
            return candidate

    non_smiles = [
        col
        for col in predictions.columns
        if col.lower() != "smiles"
    ]
    if len(non_smiles) == 1:
        return non_smiles[0]

    raise ValueError(
        "ChemProp output does not contain a recognizable "
        f"prediction column. Found: {list(predictions.columns)}. "
        "Set prediction_column= or CHEMPROP_PREDICTION_COLUMN."
    )


def _find_chemprop_executable() -> str:
    """
    Find the ChemProp CLI associated with the active environment.
    """
    venv_candidate = (
        Path(sys.executable).parent / "chemprop"
    )

    if venv_candidate.exists():
        return str(venv_candidate)

    system_candidate = shutil.which("chemprop")

    if system_candidate is not None:
        return system_candidate

    raise FileNotFoundError(
        "ChemProp executable not found. "
        "Activate the project virtual environment "
        "and install chemprop."
    )


def score_candidates_with_chemprop(
    candidates: list[dict[str, Any]],
    model_path: str | Path | None = None,
    prediction_column: str | None = None,
    *,
    timeout_seconds: float = 300,
) -> list[dict[str, Any]]:
    """
    Predict F2 docking scores for candidates that are:

    - RDKit valid
    - unique within the batch
    - passing the basic chemistry filter

    All records are preserved.

    model_path defaults via resolve_chemprop_model_path().

    If the checkpoint expects extra molecule descriptors (X_d), they are
    computed automatically and passed via --descriptors-path.
    """
    results = [
        candidate.copy()
        for candidate in candidates
    ]

    for record in results:
        record["predicted_f2_docking_score"] = None

    score_indices = [
        index
        for index, record in enumerate(results)
        if record.get("valid", False)
        and not record.get("duplicate", False)
        and record.get("passes_basic_filter", False)
    ]

    if not score_indices:
        return results

    model_path = resolve_chemprop_model_path(model_path)

    if not model_path.exists():
        raise FileNotFoundError(
            f"ChemProp model not found: {model_path}"
        )

    smiles_to_score = [
        results[index]["canonical_smiles"]
        for index in score_indices
    ]

    descriptor_dim = expected_descriptor_dim_from_checkpoint(
        model_path
    )

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_dir = Path(temp_dir)

        input_path = temp_dir / "chemprop_input.csv"
        output_path = temp_dir / "chemprop_predictions.csv"

        pd.DataFrame({"smiles": smiles_to_score}).to_csv(
            input_path,
            index=False,
        )

        command = [
            _find_chemprop_executable(),
            "predict",
            "--test-path",
            str(input_path),
            "--model-path",
            str(model_path),
            "--preds-path",
            str(output_path),
            "--num-workers",
            "0",  # Avoid nested multiprocessing in a short controller batch.
            "--accelerator",
            "cpu",
        ]

        if descriptor_dim and descriptor_dim > 0:
            descriptors = compute_chemprop_descriptor_matrix(
                smiles_to_score
            )
            if descriptors.shape[1] != descriptor_dim:
                raise ValueError(
                    f"Checkpoint expects {descriptor_dim} "
                    f"descriptors, but compute_chemprop_descriptors "
                    f"returned {descriptors.shape[1]}. Update "
                    f"chemistry_scoring.descriptors."
                )
            descriptors_path = temp_dir / "chemprop_descriptors.npz"
            # ChemProp CLI loads the first array as key "arr_0".
            np.savez(descriptors_path, descriptors)
            command.extend(
                [
                    "--descriptors-path",
                    str(descriptors_path),
                ]
            )

        subprocess.run(
            command,
            check=True,
            timeout=timeout_seconds,
        )

        predictions = pd.read_csv(output_path)
        column = _resolve_prediction_column(
            predictions,
            prediction_column,
        )
        # #region agent log
        try:
            import json as _json
            import time as _time

            _log_path = REPO_ROOT / ".cursor" / "debug-742550.log"
            _log_path.parent.mkdir(parents=True, exist_ok=True)
            with _log_path.open("a", encoding="utf-8") as _f:
                _f.write(
                    _json.dumps(
                        {
                            "sessionId": "742550",
                            "timestamp": int(_time.time() * 1000),
                            "location": "scoring.py:score_candidates_with_chemprop",
                            "message": "chemprop_prediction_column_resolved",
                            "data": {
                                "requested_column": prediction_column,
                                "resolved_column": column,
                                "output_columns": list(predictions.columns),
                                "row_count": len(predictions),
                            },
                            "hypothesisId": "H1-column-mismatch",
                            "runId": "post-fix",
                        }
                    )
                    + "\n"
                )
        except OSError:
            pass
        # #endregion

        if len(predictions) != len(score_indices):
            raise RuntimeError(
                "ChemProp returned a different number "
                "of predictions than expected."
            )

        # Never attach a score to the wrong molecule if the CLI reorders rows.
        if "smiles" not in predictions or predictions["smiles"].tolist() != smiles_to_score:
            raise ValueError("ChemProp output SMILES/order differs from its input")

        for index, prediction in zip(
            score_indices,
            predictions[column],
        ):
            results[index][
                "predicted_f2_docking_score"
            ] = float(prediction)

    return results
