"""Configurable optimization metrics."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_MOD = _ROOT / "src" / "docking_selection" / "optimization_metric.py"


def _load():
    name = "optimization_metric_under_test"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, _MOD)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_parse_default_is_docking_identity():
    mod = _load()
    metric = mod.parse_optimization_metric(None)
    assert metric.is_identity
    assert metric.from_docking(-11.2) == -11.2


def test_f2_qed_pen_formula():
    mod = _load()
    metric = mod.parse_optimization_metric({"kind": "f2_qed_pen", "weight": 10})
    assert metric.from_docking(-11.2, qed=0.8111) == pytest.approx(-9.311)
    assert metric.endpoint == "F2_qed_pen"
    assert metric.units == "kcal/mol_eq"


def test_transform_measurement_keeps_raw_docking():
    mod = _load()
    metric = mod.parse_optimization_metric({"kind": "f2_qed_pen"})
    out = metric.transform_measurement(
        {
            "score": -10.0,
            "endpoint": "F2_docking_score",
            "units": "kcal/mol",
            "direction": "minimize",
        },
        qed=0.8,
    )
    assert out["score"] == pytest.approx(-8.0)
    assert out["endpoint"] == "F2_qed_pen"
    assert out["raw_docking_score"] == -10.0


def test_unknown_kind_rejected():
    mod = _load()
    with pytest.raises(ValueError, match="kind"):
        mod.parse_optimization_metric({"kind": "not_a_real_metric"})
