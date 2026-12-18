"""MCTS policy: off = no-op; on = UCB elite seats + tool prefer_parents."""

from __future__ import annotations

import json

from strategy_planner.mcts_policy import (
    POLICY_ESCAPE,
    POLICY_GRIND,
    POLICY_RESEED,
    apply_mcts_policy,
    arm_key,
    credit_previous_round,
    dock_reward,
    load_mcts_state,
    macro_gate_rsi,
    mcts_enabled,
    policy_arm_key,
    resolve_escape_episode,
    save_mcts_state,
)
from strategy_planner.schemas import (
    Budgets,
    Digest,
    EliteMolecule,
    HumanObjective,
    ModeCounts,
    NoveltyPolicy,
    PlannerRequest,
    PlannerResponse,
    RoundSpec,
    Scorecard,
    WorkerPacket,
)


def _req_resp(
    *,
    elites: list[EliteMolecule] | None = None,
    n_local: int = 2,
    budgets: list[dict] | None = None,
    round_index: int = 1,
):
    elite_pool = elites or [
        EliteMolecule(seed_id="e1", smiles="CCO", dock=-11.0),
        EliteMolecule(seed_id="e2", smiles="CCN", dock=-12.5),
        EliteMolecule(seed_id="e3", smiles="CCC", dock=-10.0),
    ]
    workers = [
        WorkerPacket(
            worker_id=f"w{i}",
            seed_id="old",
            smiles="OOOO",
            mode="local",
            instruction="x",
            n_propose=2,
            sim_to_parent=(0.4, 0.7),
        )
        for i in range(n_local)
    ]
    req = PlannerRequest(
        round_id=f"r{round_index}",
        round_index=round_index,
        budgets=Budgets(
            max_propose=50, max_dock_k=50, max_rounds=100, rounds_remaining=99
        ),
        human_objective=HumanObjective(target="F2", soft_threshold=-12.5),
        elite_pool=elite_pool,
        n_workers=max(2, n_local),
        n_per_worker=2,
        mcts_enabled=True,
        mcts_explore_reserve_frac=0.25,
    )
    resp = PlannerResponse(
        round_id=f"r{round_index}",
        stop=False,
        workers=workers,
        round_spec=RoundSpec(
            n_propose=2 * n_local,
            mix=ModeCounts(local=n_local, diverse=0, explore=0),
            dock_k=2 * n_local,
            novelty=NoveltyPolicy(),
        ),
        meta={
            "strategy_decision": {
                "tool_budgets": budgets
                or [
                    {
                        "name": "enum_edits",
                        "n": 8,
                        "enabled": True,
                        "args": {},
                    },
                    {
                        "name": "aza_scan",
                        "n": 4,
                        "enabled": True,
                        "args": {},
                    },
                ]
            }
        },
    )
    return req, resp


def test_mcts_disabled_is_noop():
    assert mcts_enabled({}) is False
    assert mcts_enabled({"mcts_enabled": False}) is False
    req, resp = _req_resp()
    out = apply_mcts_policy(req, resp, enabled=False, run_dir=None, settings={})
    assert "mcts" not in (out.meta or {})
    assert out.workers[0].smiles == "OOOO"


def test_mcts_ucb_reallocates_elites_and_prefer_parents(tmp_path):
    req, resp = _req_resp(n_local=2)
    out = apply_mcts_policy(
        req,
        resp,
        enabled=True,
        run_dir=tmp_path,
        settings={
            "mcts_enabled": True,
            "mcts_explore_c": 1.4,
            "mcts_explore_reserve_frac": 0.0,
            "soft_threshold": -12.5,
        },
    )
    meta = out.meta or {}
    assert meta.get("mcts", {}).get("status") == "ucb_alloc"
    assert meta.get("strategy_decision", {}).get("mcts_overlay") == "ucb_alloc"
    assigned = {w.smiles for w in out.workers if w.mode == "local"}
    assert "OOOO" not in assigned
    assert assigned <= {"CCO", "CCN", "CCC"}
    # Stronger dock (-12.5) should be preferred under cold-start prior.
    assert "CCN" in assigned
    # Reward baseline tracks run-best (best elite dock), not soft −12.5 alone.
    assert meta.get("mcts", {}).get("reward_baseline") == -12.5
    assert meta.get("mcts", {}).get("run_best") == -12.5

    budgets = meta["strategy_decision"]["tool_budgets"]
    by_name = {b["name"]: b for b in budgets}
    assert "prefer_parents" in by_name["enum_edits"]["args"]
    prefer = by_name["enum_edits"]["args"]["prefer_parents"]
    assert isinstance(prefer, list) and prefer
    assert set(prefer) <= {"CCO", "CCN", "CCC"}
    assert (tmp_path / "mcts_tree.json").is_file()
    state = json.loads((tmp_path / "mcts_tree.json").read_text(encoding="utf-8"))
    assert state.get("version") == 2
    assert state.get("last_allocation", {}).get("local")


