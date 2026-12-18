"""Scaffold-escape budget: Phase-A gate, meta force, wave, mix."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from meta_harness.offline_wave import validate_wave_spec
from meta_harness.patch import META_DECISIONS, parse_meta_response, validate_auto_patch
from strategy_planner.campaign_inbox import (
    CampaignInbox,
    apply_inbox_to_request,
    inbox_force_escape_rounds,
)
from strategy_planner.escape_budget import (
    ensure_min_explore_allocation,
    is_phase_a,
    load_force_rounds,
    resolve_escape_budget,
    soft_gate_active,
    write_force_rounds,
)
from strategy_planner.rules import (
    QED_PEN_ESCAPE_DEEP_MIX,
    DEEP_PLATEAU_MIX,
    plateau_mix_for,
)
from strategy_planner.schemas import (
    Budgets,
    Digest,
    EliteMolecule,
    HumanObjective,
    PlannerRequest,
)


def _qed_pen_request(
    *,
    rsi: int,
    best: float,
    soft: float = -12.5,
    n_le: int = 1,
    force: bool = False,
    n_workers: int = 10,
) -> PlannerRequest:
    return PlannerRequest(
        round_id="r5",
        round_index=5,
        human_objective=HumanObjective(
            target="F2",
            goal="lower dockstring score",
            soft_threshold=soft,
        ),
        budgets=Budgets(
            max_propose=50,
            max_dock_k=16,
            max_rounds=100,
            rounds_remaining=90,
        ),
        elite_pool=[
            EliteMolecule(seed_id="e1", smiles="CCO", dock=best),
        ],
        digest=Digest(rounds_since_improvement=rsi, best_dock_so_far=best),
        lineage_summary={"n_lineages_le_12_5": n_le},
        force_escape_budget=force,
        n_workers=n_workers,
        n_per_worker=5,
        objective_prompt="f = F2 + 10*(1-QED) soft_threshold",
    )


def test_phase_a_predicates():
    assert is_phase_a(best_score=-10.5, soft_threshold=-12.5, n_lineages_le_soft=1)
    assert is_phase_a(best_score=-11.0, soft_threshold=-12.5, n_lineages_le_soft=5)
    assert not is_phase_a(best_score=-12.4, soft_threshold=-12.5, n_lineages_le_soft=5)


def test_soft_gate_relative_to_frontier():
    # Early climb: best far from absolute soft → soft gate off.
    assert soft_gate_active(
        best_score=-9.7,
        soft_threshold=-12.5,
        relative_to_frontier=True,
        frontier_horizon=2.5,
    ) is False
    assert is_phase_a(
        best_score=-9.7,
        soft_threshold=-12.5,
        n_lineages_le_soft=0,
        relative_to_frontier=True,
        frontier_horizon=2.5,
    ) is False
    # Near absolute soft: gate engages; still phase_a until within margin.
    assert soft_gate_active(
        best_score=-10.5,
        soft_threshold=-12.5,
        relative_to_frontier=True,
        frontier_horizon=2.5,
    ) is True
    assert is_phase_a(
        best_score=-10.5,
        soft_threshold=-12.5,
        n_lineages_le_soft=5,
        relative_to_frontier=True,
        frontier_horizon=2.5,
    ) is True
    assert is_phase_a(
        best_score=-12.4,
        soft_threshold=-12.5,
        n_lineages_le_soft=5,
        relative_to_frontier=True,
        frontier_horizon=2.5,
    ) is False


def test_resolve_escape_relative_frontier_skips_early_phase_a():
    settings = {
        "escape_budget_enabled": True,
        "soft_threshold": -12.5,
        "escape_soft_relative_to_frontier": True,
        "escape_frontier_horizon": 2.5,
    }
    early = resolve_escape_budget(
        settings, best_score=-9.7, soft_threshold=-12.5, n_lineages_le_soft=0
    )
    assert early.active is False
    near = resolve_escape_budget(
        settings, best_score=-10.5, soft_threshold=-12.5, n_lineages_le_soft=5
    )
    assert near.active and near.reason == "phase_a"


def test_resolve_escape_phase_a_and_force():
    settings = {"escape_budget_enabled": True, "soft_threshold": -12.5}
    auto = resolve_escape_budget(
        settings, best_score=-10.6, soft_threshold=-12.5, n_lineages_le_soft=1
    )
    assert auto.active and auto.reason == "phase_a"
    # Default escape keeps an explore quality gate (not open floodgates).
    assert auto.mode_quality_top_fraction is not None
    assert auto.mode_quality_top_fraction.get("explore", 0) > 0

    forced = resolve_escape_budget(
        settings,
        best_score=-12.4,
        soft_threshold=-12.5,
        n_lineages_le_soft=5,
        force_rounds=5,
    )
    assert forced.active and forced.reason == "meta_force"
    assert forced.force_rounds_remaining == 5

    inbox = resolve_escape_budget(
        settings,
        best_score=-12.4,
        soft_threshold=-12.5,
        n_lineages_le_soft=5,
        inbox_force_rounds=3,
    )
    assert inbox.active and inbox.reason == "inbox_force"


def test_ensure_min_explore_allocation():
    alloc = ensure_min_explore_allocation(
        {"local": 0.9, "explore": 0.1},
        total_slots=10,
        min_explore_slots=4,
    )
    assert alloc["explore"] >= 0.4


def test_force_rounds_state_roundtrip(tmp_path: Path):
    write_force_rounds(tmp_path, 4)
    assert load_force_rounds(tmp_path) == 4
    write_force_rounds(tmp_path, 0)
    assert load_force_rounds(tmp_path) == 0


def test_qed_pen_deep_plateau_mix_escape_vs_exploit():
    phase_a = _qed_pen_request(rsi=6, best=-10.6, n_le=1)
    mix_a = plateau_mix_for(phase_a)
    # Escape-heavy: explore should dominate vs default deep grind.
    assert mix_a.explore >= mix_a.local

    phase_b = _qed_pen_request(rsi=6, best=-12.4, n_le=5)
    mix_b = plateau_mix_for(phase_b)
    assert mix_b.local >= mix_b.explore

    forced = _qed_pen_request(rsi=6, best=-12.4, n_le=5, force=True)
    mix_f = plateau_mix_for(forced)
    assert mix_f.explore >= mix_f.local


def test_inbox_force_escape_rounds():
    inbox = CampaignInbox(
        status="running",
        force_escape_rounds=7,
        rationale="hop",
    )
    assert inbox_force_escape_rounds(inbox) == 7
    flag_only = CampaignInbox(status="running", force_escape_budget=True)
    assert inbox_force_escape_rounds(flag_only) == 5


def test_inbox_sets_force_escape_on_request():
    req = _qed_pen_request(rsi=2, best=-12.3, n_le=4, force=False)
    assert req.force_escape_budget is False
    inbox = CampaignInbox(status="running", force_escape_rounds=3)
    out = apply_inbox_to_request(req, inbox)
    assert out.force_escape_budget is True


def test_meta_escape_decision_in_set():
    assert "escape" in META_DECISIONS


def test_parse_meta_escape_forces_rounds():
    parsed = parse_meta_response(
        {
            "decision": "escape",
            "rationale": "need hop",
            "auto_patch": {},
        },
        default_decision="restart",
    )
    assert parsed["decision"] == "escape"
    planner = parsed["auto_patch"]["planner"]
    assert planner["escape_budget_enabled"] is True
    assert planner["force_escape_rounds"] == 5


def test_parse_meta_escape_with_wave():
    smiles = "Cc1cc(C2=NC3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1"
    parsed = parse_meta_response(
        {
            "decision": "escape",
            "rationale": "hop",
            "auto_patch": {"planner": {"force_escape_rounds": 3}},
            "wave": {
                "recipe": "qed_pen_scaffold_escape",
                "dock_budget": 16,
                "parents": [{"smiles": smiles, "tag": "escape"}],
            },
        }
    )
    assert parsed["wave"]["recipe"] == "qed_pen_scaffold_escape"
    assert parsed["auto_patch"]["planner"]["force_escape_rounds"] == 3


def test_scaffold_escape_wave_rejects_leader_tag():
    smiles = "Cc1cc(C2=NC3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1"
    with pytest.raises(ValueError, match="leader"):
        validate_wave_spec(
            {
                "recipe": "qed_pen_scaffold_escape",
                "dock_budget": 16,
                "parents": [{"smiles": smiles, "tag": "leader"}],
            }
        )


def test_scaffold_escape_wave_ok_distant():
    smiles = "Cc1cc(C2=NC3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1"
    wave = validate_wave_spec(
        {
            "recipe": "qed_pen_scaffold_escape",
            "dock_budget": 16,
            "parents": [{"smiles": smiles, "tag": "escape"}],
        }
    )
    assert wave["score_metric"] == "f2_qed_pen"


def test_validate_escape_auto_patch_bool():
    patch = validate_auto_patch(
        {"planner": {"escape_budget_enabled": True, "force_escape_rounds": 5}}
    )
    assert patch["planner"]["escape_budget_enabled"] is True
    assert patch["planner"]["force_escape_rounds"] == 5


def test_constants_differ():
    assert QED_PEN_ESCAPE_DEEP_MIX.explore > DEEP_PLATEAU_MIX.explore
