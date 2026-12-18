"""Opt-in live NRP smoke tests for the Molecular Designer.

Run explicitly (not part of default pytest):
  pytest -m live tests/test_live_designer.py

Requires NRP_LLM_API_KEY in the environment or .env.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from dotenv import load_dotenv

from molecular_designer.chemistry import standardize_smiles
from molecular_designer.designer import run_designer_for_seed
from molecular_designer.schemas import DesignerRequest

pytestmark = pytest.mark.live


def _require_api_key() -> None:
    load_dotenv(Path(".env"))
    key = (os.getenv("NRP_LLM_API_KEY") or "").strip().strip('"').strip("'")
    if not key:
        pytest.skip("NRP_LLM_API_KEY not set; skipping live Designer test")


def _assert_response_ok(resp, request: DesignerRequest) -> None:
    assert resp.round_id == request.round_id
    assert resp.seed_id == request.seed.seed_id
    assert resp.mode == request.seed.mode
    assert resp.meta.attempts in (1, 2)
    assert resp.meta.requested == request.n_for_this_seed
    assert len(resp.candidates) == request.n_for_this_seed
    assert resp.meta.accepted == request.n_for_this_seed

    smiles = [c.smiles for c in resp.candidates]
    assert len(smiles) == len(set(smiles)), "candidates must be unique"
    for cand in resp.candidates:
        assert cand.parent_seed_id == request.seed.seed_id
        assert cand.mode == request.seed.mode
        assert standardize_smiles(cand.smiles) == cand.smiles

    dumped = resp.model_dump()
    assert "dock" not in dumped
    assert "chemprop" not in dumped
    for cand in dumped["candidates"]:
        assert "dock" not in cand
        assert "chemprop" not in cand
        assert "score" not in cand


def test_live_local_mode_designer() -> None:
    _require_api_key()
    request = DesignerRequest.model_validate(
        {
            "round_id": "live-local",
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
                "instruction": "Small SAR edits around the ethanolamine linker; keep the naphthalene.",
                "keep_smarts": ["c1ccc2ccccc2c1", "[CX4][NX3]"],
                "avoid_smarts": ["[N+](=O)[O-]"],
                "sim_to_parent": [0.35, 0.85],
            },
            "n_for_this_seed": 2,
            "lineage": [],
            "retrieved_neighbors": [],
        }
    )
    resp = run_designer_for_seed(request)
    _assert_response_ok(resp, request)


def test_live_diverse_mode_designer() -> None:
    _require_api_key()
    request = DesignerRequest.model_validate(
        {
            "round_id": "live-diverse",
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
                "seed_id": "D1",
                "mode": "diverse",
                "smiles": None,
                "instruction": (
                    "Propose a different scaffold for a thrombin (F2) binder; "
                    "druglike, no nitro groups."
                ),
                "keep_smarts": [],
                "avoid_smarts": ["[N+](=O)[O-]"],
                "sim_to_parent": None,
            },
            "n_for_this_seed": 2,
            "lineage": [],
            "retrieved_neighbors": [],
        }
    )
    resp = run_designer_for_seed(request)
    _assert_response_ok(resp, request)
