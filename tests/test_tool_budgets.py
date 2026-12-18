"""Tests for planner tool_budgets allocation, clamps, and executors."""

from __future__ import annotations

from strategy_planner.schemas import (
    Budgets,
    Digest,
    EliteMolecule,
    HumanObjective,
    PlannerRequest,
)
from strategy_planner.tool_plan import (
    ToolBudget,
    ToolCaps,
    clamp_tool_budgets,
    default_tool_budgets,
    planned_n,
    tool_caps_from_settings,
)


def _request(**kwargs) -> PlannerRequest:
    elites = kwargs.pop("elites", None) or [
        EliteMolecule(seed_id="e1", smiles="CCO", dock=-13.0),
    ]
    return PlannerRequest(
        round_id="r1",
        round_index=kwargs.pop("round_index", 5),
        objective=kwargs.pop("objective", "strong_diverse_lineages"),
        objective_prompt=kwargs.pop("objective_prompt", None),
        human_objective=HumanObjective(
            soft_threshold=kwargs.pop("soft_threshold", -14.5)
        ),
        budgets=Budgets(
            max_propose=50, max_dock_k=16, max_rounds=100, rounds_remaining=90
        ),
        elite_pool=elites,
        digest=Digest(
            rounds_since_improvement=kwargs.pop("rsi", 0),
            best_dock_so_far=kwargs.pop("best_dock", -13.0),
        ),
        lineage_summary=kwargs.pop(
            "lineage_summary",
            {
                "n_lineages_le_12_5": 3,
                "leader_dock_fraction": 0.4,
                "lineages": [],
            },
        ),
        campaign_mode_enabled=kwargs.pop("campaign_mode_enabled", True),
    )


def test_clamp_reserves_designer_fraction():
    caps = ToolCaps(
        max_proposals=50,
        max_tool_fraction=0.7,
        per_tool_max={"enum_edits": 40, "brics_crossover": 20},
        enabled={"enum_edits": True, "brics_crossover": True},
        on_plateau=True,
    )
    budgets = [
        ToolBudget(name="enum_edits", n=40, enabled=True),
        ToolBudget(name="brics_crossover", n=20, enabled=True),
    ]
    out = clamp_tool_budgets(budgets, caps)
    gen = sum(b.n for b in out if b.name in {"enum_edits", "brics_crossover"})
    assert gen <= 35  # 0.7 * 50
    assert planned_n(out, "enum_edits") + planned_n(out, "brics_crossover") == gen


def test_plateau_only_forces_zero_off_plateau():
    caps = ToolCaps(
        max_proposals=50,
        per_tool_max={"brics_crossover": 10},
        enabled={"brics_crossover": True},
        plateau_only={"brics_crossover": True},
        on_plateau=False,
    )
    out = clamp_tool_budgets(
        [ToolBudget(name="brics_crossover", n=10, enabled=True)], caps
    )
    assert planned_n(out, "brics_crossover") == 0


def test_tool_caps_from_settings_enum_enabled():
    caps = tool_caps_from_settings(
        {
            "enum_edits_enabled": True,
            "enum_edits_n": 40,
            "crossover_enabled": True,
            "crossover_n": 6,
            "max_tool_fraction": 0.7,
        },
        max_proposals=50,
        on_plateau=False,
    )
    assert caps.max_for("enum_edits") == 40
    assert caps.max_for("brics_crossover") == 6
    assert caps.enabled["enum_edits"] is True


def test_default_tool_budgets_exploit_raises_enum():
    caps = tool_caps_from_settings(
        {
            "enum_edits_enabled": True,
            "enum_edits_n": 40,
            "crossover_enabled": True,
            "crossover_n": 10,
            "crossover_on_plateau_only": True,
        },
        max_proposals=50,
        on_plateau=False,
    )
    req = _request(
        rsi=3,
        best_dock=-13.9,
        soft_threshold=-14.5,
        campaign_mode_enabled=True,
        lineage_summary={
            "n_lineages_le_12_5": 4,
            "leader_dock_fraction": 0.5,
            "lineages": [{"murcko": "c1ccccc1", "best_dock": -13.9}],
        },
    )
    budgets = default_tool_budgets(req, caps, stance="exploit_lineage")
    assert planned_n(budgets, "enum_edits") >= 20
    assert planned_n(budgets, "brics_crossover") <= 3