def test_mcts_reward_relative_to_run_best_not_soft_threshold():
    # Absolute −12.5 clips mid-band docks identically; run-best does not.
    assert dock_reward(-9.0, -12.5) == dock_reward(-8.5, -12.5) == -2.0
    assert dock_reward(-9.0, -9.0) == 0.0
    assert dock_reward(-8.5, -9.0) == -0.5
    assert dock_reward(-9.5, -9.0) == 0.5

    req, resp = _req_resp(
        elites=[
            EliteMolecule(seed_id="e1", smiles="CCO", dock=-8.5),
            EliteMolecule(seed_id="e2", smiles="CCN", dock=-9.1),
            EliteMolecule(seed_id="e3", smiles="CCC", dock=-8.0),
        ],
        n_local=1,
    )
    req = req.model_copy(
        update={
            "last_scorecard": Scorecard(best_dock=-9.0),
            "mcts_reward_baseline": -9.5,
        }
    )
    out = apply_mcts_policy(
        req,
        resp,
        enabled=True,
        run_dir=None,
        settings={
            "mcts_enabled": True,
            "mcts_explore_reserve_frac": 0.0,
            "soft_threshold": -12.5,
            "run_best": -9.0,
        },
    )
    meta = out.meta or {}
    assert meta.get("mcts", {}).get("reward_baseline") == -9.0
    assert out.workers[0].smiles == "CCN"  # best vs run-best


def test_mcts_explore_reserve_leaves_local_untouched(tmp_path):
    req, resp = _req_resp(n_local=2)
    out = apply_mcts_policy(
        req,
        resp,
        enabled=True,
        run_dir=tmp_path,
        settings={
            "mcts_enabled": True,
            "mcts_explore_reserve_frac": 0.5,
            "soft_threshold": -12.5,
        },
    )
    locals_ = [w for w in out.workers if w.mode == "local"]
    assert len(locals_) == 2
    untouched = [w for w in locals_ if w.smiles == "OOOO"]
    reassigned = [w for w in locals_ if w.smiles != "OOOO"]
    assert len(untouched) >= 1
    assert len(reassigned) >= 1
    assert (out.meta or {}).get("mcts", {}).get("explore_reserved_local", 0) >= 1


def test_mcts_credit_previous_round_updates_nodes(tmp_path):
    req, resp = _req_resp(n_local=1, round_index=2)
    # Seed allocation as if round 1 chose CCN for local + enum_edits.
    state = {
        "version": 2,
        "nodes": {
            arm_key("CCN", "local"): {"n": 1, "w": 0.0, "q": 0.0},
            arm_key("CCN", "enum_edits"): {"n": 1, "w": 0.0, "q": 0.0},
        },
        "last_allocation": {
            "policy": "grind",
            "local": [{"smiles": "CCN", "seed_id": "e2"}],
            "tools": {"enum_edits": {"n": 8, "prefer_parents": ["CCN"]}},
        },
    }
    save_mcts_state(tmp_path, state)
    prev = tmp_path / "round_001"
    prev.mkdir()
    (prev / "candidates.csv").write_text(
        "proposal_id,candidate_id,original_smiles,canonical_smiles,parent_id,hypothesis,"
        "status,docking_status,docking_score\n"
        "p1,c1,CCNCC,CCNCC,e2,enum_edits|parent=CCN,eligible,completed,-13.5\n"
        "p2,c2,CCNCF,CCNCF,e2,enum_edits|parent=CCN,eligible,completed,-14.0\n",
        encoding="utf-8",
    )
    loaded = load_mcts_state(tmp_path)
    credited = credit_previous_round(
        loaded, prev_dir=prev, reward_baseline=-12.5
    )
    assert credited >= 2
    local_node = loaded["nodes"][arm_key("CCN", "local")]
    tool_node = loaded["nodes"][arm_key("CCN", "enum_edits")]
    assert local_node["n"] >= 2
    assert tool_node["n"] >= 2
    assert tool_node["q"] > 0  # baseline - dock > 0 for -13.5/-14
    assert policy_arm_key("grind") in loaded["nodes"]

    out = apply_mcts_policy(
        req,
        resp,
        enabled=True,
        run_dir=tmp_path,
        settings={
            "mcts_enabled": True,
            "mcts_explore_reserve_frac": 0.0,
            "soft_threshold": -12.5,
            "run_best": -12.5,
        },
    )
    assert (out.meta or {}).get("mcts", {}).get("credited_arms", 0) >= 1


