"""Shared data and interfaces for connecting Parts 1–3 to the controller.

Protocols describe the methods an adapter must provide; teammates can implement
them with ordinary Python classes and pass those objects through Components.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from pathlib import Path
import re
from typing import Protocol

# AutoDock Vina seed used by the published DOCKSTRING dataset / package defaults.
# Treat as the project ground-truth docking seed (do not mix with seed=42 scores).
DOCKSTRING_DEFAULT_SEED = 974528263


@dataclass(frozen=True)
class Measurement:
    """A score plus the endpoint, units, and direction needed to interpret it."""
    score: float
    endpoint: str
    units: str
    direction: str = "minimize"

    def __post_init__(self):
        if isinstance(self.score, bool) or not math.isfinite(self.score):
            raise ValueError("A measurement must contain a finite numeric score")
        if not self.endpoint or not self.units or self.direction not in {"minimize", "maximize"}:
            raise ValueError("Declare endpoint, units, and minimize/maximize direction")

    def to_dict(self):
        return asdict(self)


@dataclass(frozen=True)
class RoundConfig:
    """Settings for one round within a multi-round run."""
    run_id: str
    round_id: int = 1
    target: str = "F2"
    max_proposals: int = 20
    docking_budget: int = 3  # Maximum attempts within docking_budget_scope.
    docking_batch_size: int = 3  # Maximum shortlisted molecules in this round.
    # DOCKSTRING dataset / package default Vina seed (ground-truth for this project).
    seed: int = DOCKSTRING_DEFAULT_SEED
    seeds: tuple[str, ...] = ()
    dock_seed_baseline: bool = False
    docking_budget_scope: str = "run"
    # When any ChemProp score is <= threshold, raise this round's selection batch size
    # (ChemProp ceiling band: ranking among strong preds is unreliable).
    chemprop_ceiling_threshold: float | None = None
    chemprop_ceiling_batch_size: int | None = None

    def __post_init__(self):
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}", self.run_id):
            raise ValueError("run_id must be a short filename-safe identifier")
        for name, minimum, maximum in [("round_id", 1, 100000), ("max_proposals", 1, 200),
                                       ("docking_budget", 0, 100000), ("docking_batch_size", 0, 200),
                                       ("seed", 0, 2147483647)]:
            value = getattr(self, name)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ValueError(f"Invalid {name}")
        if not isinstance(self.target, str) or not self.target:
            raise ValueError("target is required")
        if not all(isinstance(s, str) and s.strip() for s in self.seeds):
            raise ValueError("seeds must contain nonempty SMILES strings")
        if type(self.dock_seed_baseline) is not bool:
            raise ValueError("dock_seed_baseline must be a boolean")
        if self.dock_seed_baseline and (len(self.seeds) != 1 or self.docking_budget < 1):
            raise ValueError("Seed baseline docking requires exactly one seed and at least one docking attempt")
        if self.docking_budget_scope not in {"run", "round"}:
            raise ValueError("docking_budget_scope must be run or round")
        thr, ceil_batch = self.chemprop_ceiling_threshold, self.chemprop_ceiling_batch_size
        if (thr is None) ^ (ceil_batch is None):
            raise ValueError(
                "chemprop_ceiling_threshold and chemprop_ceiling_batch_size must be set together"
            )
        if thr is not None:
            if isinstance(thr, bool) or not isinstance(thr, (int, float)) or not math.isfinite(float(thr)):
                raise ValueError("chemprop_ceiling_threshold must be a finite number")
            object.__setattr__(self, "chemprop_ceiling_threshold", float(thr))
            if type(ceil_batch) is not int or not 1 <= ceil_batch <= 200:
                raise ValueError("chemprop_ceiling_batch_size must be an integer in 1..200")
            if ceil_batch < self.docking_batch_size:
                raise ValueError(
                    "chemprop_ceiling_batch_size must be >= docking_batch_size"
                )
            if ceil_batch > self.docking_budget:
                raise ValueError(
                    "chemprop_ceiling_batch_size cannot exceed docking_budget "
                    "(raise docking_budget so ceiling docks can be charged)"
                )

    @property
    def budget_round_id(self):
        return self.round_id if self.docking_budget_scope == "round" else None

    def to_dict(self):
        result = {**asdict(self), "seeds": list(self.seeds)}
        # Preserve configuration identity when resuming pre-baseline experiments.
        if not self.dock_seed_baseline:
            result.pop("dock_seed_baseline")
        if self.docking_budget_scope == "run":
            result.pop("docking_budget_scope")
        if self.chemprop_ceiling_threshold is None:
            result.pop("chemprop_ceiling_threshold", None)
            result.pop("chemprop_ceiling_batch_size", None)
        return result


class Generator(Protocol):
    signature: dict

    def generate(self, context: dict, workdir: Path) -> dict:
        """Return proposals with smiles, parent_id, hypothesis and optional generation_source."""
        ...


class Chemistry(Protocol):
    signature: dict

    def screen(self, smiles: str) -> dict:
        """Return canonical_smiles, eligible, reasons, properties; raise for invalid SMILES."""
        ...


class Predictor(Protocol):
    signature: dict

    def predict(self, canonical_smiles: str) -> Measurement: ...


class BatchPredictor(Protocol):
    """Score one ordered batch; return exactly one measurement per input."""
    signature: dict

    def predict_many(self, canonical_smiles: list[str]) -> list[Measurement]: ...


class Selector(Protocol):
    signature: dict

    def select(self, candidates: list[dict], limit: int) -> list[dict]:
        """Return [{candidate_id, reason}] drawn only from the supplied candidates.

        Optional extension: a selector that sets ``uses_context = True`` is called as
        ``select(candidates, limit, context)`` instead, where context holds the round's seeds,
        saved generation payload (search-mode provenance), and earlier completed docking
        attempts. If it also defines ``select_detailed(candidates, limit, context)`` returning
        ``(selection, report)``, the report is saved as the ``selection_report`` stage.
        """
        ...


class Docker(Protocol):
    signature: dict

    def dock(self, canonical_smiles: str, workdir: Path) -> dict:
        """Return {measurement: Measurement.to_dict(), artifacts: {...}} or raise."""
        ...

    def recover(self, canonical_smiles: str, workdir: Path) -> dict | None:
        """Read a finished attempt after a crash. Never initiate another calculation."""
        ...


@dataclass(frozen=True)
class Components:
    """Replace these adapters to connect teammates' modules without rewriting the controller."""
    generator: Generator
    chemistry: Chemistry
    predictor: Predictor | BatchPredictor
    selector: Selector
    docker: Docker
    potency: object | None = None
    evaluation: object | None = None
    # Run-level scalar objective (default: raw docking). Not part of docking cache identity.
    optimization_metric: object | None = None

    def signatures(self):
        # Potency and evaluation are supplemental annotations with their own ledgers;
        # it does not participate in selection or docking cache identity.
        return {name: getattr(self, name).signature for name in
                ("generator", "chemistry", "predictor", "selector", "docker")}