def test_default_tool_budgets_diversify_raises_brics_on_plateau():
    caps = tool_caps_from_settings(
        {
            "enum_edits_enabled": True,
            "enum_edits_n": 40,
            "crossover_enabled": True,
            "crossover_n": 10,
            "crossover_on_plateau_only": True,
            "scaffold_hop_enabled": True,
            "scaffold_hop_n": 4,
        },
        max_proposals=50,
        on_plateau=True,
    )
    req = _request(rsi=8, round_index=20)
    budgets = default_tool_budgets(req, caps, stance="diversify")
    assert planned_n(budgets, "brics_crossover") == 10
    assert planned_n(budgets, "scaffold_hop_retrieve") == 4
    assert planned_n(budgets, "enum_edits") < 40


def test_run_strategist_attaches_tool_budgets():
    from strategy_planner.schemas import ModeCounts, RoundSpec, WorkerPacket, PlannerResponse
    from strategy_planner.strategist import run_strategist

    caps = tool_caps_from_settings(
        {"enum_edits_enabled": True, "enum_edits_n": 40, "crossover_enabled": True, "crossover_n": 6},
        max_proposals=50,
        on_plateau=True,
    )
    req = _request(rsi=5, objective="strong_diverse_lineages")
    workers = [
        WorkerPacket(
            worker_id=f"W{i:02d}",
            mode="local" if i < 7 else "explore",
            seed_id="e1" if i < 7 else None,
            smiles="CCO" if i < 7 else None,
            instruction="test",
            n_propose=5,
            sim_to_parent=(0.4, 0.7) if i < 7 else None,
        )
        for i in range(10)
    ]
    resp = PlannerResponse(
        round_id="r1",
        round_spec=RoundSpec(
            n_propose=50,
            mix=ModeCounts(local=7, diverse=0, explore=3),
            dock_k=16,
        ),
        workers=workers,
        rationale_short="t",
    )
    _tuned, out, decision = run_strategist(req, resp, tool_caps=caps)
    assert decision.tool_budgets
    assert any(b.name == "enum_edits" and b.n > 0 for b in decision.tool_budgets)
    meta_sd = (out.meta or {}).get("strategy_decision") or {}
    assert meta_sd.get("tool_budgets")


def test_mmp_and_ga_produce_children():
    from strategy_planner.ga_mutate import ga_mutate
    from strategy_planner.mmp_edits import mmp_edits

    # Fluorinated aromatic with Cl for MMP; phenol for GA aromatic H.
    parent = "Oc1ccc(Cl)cc1"
    mmp = mmp_edits(parent_smiles=[parent], n_children=10)
    assert mmp.status in {"ok", "empty"}
    ga = ga_mutate(parent_smiles=[parent], n_children=10)
    assert ga.status == "ok"
    assert ga.children
    assert any(c.mutation.startswith("add_") for c in ga.children)


def test_selfies_mutate_produces_charge0_children():
    from rdkit import Chem

    from strategy_planner.selfies_mutate import selfies_mutate

    parent = "Cc1ccccc1"
    out = selfies_mutate(
        parent_smiles=[parent],
        n_children=8,
        max_attempts_per_child=80,
        seed=0,
    )
    assert out.status in {"ok", "empty"}
    if out.children:
        assert all(c.source == "selfies_mutate" for c in out.children)
        for c in out.children:
            mol = Chem.MolFromSmiles(c.smiles)
            assert mol is not None
            assert Chem.GetFormalCharge(mol) == 0