def test_mcts_escape_clears_hop_prefer_parents(tmp_path):
    req, resp = _req_resp(
        n_local=4,
        budgets=[
            {"name": "enum_edits", "n": 16, "enabled": True, "args": {"prefer_parents": ["CCO"]}},
            {"name": "brics_crossover", "n": 6, "enabled": True, "args": {"prefer_parents": ["CCO"]}},
            {"name": "scaffold_hop_retrieve", "n": 4, "enabled": True, "args": {"prefer_parents": ["CCN"]}},
            {"name": "rxn_explore", "n": 2, "enabled": True, "args": {}},
            {"name": "pick_dockstring_seeds", "n": 40, "enabled": True, "args": {}},
        ],
    )
    req = req.model_copy(
        update={
            "digest": Digest(
                rounds_since_improvement=5,
                rounds_since_parent_improvement=5,
            )
        }
    )
    out = apply_mcts_policy(
        req,
        resp,
        enabled=True,
        run_dir=tmp_path,
        settings={
            "mcts_enabled": True,
            "mcts_macro_enabled": True,
            "mcts_escape_rsi": 3,
            "mcts_reseed_rsi": 99,
            "mcts_explore_reserve_frac": 0.0,
            "rounds_since_improvement": 5,
            "rounds_since_parent_improvement": 5,
            "run_best": -9.0,
            "soft_threshold": -12.5,
        },
    )
    meta = out.meta or {}
    mcts = meta.get("mcts") or {}
    assert mcts.get("policy") == POLICY_ESCAPE
    assert mcts.get("hop_prefer_cleared") is True
    assert mcts.get("hard_escape_budget_swap") is True
    assert mcts.get("n_budget_moved_to_hop", 0) >= 1
    assert mcts.get("locals_converted_to_explore", 0) >= 1
    budgets = {b["name"]: b for b in meta["strategy_decision"]["tool_budgets"]}
    assert budgets["brics_crossover"]["args"].get("prefer_parents") in (None, [])
    assert budgets["scaffold_hop_retrieve"]["args"].get("prefer_parents") in (None, [])
    # Grind floor kept on enum for deepening; dockstring + BRICS hard-capped.
    assert int(budgets["enum_edits"]["n"]) >= 4
    assert int(budgets["enum_edits"]["n"]) <= 8
    assert int(budgets["pick_dockstring_seeds"]["n"]) <= 6
    assert int(budgets["brics_crossover"]["n"]) <= 4
    assert mcts.get("brics_n_cap") == 4
    gen_n = sum(
        int(budgets[n]["n"])
        for n in ("scaffold_hop_retrieve", "rxn_explore")
        if n in budgets
    )
    assert gen_n >= 8
    explore_n = sum(1 for w in out.workers if w.mode == "explore")
    assert explore_n >= 1


