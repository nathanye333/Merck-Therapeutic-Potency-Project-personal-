"""Public chemistry + surrogate scoring pipeline."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from chemistry_scoring.filters import (
    BasicFilterConfig,
    apply_basic_filters,
)
from chemistry_scoring.preprocessing import (
    preprocess_candidates,
)
from chemistry_scoring.scoring import (
    score_candidates_with_chemprop,
)


def run_chemistry_scoring_pipeline(
    candidates: list[dict[str, Any]],
    *,
    filter_config: BasicFilterConfig | None = None,
    model_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """
    Run the shared chemistry + F2 surrogate scoring pipeline.

    Flow:
        candidates
        -> RDKit preprocessing
        -> basic chemistry filtering
        -> ChemProp F2 scoring

    Input metadata is preserved.

    model_path: optional override. If omitted, uses
    CHEMPROP_MODEL_PATH from the environment/.env,
    else the built-in fallback checkpoint.
    """
    preprocessed = preprocess_candidates(
        candidates
    )

    filtered = apply_basic_filters(
        preprocessed,
        config=filter_config,
    )

    scored = score_candidates_with_chemprop(
        filtered,
        model_path=model_path,
    )

    return scored