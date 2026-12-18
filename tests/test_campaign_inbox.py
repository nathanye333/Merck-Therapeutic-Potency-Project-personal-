"""Campaign inbox merge + agent gauge helpers."""

from __future__ import annotations

from strategy_planner.campaign_inbox import (
    CampaignInbox,
    CampaignInjectElite,
    apply_inbox_to_request,
    load_campaign_inbox,
    merge_inbox_into_decision,
    write_campaign_inbox,
)
from strategy_planner.schemas import EliteMolecule, PlannerRequest
from strategy_planner.strategist import KnobDeltas, StrategyDecision, decide_strategy


def _request() -> PlannerRequest:
    return PlannerRequest.model_validate(
        {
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
                "rounds_since_improvement": 12,
                "best_dock_so_far": -13.9,
                "avoid_smarts": [],
            },
            "elite_pool": [
                {
                    "seed_id": "e1",
                    "smiles": "CCO",
                    "dock": -13.9,
                    "scaffold_id": "murcko_a",
                }
            ],
            "lineage_summary": {
                "n_lineages_le_12_5": 4,
                "leader_dock_fraction": 0.3,
                "lineages": [
                    {
                        "murcko": "murcko_a",
                        "best_dock": -13.9,
                        "trend": "stalled",
                        "rounds_since_lineage_improve": 8,
                        "fraction_of_all_docks": 0.35,
                    }
                ],
            },
            "objective": "strong_diverse_lineages",
            "campaign_mode_enabled": False,
        }
    )


def test_merge_inbox_forces_diversify_and_avoid(tmp_path):
    decision = decide_strategy(_request())
    inbox = CampaignInbox(
        status="running",
        stance="diversify",
        avoid_lineage_ids=["murcko_a", "murcko_b"],
        knob_deltas=KnobDeltas(max_locals_on_leader_scaffold=0),
        rationale="agent escape",
    )
    merged = merge_inbox_into_decision(decision, inbox)
    assert merged.stance == "diversify"
    assert "murcko_a" in merged.avoid_lineage_ids
    assert merged.knob_deltas is not None
    assert merged.knob_deltas.max_locals_on_leader_scaffold == 0
    assert "campaign_inbox" in merged.source
    assert "agent escape" in merged.rationale


def test_apply_inbox_injects_elites():
    req = _request()
    inbox = CampaignInbox(
        status="hit",
        inject_elites=[
            CampaignInjectElite(smiles="CCN", dock=-14.0, seed_id="hit1"),
            CampaignInjectElite(smiles="CCO", dock=-13.9),  # dup of existing
        ],
    )
    out = apply_inbox_to_request(req, inbox)
    smiles = {e.smiles for e in out.elite_pool}
    assert "CCN" in smiles
    assert "CCO" in smiles
    assert sum(1 for e in out.elite_pool if e.smiles == "CCO") == 1
    assert any(e.smiles == "CCN" for e in out.backtrack_pool)


def test_write_load_inbox_roundtrip(tmp_path):
    inbox = CampaignInbox(
        status="running",
        stance="diversify",
        avoid_lineage_ids=["m1"],
        gauges={"rsi": 12},
    )
    path = write_campaign_inbox(tmp_path, inbox)
    assert path.name == "campaign_inbox.json"
    loaded = load_campaign_inbox(tmp_path)
    assert loaded is not None
    assert loaded.stance == "diversify"
    assert loaded.gauges["rsi"] == 12


def test_run_strategist_merges_inbox():
    from strategy_planner.planner import run_planner
    from strategy_planner.strategist import run_strategist

    req = _request()
    # Minimal empty plan via use_llm=False path
    response = run_planner(req, use_llm=False)
    inbox = CampaignInbox(
        status="running",
        stance="diversify",
        avoid_lineage_ids=["murcko_a"],
        knob_deltas=KnobDeltas(max_locals_on_leader_scaffold=0),
        rationale="side-car",
        inject_elites=[CampaignInjectElite(smiles="c1ccccc1", dock=-13.5)],
    )
    tuned_req, tuned_resp, decision = run_strategist(
        req, response, campaign_inbox=inbox
    )
    assert decision.stance == "diversify"
    assert "murcko_a" in decision.avoid_lineage_ids
    assert any(e.smiles == "c1ccccc1" for e in tuned_req.elite_pool)
    assert tuned_req.max_locals_on_leader_scaffold == 0
    meta = (tuned_resp.meta or {}).get("strategy_decision") or {}
    assert meta.get("stance") == "diversify"