def test_mcts_grind_keeps_hop_prefer_when_macro_off(tmp_path):
    req, resp = _req_resp(
        n_local=2,
        budgets=[
            {"name": "enum_edits", "n": 4, "enabled": True, "args": {}},
            {"name": "brics_crossover", "n": 4, "enabled": True, "args": {}},
        ],
    )
    out = apply_mcts_policy(
        req,
        resp,
        enabled=True,
        run_dir=tmp_path,
        settings={
            "mcts_enabled": True,
            "mcts_macro_enabled": False,
            "mcts_explore_reserve_frac": 0.0,
            "rounds_since_improvement": 20,
            "run_best": -9.0,
        },
    )
    assert (out.meta or {}).get("mcts", {}).get("policy") == "grind"
    budgets = {b["name"]: b for b in out.meta["strategy_decision"]["tool_budgets"]}
    assert budgets["brics_crossover"]["args"].get("prefer_parents")


def test_macro_gate_rsi_blends_global_stall():
    assert macro_gate_rsi(0, 2, global_grace=2) == 0  # early: global not past grace
    assert macro_gate_rsi(0, 5, global_grace=2) == 3  # unlocks escape_rsi=3
    assert macro_gate_rsi(0, 10, global_grace=2) == 8  # unlocks reseed_rsi=6
    assert macro_gate_rsi(4, 3, global_grace=2) == 4  # parent clock can dominate


def test_mcts_macro_global_stall_unlocks_despite_fresh_parent_rsi(tmp_path):
    """Long run-best stall must unlock escape even when near-champion parent RSI is 0."""
    req, resp = _req_resp(
        n_local=4,
        budgets=[
            {"name": "enum_edits", "n": 8, "enabled": True, "args": {}},
            {"name": "brics_crossover", "n": 6, "enabled": True, "args": {"prefer_parents": ["CCO"]}},
            {"name": "scaffold_hop_retrieve", "n": 4, "enabled": True, "args": {"prefer_parents": ["CCN"]}},
        ],
    )
    req = req.model_copy(
        update={
            "digest": Digest(
                rounds_since_improvement=10,
                rounds_since_parent_improvement=0,
            )
        }
    )
    out = apply_mcts_policy(
        req,
        resp,
        enabled=True,
        run_dir=tmp_path,
        settings={
            "mcts_enabled": True,
            "mcts_macro_enabled": True,
            "mcts_escape_rsi": 3,
            "mcts_reseed_rsi": 6,
            "mcts_macro_global_grace": 2,
            "mcts_explore_reserve_frac": 0.0,
            "rounds_since_improvement": 10,
            "rounds_since_parent_improvement": 0,
            "run_best": -9.0,
            "soft_threshold": -12.5,
        },
    )
    mcts = (out.meta or {}).get("mcts") or {}
    assert mcts.get("rsi_parent") == 0
    assert mcts.get("rsi_global") == 10
    assert mcts.get("rsi_macro") == 8
    assert mcts.get("policy") in {POLICY_ESCAPE, POLICY_RESEED}
    budgets = {b["name"]: b for b in out.meta["strategy_decision"]["tool_budgets"]}
    assert budgets["scaffold_hop_retrieve"]["args"].get("prefer_parents") in (None, [])


def test_mcts_macro_short_global_stall_keeps_grind_when_parent_fresh(tmp_path):
    """Brief global stall within grace must not unlock escape if parent RSI is fresh."""
    req, resp = _req_resp(
        n_local=4,
        budgets=[
            {"name": "enum_edits", "n": 8, "enabled": True, "args": {}},
            {"name": "brics_crossover", "n": 6, "enabled": True, "args": {"prefer_parents": ["CCO"]}},
            {"name": "scaffold_hop_retrieve", "n": 4, "enabled": True, "args": {"prefer_parents": ["CCN"]}},
        ],
    )
    out = apply_mcts_policy(
        req,
        resp,
        enabled=True,
        run_dir=tmp_path,
        settings={
            "mcts_enabled": True,
            "mcts_macro_enabled": True,
            "mcts_escape_rsi": 3,
            "mcts_reseed_rsi": 6,
            "mcts_macro_global_grace": 2,
            "mcts_explore_reserve_frac": 0.0,
            "rounds_since_improvement": 2,
            "rounds_since_parent_improvement": 0,
            "run_best": -9.0,
            "soft_threshold": -12.5,
        },
    )
    mcts = (out.meta or {}).get("mcts") or {}
    assert mcts.get("policy") == "grind"
    assert mcts.get("rsi_macro") == 0
    budgets = {b["name"]: b for b in out.meta["strategy_decision"]["tool_budgets"]}
    assert budgets["scaffold_hop_retrieve"]["args"].get("prefer_parents")


