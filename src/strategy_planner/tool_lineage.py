"""Iterate off tool productions: promote winners as next parents + budget bias."""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from strategy_planner.tool_plan import (
    GENERATOR_TOOLS,
    ToolBudget,
    ToolCaps,
    budgets_by_name,
    clamp_tool_budgets,
)

TOOL_SOURCES = frozenset(
    {
        "enum_edits",
        "brics_crossover",
        "brics_replace",
        "mmp_edits",
        "scaffold_hop_retrieve",
        "rxn_explore",
        "ga_mutate",
        "selfies_mutate",
        "aza_scan",
        "halo_migrate",
        "ring_contract",
    }
)

DEFAULT_DOCK_CEILING = -13.5
DEFAULT_MAX_PARENTS = 12
DEFAULT_MAX_CARRYOVER = 16
DEFAULT_QED_PEN_WEIGHT = 10.0


def tool_source_of(hypothesis: str | None) -> str | None:
    if not isinstance(hypothesis, str) or not hypothesis:
        return None
    head = hypothesis.split("|", 1)[0]
    return head if head in TOOL_SOURCES else None


@dataclass
class ToolLineageSnapshot:
    """Prior-round tool outcomes used to drive the next round."""

    prefer_parents: list[str] = field(default_factory=list)
    parent_scores: dict[str, float] = field(default_factory=dict)
    dock_hit_counts: dict[str, int] = field(default_factory=dict)
    carryover_proposals: list[dict[str, Any]] = field(default_factory=list)
    winners: list[dict[str, Any]] = field(default_factory=list)

    def to_artifact(self) -> dict[str, Any]:
        return {
            "prefer_parents": list(self.prefer_parents),
            "parent_scores": dict(self.parent_scores),
            "dock_hit_counts": dict(self.dock_hit_counts),
            "n_carryover": len(self.carryover_proposals),
            "winners": list(self.winners),
        }


def _predicted_objective(
    row: dict[str, Any],
    smiles: str,
    *,
    weight: float = DEFAULT_QED_PEN_WEIGHT,
) -> float | None:
    """Rank key for undocked leftovers: prefer f when CSV still has raw ChemProp."""
    try:
        pred = float(row.get("predicted_score"))
    except (TypeError, ValueError):
        return None
    endpoint = str(row.get("prediction_endpoint") or "")
    if endpoint == "F2_qed_pen":
        return pred
    try:
        from rdkit.Chem import MolFromSmiles, QED

        mol = MolFromSmiles(smiles)
        if mol is None:
            return pred
        qed = float(QED.qed(mol))
    except Exception:
        return pred
    if not (0.0 <= qed <= 1.0):
        return pred
    return pred + float(weight) * (1.0 - qed)