def test_aza_halo_ring_tools_on_elite_like_parent():
    from rdkit import Chem

    from strategy_planner.aza_scan import aza_scan
    from strategy_planner.halo_migrate import halo_migrate
    from strategy_planner.ring_contract import ring_contract

    # DiF aromatic with aliphatic ring CH2 for contract + F for migrate/aza.
    parent = "Fc1ccc2c(c1)CCCC2"
    aza = aza_scan(parent_smiles=[parent], n_children=8)
    assert aza.status == "ok"
    assert aza.children
    assert any("n" in c.smiles.lower() or "N" in c.smiles for c in aza.children)

    halo = halo_migrate(parent_smiles=[parent], n_children=8)
    assert halo.status == "ok"
    assert halo.children
    assert all(c.edit in {"f_migrate", "cl_migrate"} for c in halo.children)

    ring = ring_contract(parent_smiles=[parent], n_children=12, paired_swap=True)
    assert ring.status == "ok"
    assert ring.children
    assert any(c.edit in {"ch2_contract", "paired_f_swap"} for c in ring.children)
    for c in list(aza.children) + list(halo.children) + list(ring.children):
        mol = Chem.MolFromSmiles(c.smiles)
        assert mol is not None
        assert Chem.GetFormalCharge(mol) == 0


def test_execute_tool_budgets_new_polish_tools():
    from strategy_planner.tool_executor import execute_tool_budgets

    parent = "Fc1ccc2c(c1)CCCC2"
    budgets = [
        ToolBudget(name="aza_scan", n=4, enabled=True),
        ToolBudget(name="halo_migrate", n=4, enabled=True),
        ToolBudget(name="ring_contract", n=4, enabled=True),
    ]
    result = execute_tool_budgets(
        budgets,
        elite_smiles=[parent],
        elite_scores={parent: -15.0},
        chemistry_limits={
            "max_mw": 500,
            "max_heavy_atoms": 36,
            "max_rotatable_bonds": 8,
            "min_mw": 0,
        },
    )
    names = {c["name"] for c in result.tool_calls}
    assert {"aza_scan", "halo_migrate", "ring_contract"} <= names
    assert result.children


def test_execute_tool_budgets_runs_selfies_in_parallel_with_ga():
    from strategy_planner.tool_executor import execute_tool_budgets

    parent = "Cc1ccccc1"
    budgets = [
        ToolBudget(name="ga_mutate", n=4, enabled=True),
        ToolBudget(
            name="selfies_mutate",
            n=4,
            enabled=True,
            args={"max_edits": 1, "require_charge0": True, "seed": 1},
        ),
    ]
    result = execute_tool_budgets(
        budgets,
        elite_smiles=[parent],
        elite_scores={parent: -13.0},
        chemistry_limits={
            "max_mw": 500,
            "max_heavy_atoms": 36,
            "max_rotatable_bonds": 8,
            "min_mw": 0,
        },
        planner_settings={
            "ga_mutate_enabled": True,
            "selfies_mutate_enabled": True,
        },
    )
    names = {c["name"] for c in result.tool_calls}
    assert "ga_mutate" in names
    assert "selfies_mutate" in names
    assert "ga_mutate" in result.artifacts
    assert "selfies_mutate" in result.artifacts


def test_tool_caps_selfies_plateau_only_default():
    caps = tool_caps_from_settings(
        {
            "selfies_mutate_enabled": True,
            "selfies_mutate_n": 16,
            "max_proposals": 50,
        },
        on_plateau=False,
    )
    assert caps.enabled["selfies_mutate"] is True
    assert caps.plateau_only["selfies_mutate"] is True
    budgets = default_tool_budgets(
        _request(rsi=0),
        caps,
        stance="exploit_lineage",
    )
    assert planned_n(budgets, "selfies_mutate") == 0
    caps_plat = caps.model_copy(update={"on_plateau": True})
    budgets_plat = default_tool_budgets(
        _request(rsi=5),
        caps_plat,
        stance="diversify",
    )
    assert planned_n(budgets_plat, "selfies_mutate") > 0


def test_ga_mutate_works_on_oxadiazolone_like_elite():
    from strategy_planner.ga_mutate import ga_mutate

    # HA=36 elite: Me→F/Cl swaps must still yield in-limit children.
    parent = "Cc1cc(C)cc(-c2cc3ccc(C)cc3c(-c3nn4c(-c5ccccc5C)nc(=O)n4o3)c2C)c1"
    ga = ga_mutate(parent_smiles=[parent], n_children=12)
    assert ga.status == "ok"
    assert len(ga.children) >= 1
    assert any(c.mutation.startswith("me_to_") for c in ga.children)