def test_mcts_policy_credit_escape(tmp_path):
    state = {
        "version": 2,
        "nodes": {policy_arm_key(POLICY_ESCAPE): {"n": 1, "w": 0.0, "q": 0.0}},
        "last_allocation": {
            "policy": POLICY_ESCAPE,
            "local": [],
            "tools": {"brics_crossover": {"n": 4, "prefer_parents": []}},
            "known_murckos": ["c1ccccc1"],
        },
    }
    save_mcts_state(tmp_path, state)
    prev = tmp_path / "round_001"
    prev.mkdir()
    # Novel Murcko pyridine vs known benzene; dock competitive vs run-best -9.
    (prev / "candidates.csv").write_text(
        "proposal_id,candidate_id,original_smiles,canonical_smiles,parent_id,hypothesis,"
        "status,docking_status,docking_score\n"
        "p1,c1,c1ccncc1,c1ccncc1,,brics_crossover,eligible,completed,-10.0\n",
        encoding="utf-8",
    )
    loaded = load_mcts_state(tmp_path)
    credited = credit_previous_round(
        loaded,
        prev_dir=prev,
        reward_baseline=-9.0,
        known_murckos={"c1ccccc1"},
        run_best=-9.0,
    )
    assert credited >= 1
    node = loaded["nodes"][policy_arm_key(POLICY_ESCAPE)]
    assert node["n"] >= 2
    # delta = -9 - (-10) = 1, +0.5 novelty => ~1.5
    assert node["q"] > 0.5


def test_mcts_policy_credit_escape_penalizes_noncompetitive(tmp_path):
    state = {
        "version": 2,
        "nodes": {policy_arm_key(POLICY_ESCAPE): {"n": 1, "w": 0.0, "q": 0.0}},
        "last_allocation": {
            "policy": POLICY_ESCAPE,
            "local": [],
            "tools": {"brics_crossover": {"n": 4, "prefer_parents": []}},
            "known_murckos": ["c1ccccc1"],
        },
    }
    save_mcts_state(tmp_path, state)
    prev = tmp_path / "round_001"
    prev.mkdir()
    # Novel scaffold but far from run-best −9 → penalty, not a win.
    (prev / "candidates.csv").write_text(
        "proposal_id,candidate_id,original_smiles,canonical_smiles,parent_id,hypothesis,"
        "status,docking_status,docking_score\n"
        "p1,c1,c1ccncc1,c1ccncc1,,brics_crossover,eligible,completed,-7.0\n",
        encoding="utf-8",
    )
    loaded = load_mcts_state(tmp_path)
    credit_previous_round(
        loaded,
        prev_dir=prev,
        reward_baseline=-9.0,
        known_murckos={"c1ccccc1"},
        run_best=-9.0,
    )
    node = loaded["nodes"][policy_arm_key(POLICY_ESCAPE)]
    assert node["q"] < 0.0


def test_resolve_escape_episode_sticky_then_failed_latch_skips_landing():
    state: dict = {}
    p1, info1 = resolve_escape_episode(
        POLICY_ESCAPE, state, rsi_global=8, sticky_rounds=2, landing_cooldown=1
    )
    assert p1 == POLICY_ESCAPE
    assert info1.get("sticky_started") is True
    assert state.get("escape_episode_remaining") == 1

    p2, info2 = resolve_escape_episode(
        POLICY_GRIND, state, rsi_global=9, sticky_rounds=2, landing_cooldown=1
    )
    assert p2 == POLICY_ESCAPE  # sticky overrides UCB grind
    assert info2.get("sticky_episode") is True
    assert info2.get("episode_finished") is True
    # Still stalled → latch, do NOT arm grind landing (UCB grind lock-in).
    assert state.get("escape_failed_latch") is True
    assert info2.get("landing_skipped_failed_escape") is True
    assert "escape_landing_cooldown" not in state


def test_resolve_escape_episode_landing_cooldown_when_armed():
    """Pre-armed cooldown still forces one grind round (no failed latch)."""
    state = {"escape_landing_cooldown": 1}
    p, info = resolve_escape_episode(
        POLICY_ESCAPE, state, rsi_global=10, sticky_rounds=2, landing_cooldown=1
    )
    assert p == POLICY_GRIND
    assert info.get("forced_landing_grind") is True


