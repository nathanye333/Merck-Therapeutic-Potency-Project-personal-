"""F2 docking: soft-far plateau → diversify; RSI scales selection novelty."""

from __future__ import annotations

from docking_selection.selector import SelectionConfig
from strategy_planner.schemas import PlannerRequest
from strategy_planner.strategist import (
    decide_strategy,
    far_from_soft_threshold,
    should_deep_exploit,
)
from workflow_controller.controller import _rsi_scaled_selection_config


def _dock_req(**overrides) -> PlannerRequest:
    payload = {
        "round_id": "r20",
        "round_index": 19,
        "human_objective": {
            "target": "F2",
            "goal": "lower dockstring score",
            "soft_threshold": -15.0,
        },
        "budgets": {
            "max_propose": 50,
            "max_dock_k": 15,
            "max_rounds": 100,
            "rounds_remaining": 80,
        },
        "elite_pool": [
            {
                "seed_id": "champ",
                "smiles": "CC(=O)Oc1ccccc1C(=O)O",
                "dock": -13.2,
            }
        ],
        "digest": {
            "rounds_since_improvement": 8,
            "best_dock_so_far": -13.2,
            "avoid_smarts": [],
        },
        "objective": "strong_diverse_lineages",
        "escape_phase_a_margin": 1.0,
        "plateau_deepen_max_rsi": 8,
        "champion_stall_escape_rsi": 8,
        "campaign_mode_enabled": False,
        "lineage_summary": {
            "n_lineages_le_12_5": 2,
            "leader_dock_fraction": 0.4,
            "best_dock": -13.2,
            "lineages": [
                {
                    "murcko": "fortress",
                    "best_dock": -13.2,
                    "n_docked": 40,
                    "fraction_of_all_docks": 0.4,
                    "trend": "stalled",
                    "rounds_since_lineage_improve": 20,
                },
                {
                    "murcko": "other",
                    "best_dock": -12.6,
                    "n_docked": 10,
                    "fraction_of_all_docks": 0.1,
                    "trend": "flat",
                    "rounds_since_lineage_improve": 5,
                },
            ],
        },
    }
    payload.update(overrides)
    return PlannerRequest.model_validate(payload)


def test_far_from_soft_with_threshold_minus_15():
    req = _dock_req()
    assert far_from_soft_threshold(req) is True
    assert should_deep_exploit(req) is False


def test_docking_plateau_triggers_diversify_escape():
    req = _dock_req(digest={
        "rounds_since_improvement": 8,
        "best_dock_so_far": -13.2,
        "avoid_smarts": [],
    })
    decision = decide_strategy(req)
    assert decision.stance == "diversify"
    assert "pivot" in decision.rationale.lower() or "plateau escape" in decision.rationale.lower()
    assert decision.avoid_lineage_ids


def test_near_soft_still_allows_deep_exploit_gate():
    """best −13.0 vs soft −14 is NOT far (margin≥1) → Phase B gate can open."""
    req = _dock_req(
        human_objective={
            "target": "F2",
            "goal": "lower dockstring score",
            "soft_threshold": -14.0,
        },
        digest={
            "rounds_since_improvement": 40,
            "best_dock_so_far": -13.0,
            "avoid_smarts": [],
        },
        lineage_summary={
            "n_lineages_le_12_5": 3,
            "leader_dock_fraction": 0.05,
            "best_dock": -13.0,
            "lineages": [
                {
                    "murcko": "champ",
                    "best_dock": -13.0,
                    "n_docked": 8,
                    "fraction_of_all_docks": 0.05,
                    "trend": "stalled",
                    "rounds_since_lineage_improve": 20,
                },
                {
                    "murcko": "runner",
                    "best_dock": -12.8,
                    "n_docked": 6,
                    "fraction_of_all_docks": 0.04,
                    "trend": "flat",
                    "rounds_since_lineage_improve": 10,
                },
                {
                    "murcko": "third",
                    "best_dock": -12.6,
                    "n_docked": 5,
                    "fraction_of_all_docks": 0.03,
                    "trend": "stalled",
                    "rounds_since_lineage_improve": 15,
                },
            ],
        },
    )
    assert far_from_soft_threshold(req) is False
    assert should_deep_exploit(req) is True


def test_rsi_scales_novelty_weight_up():
    base = SelectionConfig(w_potency=0.40, w_diversity=0.35, w_novelty=0.25)
    settings = {
        "novelty_rsi_start": 3,
        "novelty_rsi_full": 12,
        "novelty_rsi_max_weight": 0.40,
    }
    low, info_low = _rsi_scaled_selection_config(base, rsi=2, settings=settings)
    assert info_low["scaled"] is False
    assert low.w_novelty == 0.25

    high, info_high = _rsi_scaled_selection_config(base, rsi=12, settings=settings)
    assert info_high["scaled"] is True
    assert high.w_novelty > base.w_novelty
    assert high.w_novelty <= 0.40 + 1e-9
    assert high.w_potency < base.w_potency
    assert high.w_potency + high.w_diversity > 0
