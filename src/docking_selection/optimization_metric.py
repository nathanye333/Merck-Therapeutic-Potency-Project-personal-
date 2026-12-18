"""Configurable optimization metrics used for ranking, elites, and improvement.

Docking always produces a raw Vina score. The run's ``optimization_metric`` turns
that (plus optional descriptors such as QED) into the scalar the campaign
minimizes or maximizes. Default is identity (raw docking).
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import math
from typing import Any, Mapping

from rdkit import Chem
from rdkit.Chem import QED

KIND_DOCKING = "docking"
KIND_F2_QED_PEN = "f2_qed_pen"
KNOWN_KINDS = (KIND_DOCKING, KIND_F2_QED_PEN)


@dataclass(frozen=True)
class OptimizationMetric:
    """One named scalar objective for a run."""

    kind: str = KIND_DOCKING
    weight: float = 10.0
    direction: str = "minimize"

    def __post_init__(self):
        if self.kind not in KNOWN_KINDS:
            raise ValueError(f"optimization_metric.kind must be one of {KNOWN_KINDS}")
        if isinstance(self.weight, bool) or not isinstance(self.weight, (int, float)) or not math.isfinite(self.weight):
            raise ValueError("optimization_metric.weight must be a finite number")
        if float(self.weight) < 0:
            raise ValueError("optimization_metric.weight must be >= 0")
        if self.direction not in {"minimize", "maximize"}:
            raise ValueError("optimization_metric.direction must be minimize or maximize")

    @property
    def endpoint(self) -> str:
        if self.kind == KIND_F2_QED_PEN:
            return "F2_qed_pen"
        return "F2_docking_score"

    @property
    def units(self) -> str:
        if self.kind == KIND_F2_QED_PEN:
            return "kcal/mol_eq"
        return "kcal/mol"

    @property
    def is_identity(self) -> bool:
        return self.kind == KIND_DOCKING

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "weight": float(self.weight),
            "direction": self.direction,
            "endpoint": self.endpoint,
            "units": self.units,
        }

    def qed_of(self, smiles: str) -> float:
        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            raise ValueError(f"Cannot parse SMILES for QED: {smiles!r}")
        return float(QED.qed(mol))

    def from_docking(
        self,
        docking: float,
        *,
        smiles: str | None = None,
        qed: float | None = None,
    ) -> float:
        """Map a raw docking score into the optimization scalar."""
        docking = float(docking)
        if not math.isfinite(docking):
            raise ValueError("docking score must be finite")
        if self.kind == KIND_DOCKING:
            return docking
        if self.kind == KIND_F2_QED_PEN:
            if qed is None:
                if not smiles:
                    raise ValueError("f2_qed_pen requires smiles or qed")
                qed = self.qed_of(smiles)
            qed = float(qed)
            if not math.isfinite(qed) or not 0.0 <= qed <= 1.0:
                raise ValueError("qed must be finite in [0, 1]")
            return docking + float(self.weight) * (1.0 - qed)
        raise ValueError(f"unsupported metric kind {self.kind!r}")

    def transform_measurement(
        self,
        measurement: Mapping[str, Any],
        *,
        smiles: str | None = None,
        qed: float | None = None,
    ) -> dict[str, Any]:
        """Return a Measurement-like dict in this metric's endpoint."""
        if self.is_identity:
            return dict(measurement)
        score = self.from_docking(float(measurement["score"]), smiles=smiles, qed=qed)
        return {
            "score": float(score),
            "endpoint": self.endpoint,
            "units": self.units,
            "direction": self.direction,
            "raw_docking_score": float(measurement["score"]),
            "raw_docking_endpoint": measurement.get("endpoint"),
            "raw_docking_units": measurement.get("units"),
        }

    def transform_record(self, record: DockedRecord) -> DockedRecord:
        if self.is_identity:
            return record
        score = self.from_docking(record.score, smiles=record.smiles)
        predicted = None
        pred_endpoint = pred_units = pred_direction = None
        if record.predicted_score is not None:
            predicted = self.from_docking(record.predicted_score, smiles=record.smiles)
            pred_endpoint, pred_units, pred_direction = self.endpoint, self.units, self.direction
        return replace(
            record,
            score=score,
            endpoint=self.endpoint,
            units=self.units,
            direction=self.direction,
            predicted_score=predicted,
            predicted_endpoint=pred_endpoint,
            predicted_units=pred_units,
            predicted_direction=pred_direction,
        )

    def transform_records(self, records: list[DockedRecord]) -> list[DockedRecord]:
        if self.is_identity:
            return list(records)
        return [self.transform_record(record) for record in records]


def parse_optimization_metric(block: Mapping[str, Any] | None) -> OptimizationMetric:
    """Parse a config ``optimization_metric`` object (or None → docking identity)."""
    if block is None:
        return OptimizationMetric()
    if not isinstance(block, dict):
        raise ValueError("optimization_metric must be an object")
    # endpoint/units are derived outputs from to_dict(); ignore on parse so round-trips work.
    allowed = {"kind", "weight", "direction", "endpoint", "units"}
    unknown = set(block) - allowed
    if unknown:
        raise ValueError(f"Unknown optimization_metric fields: {sorted(unknown)}")
    kind = block.get("kind", KIND_DOCKING)
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError("optimization_metric.kind must be a non-empty string")
    weight = block.get("weight", 10.0)
    direction = block.get("direction", "minimize")
    return OptimizationMetric(kind=kind, weight=float(weight), direction=direction)