def test_resolve_escape_episode_latch_cancels_landing_cooldown():
    state = {
        "escape_landing_cooldown": 1,
        "escape_failed_latch": True,
    }
    p, info = resolve_escape_episode(
        POLICY_ESCAPE, state, rsi_global=10, sticky_rounds=2, landing_cooldown=1
    )
    assert info.get("landing_cancelled_by_latch") is True
    assert p == POLICY_ESCAPE  # UCB escape after cancel; no grind landing
    assert "escape_landing_cooldown" not in state


def test_resolve_escape_episode_clears_on_new_best():
    state = {
        "escape_episode_remaining": 1,
        "escape_episode_policy": POLICY_ESCAPE,
        "escape_landing_cooldown": 1,
        "escape_failed_latch": True,
    }
    pol, info = resolve_escape_episode(
        POLICY_GRIND, state, rsi_global=0, sticky_rounds=2, landing_cooldown=1
    )
    assert pol == POLICY_GRIND
    assert info.get("episode_cleared") is True
    assert "escape_episode_remaining" not in state
    assert "escape_landing_cooldown" not in state
    assert "escape_failed_latch" not in state


def test_mcts_escape_caps_huge_brics(tmp_path):
    req, resp = _req_resp(
        n_local=4,
        budgets=[
            {"name": "enum_edits", "n": 20, "enabled": True, "args": {}},
            {"name": "brics_crossover", "n": 28, "enabled": True, "args": {}},
            {"name": "brics_replace", "n": 24, "enabled": True, "args": {}},
            {"name": "scaffold_hop_retrieve", "n": 2, "enabled": True, "args": {}},
            {"name": "rxn_explore", "n": 2, "enabled": True, "args": {}},
            {"name": "selfies_mutate", "n": 1, "enabled": True, "args": {}},
            {"name": "pick_dockstring_seeds", "n": 64, "enabled": True, "args": {}},
        ],
    )
    out = apply_mcts_policy(
        req,
        resp,
        enabled=True,
        run_dir=tmp_path,
        settings={
            "mcts_enabled": True,
            "mcts_macro_enabled": True,
            "mcts_escape_rsi": 3,
            "mcts_reseed_rsi": 99,
            "mcts_explore_reserve_frac": 0.0,
            "rounds_since_improvement": 5,
            "rounds_since_parent_improvement": 5,
            "run_best": -9.0,
            "soft_threshold": -12.5,
        },
    )
    mcts = (out.meta or {}).get("mcts") or {}
    assert mcts.get("policy") == POLICY_ESCAPE
    budgets = {b["name"]: b for b in out.meta["strategy_decision"]["tool_budgets"]}
    assert int(budgets["brics_crossover"]["n"]) <= 4
    assert int(budgets["brics_replace"]["n"]) <= 4
    assert int(budgets["pick_dockstring_seeds"]["n"]) <= 6
    gen = (
        int(budgets["scaffold_hop_retrieve"]["n"])
        + int(budgets["rxn_explore"]["n"])
        + int(budgets["selfies_mutate"]["n"])
    )
    assert gen >= 20  # BRICS/dockstring overflow landed on generative hops


