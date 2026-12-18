"""Edit-outcome trends, Designer prompt templates, Critic interval/sticky."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from experiment_memory.edit_trends import (
    compute_edit_trends,
    outcomes_from_analysis_ranking,
    sim_bucket,
    slice_key,
    update_edit_trends_for_round,
)
from experiment_memory.intervention_outcomes import (
    close_open_interventions,
    goal_kpis,
    load_interventions,
    open_intervention,
)
from experiment_memory.trend_critic_packet import (
    build_trend_critic_packet,
    should_run_trend_critic,
)
from strategy_planner.schemas import (
    ModeCounts,
    NoveltyPolicy,
    PlannerRequest,
    PlannerResponse,
    RoundSpec,
    WorkerPacket,
)
from strategy_planner.strategist import (
    apply_designer_prompt_templates,
    decide_strategy,
)
from workflow_controller.planner_feedback import _sticky_source_round


Q_3OME = "COc1cccc(Nc2ncnc3ccccc23)c1"
Q_CLOSE = "COc1ccc(Nc2ncnc3ccccc23)cc1"


def test_sim_bucket_and_slice_key():
    assert sim_bucket(0.7) == "high"
    assert sim_bucket(0.5) == "mid"
    assert sim_bucket(0.2) == "low"
    assert (
        slice_key(mode="local", same_murcko=True, bucket="high")
        == "local_same_murcko_high_sim"
    )
    assert slice_key(mode="explore", same_murcko=False, bucket="low") == "explore_or_reseed"


def test_compute_edit_trends_win_rates():
    outcomes = []
    for i in range(10):
        outcomes.append(
            {
                "round_id": 1 + (i % 3),
                "parent_improvement": 0.5 if i < 2 else -0.3,
                "improved": i < 2,
                "explore_hit": False,
                "slice": "local_same_murcko_high_sim",
                "murcko": "M1",
            }
        )
    trends = compute_edit_trends(outcomes, before_round=4, window=5)
    high = trends["slices"]["local_same_murcko_high_sim"]
    assert high["n"] == 10
    assert high["n_improved"] == 2
    assert high["win_rate"] == pytest.approx(0.2)


def test_outcomes_from_ranking_and_update(tmp_path):
    analysis = {
        "ranking": [
            {
                "candidate_id": "c1",
                "parent_id": "p1",
                "mode": "local",
                "score": -11.0,
                "parent_improvement": 0.4,
                "parent_similarity": 0.72,
                "smiles": Q_CLOSE,
                "parent_smiles": Q_3OME,
            },
            {
                "candidate_id": "c2",
                "mode": "explore",
                "score": -12.6,
                "parent_improvement": 1.0,
                "parent_similarity": 0.1,
                "smiles": Q_3OME,
                "parent_smiles": Q_CLOSE,
            },
        ],
        "elites": {"members": [{"candidate_id": "c2"}]},
    }
    rows = outcomes_from_analysis_ranking(analysis, round_id=2)
    assert len(rows) == 2
    assert rows[0]["sim_bucket"] == "high"
    assert rows[0]["same_murcko"] is True
    assert rows[0]["improved"] is True
    assert rows[1]["explore_hit"] is True

    trends = update_edit_trends_for_round(tmp_path, analysis, round_id=2)
    assert (tmp_path / "edit_outcomes.jsonl").is_file()
    assert (tmp_path / "round_002" / "edit_trends.json").is_file()
    assert trends["n_outcomes"] == 2


def _request_with_trends(trends) -> PlannerRequest:
    return PlannerRequest.model_validate(
        {
            "round_id": "r6",
            "round_index": 5,
            "human_objective": {
                "target": "F2",
                "goal": "lower dockstring score",
                "soft_threshold": -14.0,
            },
            "budgets": {
                "max_propose": 50,
                "max_dock_k": 8,
                "max_rounds": 20,
                "rounds_remaining": 14,
            },
            "elite_pool": [
                {"seed_id": "leader", "smiles": Q_3OME, "dock": -12.8},
            ],
            "digest": {"rounds_since_improvement": 0, "avoid_smarts": []},
            "objective": "strong_diverse_lineages",
            "lineage_summary": {
                "n_lineages_le_12_5": 1,
                "leader_dock_fraction": 0.4,
                "best_dock": -12.8,
                "lineages": [
                    {
                        "murcko": "lead",
                        "best_dock": -12.8,
                        "trend": "flat",
                        "fraction_of_all_docks": 0.4,
                    }
                ],
            },
            "edit_trends": trends,
        }
    )


def test_designer_prompt_widen_on_low_high_sim_win_rate():
    trends = {
        "window": 5,
        "n_outcomes": 12,
        "slices": {
            "local_same_murcko_high_sim": {
                "n": 10,
                "n_improved": 0,
                "win_rate": 0.0,
                "mean_delta": -0.2,
                "n_explore_hit": 0,
            },
            "local_same_murcko_mid_sim": {
                "n": 2,
                "n_improved": 1,
                "win_rate": 0.5,
                "mean_delta": 0.1,
                "n_explore_hit": 0,
            },
        },
        "by_murcko": [],
    }
    request = _request_with_trends(trends)
    workers = []
    for i in range(7):
        workers.append(
            WorkerPacket(
                worker_id=f"W{i+1:02d}",
                seed_id="leader",
                smiles=Q_3OME,
                mode="local",
                dock=-12.8,
                instruction="Small local edits.",
                keep_smarts=[],
                avoid_smarts=[],
                n_propose=5,
                sim_to_parent=(0.4, 0.7),
            )
        )
    for i in range(3):
        workers.append(
            WorkerPacket(
                worker_id=f"W{i+8:02d}",
                seed_id=None,
                smiles=None,
                mode="explore",
                instruction="Broader F2 chemotypes.",
                keep_smarts=[],
                avoid_smarts=[],
                n_propose=5,
            )
        )
    response = PlannerResponse(
        round_id="r6",
        stop=False,
        round_spec=RoundSpec(
            n_propose=50,
            mix=ModeCounts(local=7, diverse=0, explore=3),
            dock_k=8,
            novelty=NoveltyPolicy(),
            local_sim_to_parent=(0.4, 0.7),
        ),
        workers=workers,
        rationale_short="test",
        meta={},
    )
    from strategy_planner.strategist import StrategyDecision

    decision = StrategyDecision(stance="diversify", rationale="test")
    out = apply_designer_prompt_templates(request, response, decision)
    local = next(w for w in out.workers if w.mode == "local")
    explore = next(w for w in out.workers if w.mode == "explore")
    assert "Widen edits" in (local.instruction or "")
    assert local.sim_to_parent == (0.35, 0.55)
    assert "scaffold jump" in (explore.instruction or "").lower()
    assert out.round_spec.local_sim_to_parent == (0.35, 0.55)


def test_strategist_diversify_from_failed_high_sim():
    trends = {
        "window": 5,
        "n_outcomes": 10,
        "slices": {
            "local_same_murcko_high_sim": {
                "n": 10,
                "n_improved": 0,
                "win_rate": 0.0,
                "mean_delta": -0.3,
                "n_explore_hit": 0,
            }
        },
        "by_murcko": [],
    }
    request = _request_with_trends(trends)
    decision = decide_strategy(request)
    assert decision.stance == "diversify"
    assert "high-sim" in decision.rationale.lower()


def test_critic_interval_gate():
    assert should_run_trend_critic(5, 5) is True
    assert should_run_trend_critic(10, 5) is True
    assert should_run_trend_critic(1, 5) is False
    assert should_run_trend_critic(6, 5) is False
    assert should_run_trend_critic(3, None) is True  # legacy every round


def test_sticky_source_round():
    assert _sticky_source_round(6, 5) == 5
    assert _sticky_source_round(9, 5) == 5
    assert _sticky_source_round(11, 5) == 10
    assert _sticky_source_round(4, 5) == 3  # no interval yet


def test_intervention_open_close(tmp_path):
    open_intervention(
        tmp_path,
        round_id=5,
        source="strategy_decision",
        stance="diversify",
        kpis={"n_lineages_le_12_5": 1, "best_dock": -12.0, "high_sim_win_rate": 0.0},
    )
    # Same-round close must leave the open row (resume-stable).
    assert close_open_interventions(
        tmp_path,
        closed_round=5,
        kpis={"n_lineages_le_12_5": 1, "best_dock": -12.0},
    ) == []
    closed = close_open_interventions(
        tmp_path,
        closed_round=10,
        kpis={"n_lineages_le_12_5": 3, "best_dock": -12.8, "high_sim_win_rate": 0.2},
    )
    assert len(closed) == 1
    assert closed[0]["outcome"] == "improved"
    assert closed[0]["status"] == "closed"
    rows = load_interventions(tmp_path)
    assert all(r["status"] == "closed" for r in rows)
    # Idempotent open while still open.
    again = open_intervention(
        tmp_path, round_id=10, source="trend_critic", kpis={}
    )
    dup = open_intervention(
        tmp_path, round_id=10, source="trend_critic", kpis={}
    )
    assert again == dup
    assert sum(1 for r in load_interventions(tmp_path) if r.get("status") == "open") == 1


def test_trend_packet_includes_goal_kpis(tmp_path):
    (tmp_path / "round_005").mkdir()
    (tmp_path / "round_005" / "lineage_summary.json").write_text(
        json.dumps(
            {
                "n_lineages_le_12_5": 2,
                "n_lineages_le_13": 0,
                "leader_dock_fraction": 0.5,
                "best_dock": -12.6,
                "n_lineages": 4,
            }
        ),
        encoding="utf-8",
    )
    packet = build_trend_critic_packet(
        tmp_path,
        round_id=5,
        objective="strong_diverse_lineages",
    )
    assert packet["goal_kpis"]["n_lineages_le_12_5"] == 2
    assert "goal_alignment" in packet["instructions"]
    assert packet["evidence_id"] == "context:trend_packet"


def test_goal_kpis_helper():
    kpis = goal_kpis(
        {"n_lineages_le_12_5": 1, "best_dock": -12.5, "leader_dock_fraction": 0.6},
        {
            "slices": {
                "local_same_murcko_high_sim": {"win_rate": 0.1, "n": 10},
                "explore_or_reseed": {"n": 5, "n_explore_hit": 1},
            }
        },
    )
    assert kpis["explore_hit_rate"] == pytest.approx(0.2)
    assert kpis["high_sim_win_rate"] == 0.1


def test_config_has_critic_interval():
    root = Path(__file__).resolve().parents[1]
    for name in ("team-planner-critic.json", "team-planner-critic.example.json"):
        data = json.loads((root / "configs" / name).read_text(encoding="utf-8"))
        assert data["evaluation"]["critic_interval"] == 5
        assert data["evaluation"]["critic"]["reasoning_effort"] == "medium"
        assert data["evaluation"]["investigation"]["auditor"]["reasoning_effort"] == "low"


def _local_campaign_config(root, name):
    path = root / "configs" / name
    if not path.is_file():
        pytest.skip(f"Git-ignored campaign input is not available: {path.name}")
    return json.loads(path.read_text())


def test_critic_reseed_similarity():
    root = Path(__file__).resolve().parents[1]
    critic = json.loads((root / "configs" / "team-planner-critic.json").read_text())
    assert critic["planner"]["plateau_reseed_max_similarity"] == pytest.approx(0.30)
    assert critic["planner"]["crossover_on_plateau_only"] is False


def test_escape_chemistry_reseed_similarity():
    root = Path(__file__).resolve().parents[1]
    escape = _local_campaign_config(root, "team-escape-chemistry.json")
    assert escape["planner"]["plateau_reseed_max_similarity"] == pytest.approx(0.30)
    assert escape["planner"]["crossover_on_plateau_only"] is False
    assert escape["selection"]["mode_allocation"] == {"local": 0.4, "explore": 0.6}
    assert escape["limits"]["max_mw"] == 500
    assert escape["limits"]["max_heavy_atoms"] == 36
    # __main__ validation accepts 0.30 (same gate as load_config).
    sim = escape["planner"]["plateau_reseed_max_similarity"]
    assert type(sim) in {int, float} and 0 <= float(sim) <= 1


def test_beat_vina_hard_config_objective_prompt():
    root = Path(__file__).resolve().parents[1]
    cfg = _local_campaign_config(root, "team-beat-vina-hard.json")
    prompt = cfg["planner"]["objective_prompt"]
    assert "Beat Vina hard" in prompt
    assert "druglikeness" in prompt.lower()
    assert cfg["planner"]["soft_threshold"] == pytest.approx(-14.5)
    assert cfg["limits"]["max_mw"] == 600
    assert cfg["limits"]["max_heavy_atoms"] == 42
    assert cfg["round"]["seeds_file"] == "seeds-beat-vina.json"


def test_beat_vina_shrink_config_phase2_prompt_and_limits():
    root = Path(__file__).resolve().parents[1]
    cfg = _local_campaign_config(root, "team-beat-vina-shrink.json")
    prompt = cfg["planner"]["objective_prompt"]
    assert "phase 2" in prompt.lower() or "raise-then-shrink" in prompt.lower()
    assert "shrink" in prompt.lower()
    assert "−14.5" in prompt or "-14.5" in prompt
    assert cfg["planner"]["soft_threshold"] == pytest.approx(-14.5)
    assert cfg["planner"]["max_rounds"] == 100
    assert cfg["limits"]["max_mw"] == 500
    assert cfg["limits"]["max_heavy_atoms"] == 36
    assert cfg["limits"]["max_rotatable_bonds"] == 8
    assert cfg["round"]["seeds_file"] == "seeds-beat-vina-shrink.json"
    assert cfg["round"]["run_id"] == "team_f2_beat_vina_shrink_v2"


def test_qed_lean_then_grow_configs():
    root = Path(__file__).resolve().parents[1]
    lean = _local_campaign_config(root, "team-beat-vina-qed-lean.json")
    grow = json.loads((root / "configs" / "team-beat-vina-qed-grow.json").read_text())
    lean_prompt = lean["planner"]["objective_prompt"].lower()
    grow_prompt = grow["planner"]["objective_prompt"].lower()
    assert "qed-lean" in lean_prompt or "phase 1 / qed" in lean_prompt
    assert lean["limits"]["max_mw"] == 400
    assert lean["limits"]["max_heavy_atoms"] == 30
    assert lean["limits"]["max_rotatable_bonds"] == 6
    assert lean["planner"]["soft_threshold"] == pytest.approx(-12.5)
    assert lean["round"]["seeds_file"] == "seeds-beat-vina-qed-lean.json"
    assert "grow phase" in grow_prompt or "phase 2 / grow" in grow_prompt
    assert grow["limits"]["max_mw"] == 500
    assert grow["limits"]["max_heavy_atoms"] == 36
    assert grow["planner"]["soft_threshold"] == pytest.approx(-14.0)
    assert grow["round"]["seeds_file"] == "seeds-beat-vina-qed-grow.json"
    assert grow["round"]["run_id"] == "team_f2_qed_grow_v1"
    assert grow["selection"]["max_per_scaffold"] == 1
    assert grow["planner"]["max_locals_on_leader_scaffold"] == 1
    lean_seeds = json.loads((root / "configs" / "seeds-beat-vina-qed-lean.json").read_text())
    assert len(lean_seeds["roles"]["elite"]) >= 4
    assert len(lean_seeds["roles"]["diverse"]) >= 2
    grow_seeds = json.loads((root / "configs" / "seeds-beat-vina-qed-grow.json").read_text())
    elites = grow_seeds["roles"]["elite"]
    divers = grow_seeds["roles"]["diverse"]
    assert len(elites) >= 6
    assert len(divers) >= 4
    scaffolds = {m["scaffold"] for m in elites + divers if m.get("scaffold")}
    assert len(scaffolds) == len(elites) + len(divers)


def test_qed_grow_widen_config():
    root = Path(__file__).resolve().parents[1]
    widen = _local_campaign_config(root, "team-beat-vina-qed-grow-widen.json")
    prompt = widen["planner"]["objective_prompt"].lower()
    assert "grow widen" in prompt or "phase 2 / grow" in prompt
    assert widen["round"]["run_id"] == "team_f2_qed_grow_widen_v1"
    assert widen["round"]["max_proposals"] == 200
    assert widen["round"]["docking_budget"] == 16
    assert widen["planner"]["crossover_n"] == 152
    assert widen["planner"]["n_workers"] == 16
    assert widen["planner"]["n_per_worker"] == 3
    assert widen["planner"]["n_workers"] * widen["planner"]["n_per_worker"] <= widen[
        "round"
    ]["max_proposals"]
    assert widen["selection"]["mode_allocation"]["explore"] >= 0.6
    seeds = json.loads(
        (root / "configs" / "seeds-beat-vina-qed-grow-widen.json").read_text()
    )
    elites = seeds["roles"]["elite"]
    divers = seeds["roles"]["diverse"]
    assert len(elites) >= 6
    assert len(divers) >= 4
    scaffolds = {m["scaffold"] for m in elites + divers if m.get("scaffold")}
    assert len(scaffolds) == len(elites) + len(divers)
