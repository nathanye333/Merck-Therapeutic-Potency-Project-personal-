"""Display Designer request + response JSON in the terminal, then score.

Run with stdout enabled (required to see the printouts):

  pytest -s -m live tests/test_display_designer_io.py

Requires NRP_LLM_API_KEY in .env or the environment.
ChemProp model via CHEMPROP_MODEL_PATH (or built-in fallback).
Also writes candidates.json at the repo root for inspection.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import warnings

import pytest
from dotenv import load_dotenv

from chemistry_scoring import run_chemistry_scoring_pipeline
from chemistry_scoring.scoring import resolve_chemprop_model_path
from molecular_designer.designer import (
    DesignerGenerationError,
    parse_designer_response,
    run_designer_for_seed,
)
from molecular_designer.schemas import DesignerRequest

pytestmark = pytest.mark.live

ROOT = Path(__file__).resolve().parents[1]
REQUEST_PATH = ROOT / "examples" / "designer_request.json"
OUT_PATH = ROOT / "candidates.json"


def _require_api_key() -> None:
    load_dotenv(ROOT / ".env")
    key = (os.getenv("NRP_LLM_API_KEY") or "").strip().strip('"').strip("'")
    if not key:
        pytest.skip("NRP_LLM_API_KEY not set; skipping display Designer I/O test")


def _warn(msg: str) -> None:
    warnings.warn(msg, UserWarning, stacklevel=2)
    print(f"\nWARNING: {msg}")


def test_display_designer_request_and_response(capsys: pytest.CaptureFixture[str]) -> None:
    _require_api_key()

    request_payload = json.loads(REQUEST_PATH.read_text(encoding="utf-8"))
    request = DesignerRequest.model_validate(request_payload)

    # Disable capture for this test so JSON always shows even without -s.
    with capsys.disabled():
        print("\n" + "=" * 72)
        print("DESIGNER REQUEST  (examples/designer_request.json)")
        print("=" * 72)
        print(json.dumps(request.model_dump(), indent=2))
        print("=" * 72)
        print("Calling NRP Designer...")
        print("=" * 72)

    designer_payload: dict
    candidates: list[dict]

    try:
        response = run_designer_for_seed(request)
        designer_payload = response.model_dump()
        candidates = [c.model_dump() for c in response.candidates]
    except DesignerGenerationError as exc:
        with capsys.disabled():
            _warn(
                f"Designer did not return a full valid batch after 2 attempts "
                f"for seed {request.seed.seed_id!r}; continuing with any "
                f"accepted candidates.\n  reasons: {exc.reasons}"
            )
            if exc.raw_text:
                print("\n" + "-" * 72)
                print("RAW LLM TEXT (last attempt)")
                print("-" * 72)
                print(exc.raw_text)
                print("-" * 72)

        parsed = parse_designer_response(exc.raw_text, request)
        candidates = [c.model_dump() for c in parsed.validation.accepted]
        designer_payload = {
            "round_id": request.round_id,
            "seed_id": request.seed.seed_id,
            "mode": request.seed.mode,
            "candidates": candidates,
            "meta": {
                "attempts": 2,
                "requested": request.n_for_this_seed,
                "accepted": len(candidates),
                "soft_failure": True,
                "reasons": exc.reasons,
            },
        }

    if len(candidates) != request.n_for_this_seed:
        with capsys.disabled():
            _warn(
                f"accepted {len(candidates)}/{request.n_for_this_seed} "
                f"candidates (soft warning; not failing the test)"
            )

    with capsys.disabled():
        print("\n" + "=" * 72)
        print("DESIGNER RESPONSE")
        print("=" * 72)
        print(json.dumps(designer_payload, indent=2))
        print("=" * 72)

    scored: list[dict] = []
    model_path = resolve_chemprop_model_path()
    if not candidates:
        with capsys.disabled():
            _warn("No candidates to score; skipping chemistry scoring.")
    elif not model_path.exists():
        with capsys.disabled():
            _warn(
                f"ChemProp model not found at {model_path}; "
                f"skipping chemistry scoring."
            )
    else:
        with capsys.disabled():
            print("\n" + "=" * 72)
            print(f"CHEMISTRY SCORING  (model={model_path})")
            print("=" * 72)

        scored = run_chemistry_scoring_pipeline(
            candidates,
            model_path=model_path,
        )

        with capsys.disabled():
            print(json.dumps(scored, indent=2))
            print("=" * 72)

    out_payload = {
        "designer": designer_payload,
        "scored": scored,
    }
    OUT_PATH.write_text(
        json.dumps(out_payload, indent=2) + "\n",
        encoding="utf-8",
    )

    with capsys.disabled():
        print(f"Wrote {OUT_PATH}")
        print("=" * 72 + "\n")

    assert designer_payload["seed_id"] == request.seed.seed_id