def load_tool_lineage(
    prev_dir: Path | str | None,
    *,
    dock_ceiling: float = DEFAULT_DOCK_CEILING,
    max_parents: int = DEFAULT_MAX_PARENTS,
    max_carryover: int = DEFAULT_MAX_CARRYOVER,
    qed_pen_weight: float = DEFAULT_QED_PEN_WEIGHT,
) -> ToolLineageSnapshot:
    """Read prior ``candidates.csv`` and extract tool winners + predicted leftovers.

    Undocked carryover / prefer fill ranks by predicted f when the CSV still
    stores raw ChemProp (``prediction_endpoint != F2_qed_pen``).
    """
    empty = ToolLineageSnapshot()
    if prev_dir is None:
        return empty
    path = Path(prev_dir) / "candidates.csv"
    if not path.is_file():
        return empty

    docked_winners: list[tuple[float, str, str]] = []  # score, smiles, tool
    undocked_pred: list[tuple[float, str, str]] = []  # predicted objective, smiles, tool
    hit_counts: dict[str, int] = {t: 0 for t in TOOL_SOURCES}

    try:
        with path.open(encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                src = row.get("generation_source") or tool_source_of(row.get("hypothesis"))
                if src not in TOOL_SOURCES:
                    continue
                smi = row.get("canonical_smiles") or row.get("original_smiles")
                if not isinstance(smi, str) or not smi.strip():
                    continue
                dock_status = (row.get("docking_status") or "").strip().lower()
                if dock_status == "completed":
                    hit_counts[src] = hit_counts.get(src, 0) + 1
                    try:
                        sc = float(row.get("docking_score"))
                    except (TypeError, ValueError):
                        continue
                    if sc <= float(dock_ceiling):
                        docked_winners.append((sc, smi, src))
                    continue
                # Undocked but scored leftovers — re-queue strongest by predicted f.
                if (row.get("status") or "") != "eligible":
                    continue
                pred = _predicted_objective(
                    row, smi, weight=float(qed_pen_weight)
                )
                if pred is None:
                    continue
                undocked_pred.append((pred, smi, src))
    except OSError:
        return empty

    docked_winners.sort(key=lambda t: t[0])  # best dock first
    undocked_pred.sort(key=lambda t: t[0])

    prefer: list[str] = []
    scores: dict[str, float] = {}
    winners: list[dict[str, Any]] = []
    seen: set[str] = set()
    for sc, smi, src in docked_winners:
        if smi in seen:
            continue
        seen.add(smi)
        prefer.append(smi)
        scores[smi] = float(sc)
        winners.append(
            {"smiles": smi, "dock": float(sc), "tool": src, "kind": "docked"}
        )
        if len(prefer) >= int(max_parents):
            break

    # If few docked winners, fill prefer with top undocked predicted-f tool kids.
    for pred, smi, src in undocked_pred:
        if len(prefer) >= int(max_parents):
            break
        if smi in seen:
            continue
        seen.add(smi)
        prefer.append(smi)
        # Store predicted objective as a soft score so chain parents still rank.
        scores[smi] = float(pred)
        winners.append(
            {
                "smiles": smi,
                "predicted": float(pred),
                "tool": src,
                "kind": "undocked_predicted_f",
            }
        )

    # Re-inject undocked predicted leftovers even if also prefer parents —
    # prefer drives next edits; carryover re-competes for the dock slot.
    docked_smiles = {smi for _, smi, _ in docked_winners}
    carryover: list[dict[str, Any]] = []
    carry_seen: set[str] = set()
    for pred, smi, src in undocked_pred:
        if len(carryover) >= int(max_carryover):
            break
        if smi in carry_seen or smi in docked_smiles:
            continue
        carry_seen.add(smi)
        carryover.append(
            {
                "smiles": smi,
                "parent": None,
                "source": "tool_carryover",
                "tool": src,
                "predicted": float(pred),
            }
        )

    return ToolLineageSnapshot(
        prefer_parents=prefer,
        parent_scores=scores,
        dock_hit_counts={k: v for k, v in hit_counts.items() if v > 0},
        carryover_proposals=carryover,
        winners=winners,
    )


def boost_tool_budgets(
    budgets: list[ToolBudget] | None,
    dock_hit_counts: dict[str, int] | None,
    caps: ToolCaps,
    *,
    boost_factor: float = 1.5,
    min_boost_n: int = 8,
    skip_tools: set[str] | frozenset[str] | None = None,
) -> list[ToolBudget]:
    """Raise budgets for tools that produced docks last round; then re-clamp.

    ``skip_tools`` leaves those names at their planned ``n`` (used under MCTS
    escape/reseed so BRICS lineage hits cannot undo the hard escape caps).
    """
    if not budgets:
        return []
    hits = dock_hit_counts or {}
    skip = set(skip_tools or ())
    by = budgets_by_name(budgets)
    out: list[ToolBudget] = []
    for name, b in by.items():
        n = int(b.n)
        h = int(hits.get(name, 0) or 0)
        if h > 0 and name in GENERATOR_TOOLS and name not in skip:
            boosted = max(n, min_boost_n, int(round(n * boost_factor)), min(caps.max_for(name), h * 3))
            n = min(caps.max_for(name), max(n, boosted))
        out.append(
            ToolBudget(name=b.name, n=n, enabled=b.enabled or n > 0, args=dict(b.args or {}))
        )
    return clamp_tool_budgets(out, caps)
