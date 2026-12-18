"""QED-pen objective helpers and display detection."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_MOD_PATH = _ROOT / "workflow_controller" / "qed_pen.py"


def _load_qed_pen():
    # Load the module file directly so Windows hosts without fcntl can still unit-test
    # the pure helpers without importing workflow_controller.__init__.
    name = "workflow_controller_qed_pen_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _MOD_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


qed_pen = _load_qed_pen()


def test_objective_score_matches_dockstring_formula():
    # F2=-8.3, QED≈0.897 → f = -8.3 + 10*(1-QED) ≈ -7.268
    assert qed_pen.objective_score(-8.3, 0.8967529602291551) == pytest.approx(-7.267529602291551)


def test_is_qed_pen_display_from_flag_and_prompt():
    assert qed_pen.is_qed_pen_display(display_score="f2_qed_pen")
    assert qed_pen.is_qed_pen_display(objective_prompt="minimize F2 + 10*(1-QED)")
    assert qed_pen.is_qed_pen_display(settings={"display_score": "f2_qed_pen"})
    assert not qed_pen.is_qed_pen_display(objective_prompt="HIT ≤−15.5 in-limit")
    assert not qed_pen.is_qed_pen_display(display_score="docking")


def test_best_objective_row_prefers_lower_f_not_lower_docking():
    molecules = [
        {
            "role": "candidate",
            "molecule_id": "greasy",
            "metrics": {"docking_score": -13.0, "qed": 0.2, "objective_score": -5.0},
        },
        {
            "role": "candidate",
            "molecule_id": "balanced",
            "metrics": {"docking_score": -11.0, "qed": 0.8, "objective_score": -9.0},
        },
        {
            "role": "seed_reference",
            "molecule_id": "seed",
            "metrics": {"docking_score": -12.0, "qed": 0.9, "objective_score": -11.0},
        },
    ]
    best = qed_pen.best_objective_row(molecules)
    assert best["candidate_id"] == "balanced"
    assert best["objective_score"] == -9.0
