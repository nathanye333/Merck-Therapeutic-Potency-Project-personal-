"""Near soft_threshold plateau campaign: grow_me dock bump + exploit stance."""

from __future__ import annotations

from strategy_planner.schemas import PlannerRequest
from strategy_planner.strategist import (
    decide_strategy,
    is_near_threshold_campaign,
    near_threshold_campaign_from_request,
)
from workflow_controller.controller import _effective_enum_grow_me_slots


def test_is_near_threshold_campaign_band():
    assert is_near_threshold_campaign(
        best_dock=-13.9,
        soft_threshold=-14.0,
        rounds_since_improvement=5,
    )
    assert is_near_threshold_campaign(
        best_dock=-13.5,
        soft_threshold=-14.0,
        rounds_since_improvement=2,
    )
    # Already at/under threshold → not campaign
    assert not is_near_threshold_campaign(
        best_dock=-14.0,
        soft_threshold=-14.0,
        rounds_since_improvement=5,
    )
    # Too weak
    assert not is_near_threshold_campaign(
        best_dock=-13.4,
        soft_threshold=-14.0,
        rounds_since_improvement=5,
    )
    # Not plateaued
    assert not is_near_threshold_campaign(
        best_dock=-13.9,
        soft_threshold=-14.0,
        rounds_since_improvement=1,
    )


def _request(*, best: float, rsi: int, murcko: str = "murcko_a") -> PlannerRequest:
    return PlannerRequest.model_validate({
        "round_id": "r10",
        "round_index": 10,
        "human_objective": {
            "target": "F2",
            "goal": "lower dockstring score",
            "soft_threshold": -14.0,
        },
        "budgets": {
            "max_propose": 50,
            "max_dock_k": 16,
            "max_rounds": 100,
            "rounds_remaining": 90,
        },
        "digest": {
            "rounds_since_improvement": rsi,
            "best_dock_so_far": best,
            "avoid_smarts": [],
        },
        "elite_pool": [
            {
                "seed_id": "e1",
                "smiles": "CCO",
                "dock": best,
                "scaffold_id": murcko,
            }
        ],
        "lineage_summary": {
            "n_lineages_le_12_5": 4,
            "leader_dock_fraction": 0.3,
            "lineages": [
                {
                    "murcko": murcko,
                    "best_dock": best,
                    "trend": "stalled",
                    "rounds_since_lineage_improve": 5,
                    "fraction_of_all_docks": 0.2,
                }
            ],
        },
        "objective": "strong_diverse_lineages",
    })


def test_decide_strategy_campaign_exploits_near_miss():
    req = _request(best=-13.9, rsi=4)
    assert near_threshold_campaign_from_request(req)
    decision = decide_strategy(req)
    assert decision.stance == "exploit_lineage"
    assert "campaign" in decision.rationale.lower() or "Near-threshold" in decision.rationale
    assert decision.focus_lineage_ids


def test_decide_strategy_campaign_disabled_escapes_near_miss():
    """campaign_mode_enabled=false → diversify away from ≤−13.7 leaders."""
    req = _request(best=-13.9, rsi=4).model_copy(
        update={"campaign_mode_enabled": False}
    )
    assert near_threshold_campaign_from_request(req)
    decision = decide_strategy(req)
    assert decision.stance == "diversify"
    assert "escape" in decision.rationale.lower()
    assert "murcko_a" in decision.avoid_lineage_ids
    assert decision.knob_deltas is not None
    assert decision.knob_deltas.max_locals_on_leader_scaffold == 0


def test_effective_enum_grow_me_slots_bumps_on_campaign():
    settings = {
        "enum_grow_me_dock_slots": 16,
        "campaign_mode_enabled": True,
        "campaign_enum_grow_me_dock_slots": 24,
        "soft_threshold": -14.0,
        "campaign_best_offset": 0.5,
        "campaign_min_rsi": 2,
    }
    slots, info = _effective_enum_grow_me_slots(
        settings, best_dock=-13.9, rounds_since_improvement=5
    )
    assert info["active"] is True
    assert slots == 24

    slots2, info2 = _effective_enum_grow_me_slots(
        settings, best_dock=-13.9, rounds_since_improvement=0
    )
    assert info2["active"] is False
    assert slots2 == 16

    slots3, info3 = _effective_enum_grow_me_slots(
        {**settings, "campaign_mode_enabled": False},
        best_dock=-13.9,
        rounds_since_improvement=5,
    )
    assert info3["active"] is False
    assert slots3 == 16

    # f2_qed_pen must not inherit the LE near-threshold grow_me budget bump.
    slots4, info4 = _effective_enum_grow_me_slots(
        {
            **settings,
            "display_score": "f2_qed_pen",
            "soft_threshold": -11.5,
            "campaign_best_offset": 1.5,
            "campaign_enum_grow_me_dock_slots": 32,
            "enum_grow_me_dock_slots": 4,
        },
        best_dock=-10.35,
        rounds_since_improvement=5,
    )
    assert info4["active"] is False
    assert slots4 == 4
    assert "f2_qed_pen" in str(info4.get("reason") or "")