def test_mcts_escape_prefers_prior_hop_landings(tmp_path):
    prev = tmp_path / "round_001"
    prev.mkdir()
    (prev / "candidates.csv").write_text(
        "proposal_id,candidate_id,original_smiles,canonical_smiles,parent_id,hypothesis,"
        "status,docking_status,docking_score\n"
        "p1,c1,c1ccncc1,c1ccncc1,,scaffold_hop_retrieve,eligible,completed,-8.5\n"
        "p2,c2,c1ccoc1,c1ccoc1,,rxn_explore,eligible,completed,-8.2\n"
        "p3,c3,CCO,CCO,,enum_edits,eligible,completed,-10.0\n",
        encoding="utf-8",
    )
    req, resp = _req_resp(
        n_local=4,
        round_index=2,
        budgets=[
            {"name": "enum_edits", "n": 16, "enabled": True, "args": {"prefer_parents": ["CCO"]}},
            {"name": "mmp_edits", "n": 4, "enabled": True, "args": {}},
            {"name": "brics_crossover", "n": 6, "enabled": True, "args": {}},
            {"name": "scaffold_hop_retrieve", "n": 4, "enabled": True, "args": {}},
            {"name": "rxn_explore", "n": 2, "enabled": True, "args": {}},
        ],
    )
    out = apply_mcts_policy(
        req,
        resp,
        enabled=True,
        run_dir=tmp_path,
        settings={
            "mcts_enabled": True,
            "mcts_macro_enabled": True,
            "mcts_escape_rsi": 3,
            "mcts_reseed_rsi": 99,
            "mcts_explore_reserve_frac": 0.0,
            "rounds_since_improvement": 5,
            "rounds_since_parent_improvement": 5,
            "run_best": -9.0,
            "soft_threshold": -12.5,
        },
    )
    mcts = (out.meta or {}).get("mcts") or {}
    assert mcts.get("policy") == POLICY_ESCAPE
    assert mcts.get("n_hop_landing_parents", 0) >= 1
    budgets = {b["name"]: b for b in out.meta["strategy_decision"]["tool_budgets"]}
    prefer = budgets["enum_edits"]["args"].get("prefer_parents") or []
    assert "c1ccncc1" in prefer
    assert "CCO" not in prefer  # plateau / non-hop should not win override


def test_mcts_sticky_escape_across_rounds(tmp_path):
    settings = {
        "mcts_enabled": True,
        "mcts_macro_enabled": True,
        "mcts_escape_rsi": 3,
        "mcts_reseed_rsi": 99,
        "mcts_escape_sticky_rounds": 2,
        "mcts_escape_landing_cooldown": 1,
        "mcts_escape_fail_latch": True,
        "champion_stall_escape_rsi": 99,
        "champion_deplete_force_escape": False,
        "mcts_explore_reserve_frac": 0.0,
        "rounds_since_improvement": 5,
        "rounds_since_parent_improvement": 5,
        "run_best": -9.0,
        "soft_threshold": -12.5,
    }
    budgets = [
        {"name": "enum_edits", "n": 16, "enabled": True, "args": {}},
        {"name": "brics_crossover", "n": 6, "enabled": True, "args": {}},
        {"name": "scaffold_hop_retrieve", "n": 4, "enabled": True, "args": {}},
        {"name": "rxn_explore", "n": 2, "enabled": True, "args": {}},
    ]
    req1, resp1 = _req_resp(n_local=4, round_index=1, budgets=budgets)
    out1 = apply_mcts_policy(req1, resp1, enabled=True, run_dir=tmp_path, settings=settings)
    assert (out1.meta or {}).get("mcts", {}).get("policy") == POLICY_ESCAPE

    # Round 2: even if parent RSI resets toward grind, sticky should keep escape.
    req2, resp2 = _req_resp(n_local=4, round_index=2, budgets=budgets)
    settings2 = dict(settings)
    settings2["rounds_since_parent_improvement"] = 0
    settings2["rounds_since_improvement"] = 6
    out2 = apply_mcts_policy(req2, resp2, enabled=True, run_dir=tmp_path, settings=settings2)
    m2 = (out2.meta or {}).get("mcts") or {}
    assert m2.get("policy") == POLICY_ESCAPE
    assert (m2.get("escape_episode") or {}).get("sticky_episode") is True
    # Episode ends still stalled → failed-escape latch (no grind landing).
    st = load_mcts_state(tmp_path)
    assert st.get("escape_failed_latch") is True
    assert "escape_landing_cooldown" not in st

    # Round 3: latch forces another escape instead of grind UCB lock-in.
    req3, resp3 = _req_resp(n_local=4, round_index=3, budgets=budgets)
    settings3 = dict(settings)
    settings3["rounds_since_improvement"] = 7
    settings3["rounds_since_parent_improvement"] = 7
    out3 = apply_mcts_policy(req3, resp3, enabled=True, run_dir=tmp_path, settings=settings3)
    m3 = (out3.meta or {}).get("mcts") or {}
    assert m3.get("policy") == POLICY_ESCAPE
    champ = m3.get("champion_sar") or {}
    assert champ.get("forced_escape") is True
    assert champ.get("force_reason") == "failed_escape_latch"
