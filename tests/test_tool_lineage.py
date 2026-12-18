"""Tests for tool-winner promotion + budget boost lineage loop."""

from __future__ import annotations

import csv
from pathlib import Path

from strategy_planner.tool_executor import execute_tool_budgets, hypothesis_for
from strategy_planner.tool_lineage import (
    boost_tool_budgets,
    load_tool_lineage,
    tool_source_of,
)
from strategy_planner.tool_plan import ToolBudget, ToolCaps


def _write_candidates(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "hypothesis",
        "canonical_smiles",
        "original_smiles",
        "docking_status",
        "docking_score",
        "status",
        "predicted_score",
    ]
    with path.open("w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: r.get(k, "") for k in fields})


def test_tool_source_of_strips_suffix():
    assert tool_source_of("enum_edits|parent=CCO") == "enum_edits"
    assert tool_source_of("tool_carryover|from=mmp_edits|predicted=-12.1") is None
    assert tool_source_of("designer") is None
    assert tool_source_of(None) is None


def test_load_tool_lineage_winners_and_carryover(tmp_path: Path):
    prev = tmp_path / "round_001"
    _write_candidates(
        prev / "candidates.csv",
        [
            {
                "hypothesis": "enum_edits|x",
                "canonical_smiles": "CC(=O)Oc1ccccc1C(=O)O",
                "docking_status": "completed",
                "docking_score": "-14.1",
                "status": "eligible",
                "predicted_score": "-13.0",
            },
            {
                "hypothesis": "mmp_edits|x",
                "canonical_smiles": "CCO",
                "docking_status": "completed",
                "docking_score": "-13.6",
                "status": "eligible",
                "predicted_score": "-12.5",
            },
            {
                "hypothesis": "ga_mutate|x",
                "canonical_smiles": "CCN",
                "docking_status": "",
                "docking_score": "",
                "status": "eligible",
                "predicted_score": "-13.2",
            },
            {
                "hypothesis": "rxn_explore|x",
                "canonical_smiles": "CCC",
                "docking_status": "",
                "docking_score": "",
                "status": "eligible",
                "predicted_score": "-12.8",
            },
            {
                "hypothesis": "designer",
                "canonical_smiles": "CCCC",
                "docking_status": "completed",
                "docking_score": "-14.0",
                "status": "eligible",
                "predicted_score": "-13.5",
            },
        ],
    )
    snap = load_tool_lineage(prev, dock_ceiling=-13.5, max_parents=12, max_carryover=16)
    assert "CC(=O)Oc1ccccc1C(=O)O" in snap.prefer_parents
    assert "CCO" in snap.prefer_parents
    assert snap.dock_hit_counts.get("enum_edits") == 1
    assert snap.dock_hit_counts.get("mmp_edits") == 1
    assert "ga_mutate" not in snap.dock_hit_counts
    # Undocked ChemProp leftovers re-queue even if also prefer fillers.
    carry_smiles = {c["smiles"] for c in snap.carryover_proposals}
    assert "CCN" in carry_smiles
    assert "CCC" in carry_smiles
    assert snap.parent_scores["CC(=O)Oc1ccccc1C(=O)O"] == -14.1


def test_load_tool_lineage_empty_without_csv(tmp_path: Path):
    snap = load_tool_lineage(tmp_path / "missing")
    assert snap.prefer_parents == []
    assert snap.carryover_proposals == []
    assert snap.dock_hit_counts == {}


def test_boost_tool_budgets_raises_hit_tools():
    caps = ToolCaps(
        max_proposals=100,
        max_tool_fraction=0.85,
        per_tool_max={"enum_edits": 80, "mmp_edits": 40, "ga_mutate": 20},
        enabled={"enum_edits": True, "mmp_edits": True, "ga_mutate": True},
        on_plateau=True,
    )
    budgets = [
        ToolBudget(name="enum_edits", n=20, enabled=True),
        ToolBudget(name="mmp_edits", n=4, enabled=True),
        ToolBudget(name="ga_mutate", n=10, enabled=True),
    ]
    out = boost_tool_budgets(
        budgets, {"enum_edits": 10, "mmp_edits": 2}, caps, boost_factor=1.5
    )
    by = {b.name: b.n for b in out}
    assert by["enum_edits"] > 20
    assert by["mmp_edits"] >= 8  # min_boost_n
    assert by["ga_mutate"] == 10  # no hits → unchanged (pre-clamp)


def test_boost_tool_budgets_skip_tools_keeps_planned_n():
    caps = ToolCaps(
        max_proposals=100,
        max_tool_fraction=0.85,
        per_tool_max={"brics_crossover": 40, "scaffold_hop_retrieve": 40},
        enabled={"brics_crossover": True, "scaffold_hop_retrieve": True},
        on_plateau=True,
    )
    budgets = [
        ToolBudget(name="brics_crossover", n=4, enabled=True),
        ToolBudget(name="scaffold_hop_retrieve", n=10, enabled=True),
    ]
    out = boost_tool_budgets(
        budgets,
        {"brics_crossover": 12, "scaffold_hop_retrieve": 2},
        caps,
        skip_tools={"brics_crossover"},
    )
    by = {b.name: b.n for b in out}
    assert by["brics_crossover"] == 4  # escape cap preserved
    assert by["scaffold_hop_retrieve"] > 10


def test_hypothesis_for_tool_carryover():
    h = hypothesis_for(
        "tool_carryover",
        {"smiles": "CCO", "tool": "enum_edits", "predicted": -13.1},
    )
    assert h.startswith("tool_carryover|")
    assert "from=enum_edits" in h


def test_execute_prepends_chain_into_elites(monkeypatch):
    """chain_parents become elite pool for GA when elite_smiles alone would not fire."""
    captured: dict = {}

    def fake_ga_mutate(*, parent_smiles, **kwargs):
        captured["parents"] = list(parent_smiles)
        return []

    monkeypatch.setattr(
        "strategy_planner.ga_mutate.ga_mutate",
        fake_ga_mutate,
        raising=False,
    )
    # Import path used inside execute_tool_budgets
    import strategy_planner.ga_mutate as ga_mod

    monkeypatch.setattr(ga_mod, "ga_mutate", fake_ga_mutate)

    budgets = [ToolBudget(name="ga_mutate", n=4, enabled=True)]
    # Empty elite_smiles — chain alone must drive parents.
    execute_tool_budgets(
        budgets,
        elite_smiles=[],
        chain_parents=["CCO", "CCN"],
        chain_scores={"CCO": -14.0},
        chemistry_limits={"max_mw": 500, "max_heavy_atoms": 36, "max_rotatable_bonds": 8},
    )
    assert captured.get("parents") == ["CCO", "CCN"]