def test_rxn_explore_produces_aryl_edits():
    from strategy_planner.rxn_explore import rxn_explore

    parent = "Cc1ccccc1"
    out = rxn_explore(parent_smiles=[parent], n_children=8)
    assert out.status == "ok"
    assert out.children
    assert any(
        c.reaction.startswith("aryl_") or c.reaction.startswith("me_to_")
        for c in out.children
    )


def test_brics_replace_produces_on_multi_ring_parents():
    from strategy_planner.brics_replace import brics_replace

    parents = [
        "Cc1cc(C)cc(-c2cc3ccc(C)cc3c(-c3nn4c(-c5ccccc5C)nc(=O)n4o3)c2C)c1",
        "Cc1cccc(-c2cc3ccc(C)cc3c(-c3nn4c(-c5ccc(F)cc5F)nc(=O)n4o3)c2C)c1",
    ]
    picks = brics_replace(parent_smiles=parents, n_children=8, mw_band=(200.0, 500.0))
    assert picks.status == "ok"
    assert picks.children


def test_scaffold_hop_skips_ineligible_candidates_before_counting_quota(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from strategy_planner.scaffold_hop import scaffold_hop_retrieve

    candidates = [
        SimpleNamespace(smiles=smiles, seed_id=None, dock=None, scaffold=None)
        for smiles in ("CCO", "CCN", "CCC")
    ]
    monkeypatch.setattr(
        "workflow_controller.plateau_reseed.build_plateau_reseed_picks",
        lambda **_: SimpleNamespace(all_picks=lambda: candidates),
    )
    picks = scaffold_hop_retrieve(
        run_dir=tmp_path, n_children=2,
        rejection_reason=lambda smiles: "reference_member" if smiles == "CCO" else None,
    )
    assert [child.smiles for child in picks.children] == ["CCN", "CCC"]
    assert [parent.smiles for parent in picks.parents] == ["CCO", "CCN"]
    assert picks.arguments["rejected"] == {"reference_member": 1}


def test_scaffold_hop_import_path_resolves():
    """scaffold_hop must import build_plateau_reseed_picks from plateau_reseed."""
    import inspect

    from strategy_planner import scaffold_hop

    src = inspect.getsource(scaffold_hop.scaffold_hop_retrieve)
    assert "workflow_controller.plateau_reseed" in src
    assert "build_plateau_reseed_picks" in src


def test_brics_replace_soft_empty_on_tiny_parents():
    from strategy_planner.brics_replace import brics_replace

    picks = brics_replace(parent_smiles=["CCO", "CCN"], n_children=5)
    assert picks.status in {"ok", "empty", "failed"}


def test_execute_tool_budgets_enum():
    from strategy_planner.tool_executor import execute_tool_budgets

    budgets = [
        ToolBudget(name="enum_edits", n=5, enabled=True, args={"grow_enabled": True, "shrink_enabled": True}),
    ]
    # Simple aromatic with F for shrink path possibility.
    parent = "Fc1ccccc1"
    result = execute_tool_budgets(
        budgets,
        elite_smiles=[parent],
        elite_scores={parent: -13.5},
        chemistry_limits={"max_mw": 500, "max_heavy_atoms": 36, "max_rotatable_bonds": 8, "min_mw": 0},
        planner_settings={"enum_edits_enabled": True, "enum_grow_enabled": True, "enum_shrink_enabled": True},
    )
    assert "enum_edits" in result.artifacts
    assert result.tool_calls


def test_execute_tool_budgets_champion_beats_chain_chemprop():
    """Archive dock champion must win enum quota over hotter ChemProp chain scores."""
    from strategy_planner.tool_executor import execute_tool_budgets

    peak = (
        "Cc1cc(-c2cc(F)cc(CO)c2)cc([C@@H]2C[C@H]2[C@]2(C)CC(=O)N(C)C(N)=N2)c1"
    )
    # Fluoro-sulfonamide-like simple aromatic that grows well + looks "better" via ChemProp.
    chain_hot = "Fc1ccccc1"
    budgets = [
        ToolBudget(
            name="enum_edits",
            n=16,
            enabled=True,
            args={"grow_enabled": True, "shrink_enabled": True},
        ),
    ]
    result = execute_tool_budgets(
        budgets,
        elite_smiles=[peak, chain_hot],
        elite_scores={peak: -9.36},
        chain_parents=[chain_hot],
        chain_scores={chain_hot: -10.18},
        champion_smiles=peak,
        chemistry_limits={
            "max_mw": 2000,
            "max_heavy_atoms": 150,
            "max_rotatable_bonds": 50,
            "min_mw": 0,
        },
        planner_settings={
            "enum_edits_enabled": True,
            "enum_grow_enabled": True,
            "enum_shrink_enabled": True,
            "enum_champion_grow_slots": 8,
        },
    )
    art = result.artifacts["enum_edits"]
    assert art.get("status") == "ok"
    champs = art.get("arguments", {}).get("champion_parents") or []
    assert peak in champs
    # Without champion_smiles, leader_smiles_from_elites would pick chain_hot (−10.18).
    kids = art.get("children") or []
    assert any(c.get("parent") == peak for c in kids)
    assert int(art.get("arguments", {}).get("n_champion_grow_picked") or 0) >= 1


def test_execute_tool_budgets_ignores_chain_chemprop_scores_for_leader():
    """ChemProp chain_scores must not become the enum champion via score merge."""
    from strategy_planner.tool_executor import execute_tool_budgets

    peak = (
        "Cc1cc(-c2cc(F)cc(CO)c2)cc([C@@H]2C[C@H]2[C@]2(C)CC(=O)N(C)C(N)=N2)c1"
    )
    chain_hot = "Fc1ccccc1"
    budgets = [
        ToolBudget(
            name="enum_edits",
            n=12,
            enabled=True,
            args={"grow_enabled": True, "shrink_enabled": True},
        ),
    ]
    # No explicit champion_smiles: fallback leader must use live docks only.
    result = execute_tool_budgets(
        budgets,
        elite_smiles=[peak],
        elite_scores={peak: -9.36},
        chain_parents=[chain_hot],
        chain_scores={chain_hot: -11.5},
        chemistry_limits={
            "max_mw": 2000,
            "max_heavy_atoms": 150,
            "max_rotatable_bonds": 50,
            "min_mw": 0,
        },
        planner_settings={
            "enum_edits_enabled": True,
            "enum_grow_enabled": True,
            "enum_shrink_enabled": True,
            "enum_champion_grow_slots": 6,
        },
    )
    art = result.artifacts["enum_edits"]
    champs = art.get("arguments", {}).get("champion_parents") or []
    assert champs and peak in champs
    assert chain_hot not in champs


def test_soft_llm_parses_tool_budgets():
    from strategy_planner.soft_llm import parse_soft_knob_decision

    text = """{
      "stance": "balanced",
      "focus_lineage_ids": [],
      "avoid_lineage_ids": [],
      "tool_budgets": [{"name": "enum_edits", "n": 12, "enabled": true, "args": {}}],
      "rationale_short": "raise enum"
    }"""
    decision, reasons = parse_soft_knob_decision(text)
    assert decision is not None, reasons
    assert decision.tool_budgets
    assert decision.tool_budgets[0].name == "enum_edits"
    assert decision.tool_budgets[0].n == 12


def test_diverse_enum_parents_skips_leader():
    from strategy_planner.diverse_parents import diverse_enum_parents

    # Two distinct simple scaffolds if RDKit Murcko differs.
    a = "c1ccccc1"  # benzene
    b = "c1ccncc1"  # pyridine
    out = diverse_enum_parents(
        elite_smiles=[a, b],
        elite_scores={a: -14.0, b: -13.6},
        leader_smiles=a,
        dock_ceiling=-13.5,
    )
    assert a not in out
    assert b in out or out == []  # empty if fingerprint/scaffold fails in env
