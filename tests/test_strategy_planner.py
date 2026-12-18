"""Unit tests for the Strategy Planner schemas, rules fallback, and validation."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from strategy_planner.planner import parse_planner_response, run_planner
from strategy_planner.rules import (
    PLATEAU_MIX,
    QED_PEN_LOCAL_INSTRUCTION,
    apply_scorecard_overrides,
    deepen_dock_target,
    explore_instruction_for,
    is_beat_vina_objective,
    is_qed_pen_objective,
    rules_planner,
)
from strategy_planner.schemas import (
    N_PER_WORKER,
    N_PROPOSE_TOTAL,
    N_WORKERS,
    Budgets,
    Digest,
    EliteMolecule,
    HumanObjective,
    ModeCounts,
    PlannerRequest,
    PlannerResponse,
    RoundSpec,
    Scorecard,
    WorkerPacket,
    schedule_mode_counts,
)
from strategy_planner.validate import validate_planner_response
from workflow_controller.planning import build_planner_request
from workflow_controller.team_generation import TeamGenerator, worker_to_designer_request


def make_request(**overrides: Any) -> PlannerRequest:
    payload: dict[str, Any] = {
        "round_id": "r1",
        "round_index": 0,
        "human_objective": {
            "target": "F2",
            "goal": "lower dockstring score",
            "soft_threshold": -9.4,
        },
        "budgets": {
            "max_propose": 50,
            "max_dock_k": 8,
            "max_rounds": 10,
            "rounds_remaining": 10,
        },
        "elite_pool": [
            {
                "seed_id": "mol_starter",
                "smiles": "COc1cccc(Nc2ncnc3ccccc23)c1",
                "dock": -8.1,
            }
        ],
        "digest": {"rounds_since_improvement": 0, "avoid_smarts": []},
    }
    payload.update(overrides)
    return PlannerRequest.model_validate(payload)


def test_schedule_explore_first():
    assert schedule_mode_counts(0) == ModeCounts(local=4, diverse=0, explore=6)
    assert schedule_mode_counts(1) == ModeCounts(local=4, diverse=0, explore=6)
    assert schedule_mode_counts(2) == ModeCounts(local=7, diverse=0, explore=3)
    assert schedule_mode_counts(4) == ModeCounts(local=9, diverse=0, explore=1)
    from strategy_planner.schemas import schedule_niche_local_count

    assert schedule_niche_local_count(0) == 3
    assert schedule_niche_local_count(2) == 4
    assert schedule_niche_local_count(4) == 3


def test_rules_planner_round0_topology():
    resp = rules_planner(make_request())
    assert not resp.stop
    assert len(resp.workers) == N_WORKERS
    assert resp.round_spec.n_propose == N_PROPOSE_TOTAL
    # Single starter elite → no niche-eligible far parents; all locals are exploit.
    assert resp.round_spec.mix == ModeCounts(local=4, diverse=0, explore=6)
    assert all(w.n_propose == N_PER_WORKER for w in resp.workers)
    assert all(w.mode != "diverse" for w in resp.workers)
    local = [w for w in resp.workers if w.mode == "local"]
    assert len(local) == 4
    assert local[0].smiles == "COc1cccc(Nc2ncnc3ccccc23)c1"
    assert local[0].dock == -8.1
    assert resp.meta.get("niche_slots") is not None
    assert resp.meta.get("n_niche_local") == 0


def test_rules_planner_widen_topology():
    """Grow-widen recipe: more workers, fewer kids each; mix scales to n_workers."""
    from strategy_planner.schemas import scale_mode_counts

    assert scale_mode_counts(4, 6, 16).total == 16
    req = make_request(
        n_workers=16,
        n_per_worker=3,
        budgets={
            "max_propose": 200,
            "max_dock_k": 16,
            "max_rounds": 100,
            "rounds_remaining": 100,
        },
        objective_prompt=(
            "Lean-then-grow (phase 2 / grow widen): BRICS-heavy pool; "
            "push docking toward soft_threshold (−14.0)."
        ),
    )
    resp = rules_planner(req)
    assert not resp.stop
    assert len(resp.workers) == 16
    assert resp.round_spec.n_propose == 48
    assert all(w.n_propose == 3 for w in resp.workers)
    assert resp.round_spec.mix.total == 16
    assert resp.round_spec.mix.explore >= 5  # explore-leaning grow nudge / scaled mix
    assert validate_planner_response(resp, req) == []


def test_rules_planner_stops_when_budget_too_small():
    req = make_request(budgets={
        "max_propose": 20,
        "max_dock_k": 8,
        "max_rounds": 10,
        "rounds_remaining": 10,
    })
    resp = rules_planner(req)
    assert resp.stop
    assert resp.workers == []


def test_plateau_rules_use_balanced_mix_with_run_best():
    base = schedule_mode_counts(4)
    req = make_request(
        round_index=4,
        digest={"rounds_since_improvement": 3, "avoid_smarts": []},
        last_scorecard={"novelty_rate": 0.1, "success_rate": 0.1},
        elite_pool=[
            {"seed_id": "best", "smiles": "CCO", "dock": -11.1},
            {"seed_id": "alt", "smiles": "CCCO", "dock": -10.5},
        ],
    )
    adjusted = apply_scorecard_overrides(base, req)
    assert adjusted == PLATEAU_MIX

    planned = rules_planner(req)
    assert planned.round_spec.mix == PLATEAU_MIX
    local = [w for w in planned.workers if w.mode == "local"]
    assert len(local) == PLATEAU_MIX.local
    # Rules fallback keeps run-best among local parents.
    assert any(w.seed_id == "best" for w in local)


def test_deep_plateau_rules_use_exploit_heavy_mix():
    from strategy_planner.rules import DEEP_PLATEAU_MIX, PLATEAU_EXPLORE_FLOOR

    base = schedule_mode_counts(8)
    req = make_request(
        round_index=8,
        digest={"rounds_since_improvement": 6, "avoid_smarts": []},
        elite_pool=[
            {"seed_id": "best", "smiles": "CCO", "dock": -13.4},
            {"seed_id": "near", "smiles": "CCCO", "dock": -12.8},
            {"seed_id": "far", "smiles": "CCCCO", "dock": -10.0},
        ],
    )
    adjusted = apply_scorecard_overrides(base, req)
    assert adjusted == DEEP_PLATEAU_MIX
    assert DEEP_PLATEAU_MIX.explore >= PLATEAU_EXPLORE_FLOOR

    planned = rules_planner(req)
    assert planned.round_spec.mix.diverse == 0
    assert planned.round_spec.mix.local + planned.round_spec.mix.explore == N_WORKERS
    assert planned.round_spec.mix.explore >= PLATEAU_EXPLORE_FLOOR
    local = [w for w in planned.workers if w.mode == "local"]
    assert len(local) == planned.round_spec.mix.local
    # First two locals grind run-best; niche-local may use far elite.
    assert local[0].seed_id == "best"
    assert local[1].seed_id == "best"
    assert {w.seed_id for w in local} <= {"best", "near", "far"}
    assert "deep plateau" in planned.rationale_short.lower()
    assert all(w.mode != "diverse" for w in planned.workers)
    explore = [w for w in planned.workers if w.mode == "explore"]
    assert all("escape explore" in (w.instruction or "").lower() for w in explore)


def test_beat_vina_objective_prompt_shapes_explore_and_deepen_target():
    req = make_request(
        round_index=6,
        digest={"rounds_since_improvement": 8, "avoid_smarts": []},
        elite_pool=[{"seed_id": "best", "smiles": "CCO", "dock": -13.6}],
        objective="strong_diverse_lineages",
        objective_prompt="Beat Vina hard; druglikeness later; potent first.",
        human_objective={
            "target": "F2",
            "goal": "lower dockstring score",
            "soft_threshold": -14.5,
        },
    )
    assert is_beat_vina_objective(req)
    assert deepen_dock_target(req) == pytest.approx(-14.5)
    instr = explore_instruction_for(req, plateau=True)
    assert "escape explore" in instr.lower()
    assert "potency over druglikeness" in instr.lower()
    assert "druglike;" not in instr.lower()
    planned = rules_planner(req)
    explore = [w for w in planned.workers if w.mode == "explore"]
    assert explore
    assert all("potency over druglikeness" in (w.instruction or "").lower() for w in explore)


def test_qed_pen_objective_prompt_shapes_explore_and_local():
    req = make_request(
        round_index=6,
        digest={"rounds_since_improvement": 8, "avoid_smarts": []},
        elite_pool=[{"seed_id": "best", "smiles": "CCO", "dock": -9.3}],
        objective="strong_diverse_lineages",
        objective_prompt=(
            "QED-pen / f2_qed_pen: minimize f = F2 + 10*(1-QED); "
            "optimize docking and QED; MW/HA hard filters OFF."
        ),
        human_objective={
            "target": "F2",
            "goal": "minimize f = F2 + 10*(1-QED)",
            "soft_threshold": -9.5,
        },
    )
    assert is_qed_pen_objective(req)
    assert not is_beat_vina_objective(req)
    assert deepen_dock_target(req) == pytest.approx(-9.5)
    instr = explore_instruction_for(req, plateau=True)
    assert "f = f2 + 10*(1-qed)" in instr.lower()
    assert "potency over druglikeness" not in instr.lower()
    from strategy_planner.rules import (
        F2_DEEPEN_LOCAL_INSTRUCTION,
        QED_LIFT_LOCAL_INSTRUCTION,
    )

    planned = rules_planner(req)
    explore = [w for w in planned.workers if w.mode == "explore"]
    local = [w for w in planned.workers if w.mode == "local"]
    assert explore
    assert all("1-qed" in (w.instruction or "").lower() for w in explore)
    assert local
    allowed = {
        QED_PEN_LOCAL_INSTRUCTION,
        QED_LIFT_LOCAL_INSTRUCTION,
        F2_DEEPEN_LOCAL_INSTRUCTION,
    }
    assert all(w.instruction in allowed for w in local)


def test_shrink_objective_overrides_beat_vina_greasy_explore():
    from strategy_planner.rules import is_shrink_objective

    req = make_request(
        round_index=6,
        digest={"rounds_since_improvement": 8, "avoid_smarts": []},
        elite_pool=[{"seed_id": "best", "smiles": "CCO", "dock": -14.0}],
        objective="strong_diverse_lineages",
        objective_prompt=(
            "Beat Vina hard (phase 2 / raise-then-shrink): push toward −14.5 under MW≤500."
        ),
        human_objective={
            "target": "F2",
            "goal": "lower dockstring score",
            "soft_threshold": -14.5,
        },
    )
    assert is_shrink_objective(req)
    assert not is_beat_vina_objective(req)
    assert deepen_dock_target(req) == pytest.approx(-14.5)
    instr = explore_instruction_for(req, plateau=True)
    assert "mw≤500" in instr.lower() or "mw<=500" in instr.lower()
    assert "potency over druglikeness" not in instr.lower()
    planned = rules_planner(req)
    explore = [w for w in planned.workers if w.mode == "explore"]
    assert explore
    assert all(
        ("mw≤500" in (w.instruction or "").lower()) or ("mw<=500" in (w.instruction or "").lower())
        for w in explore
    )


def test_grow_objective_not_confused_with_shrink_phase2():
    from strategy_planner.rules import (
        GROW_LOCAL_INSTRUCTION,
        is_grow_objective,
        is_lean_qed_objective,
        is_shrink_objective,
    )

    lean_req = make_request(
        objective_prompt="Lean-then-grow (phase 1 / QED-lean): MW≤400; keep QED high.",
        human_objective={"target": "F2", "goal": "lower dockstring score", "soft_threshold": -12.5},
    )
    grow_req = make_request(
        round_index=6,
        digest={"rounds_since_improvement": 3, "avoid_smarts": []},
        elite_pool=[
            {"seed_id": "lean", "smiles": "CCO", "dock": -11.5},
            {
                "seed_id": "fat",
                "smiles": "Cc1ccc(-c2nnc3sc(-c4cc(C5=CC=CC=CC5)cc5cc(F)c(F)cc45)nn23)c(O)c1",
                "dock": -13.6,
            },
        ],
        objective_prompt=(
            "Lean-then-grow (phase 2 / grow): grow lean parents under MW≤500 / HA≤36."
        ),
        human_objective={
            "target": "F2",
            "goal": "lower dockstring score",
            "soft_threshold": -14.0,
            "constraints": {"mw": [200, 500], "max_heavy_atoms": 36},
        },
    )
    assert is_lean_qed_objective(lean_req)
    assert not is_shrink_objective(lean_req)
    assert is_grow_objective(grow_req)
    assert not is_shrink_objective(grow_req)
    planned = rules_planner(grow_req)
    grow_locals = [
        w
        for w in planned.workers
        if w.mode == "local" and GROW_LOCAL_INSTRUCTION in (w.instruction or "")
    ]
    assert grow_locals
    assert any(w.seed_id == "lean" for w in grow_locals)


def test_shrink_objective_assigns_local_workers_to_oversize_parents():
    from strategy_planner.rules import SHRINK_LOCAL_INSTRUCTION, is_shrink_objective

    # Oversize −14-class parent (MW>500) + lean in-limit decoy.
    big = "Cc1cc2c(F)c(-c3cc(F)cc(C)c3F)cc(-c3nn4c(-c5ccc(F)cc5)nc(=O)n4s3)c2cc1C(F)(F)F"
    small = "CCO"
    req = make_request(
        round_index=6,
        digest={"rounds_since_improvement": 8, "avoid_smarts": []},
        elite_pool=[
            {"seed_id": "big14", "smiles": big, "dock": -14.1},
            {"seed_id": "lean", "smiles": small, "dock": -12.6},
        ],
        objective="strong_diverse_lineages",
        objective_prompt=(
            "Beat Vina hard (phase 2 / raise-then-shrink): shrink oversize −14 parents."
        ),
        human_objective={
            "target": "F2",
            "goal": "lower dockstring score",
            "soft_threshold": -14.5,
            "constraints": {"mw": [200, 500]},
        },
    )
    assert is_shrink_objective(req)
    planned = rules_planner(req)
    locals_ = [w for w in planned.workers if w.mode == "local"]
    shrink_locals = [w for w in locals_ if "shrink oversize" in (w.instruction or "").lower()]
    assert shrink_locals, "expected dedicated shrink-local workers on oversize parents"
    assert all(w.smiles == big for w in shrink_locals)
    assert all(SHRINK_LOCAL_INSTRUCTION[:40] in (w.instruction or "") for w in shrink_locals)


def test_plateau_allows_planner_chosen_mix_and_run_best():
    """Hard 1/4/5 + forced rotation removed; membership still enforced."""
    req = make_request(
        round_index=5,
        digest={"rounds_since_improvement": 4, "avoid_smarts": []},
        elite_pool=[
            {"seed_id": "best", "smiles": "CCO", "dock": -11.1},
            {"seed_id": "alt", "smiles": "CCCO", "dock": -10.5},
        ],
    )
    workers = []
    for i in range(3):
        workers.append({
            "worker_id": f"W{i+1:02d}",
            "seed_id": "best",
            "smiles": "CCO",
            "mode": "local",
            "dock": -11.1,
            "instruction": "grind best",
            "n_propose": N_PER_WORKER,
            "sim_to_parent": [0.4, 0.7],
        })
    for i in range(3):
        workers.append({
            "worker_id": f"W{i+4:02d}",
            "seed_id": None,
            "smiles": None,
            "mode": "diverse",
            "instruction": "diverse",
            "n_propose": N_PER_WORKER,
        })
    for i in range(4):
        workers.append({
            "worker_id": f"W{i+7:02d}",
            "seed_id": None,
            "smiles": None,
            "mode": "explore",
            "instruction": "explore",
            "n_propose": N_PER_WORKER,
        })
    ok = PlannerResponse.model_validate({
        "round_id": req.round_id,
        "stop": False,
        "round_spec": {
            "n_propose": N_PROPOSE_TOTAL,
            "mix": {"local": 3, "diverse": 3, "explore": 4},
            "dock_k": 8,
        },
        "workers": workers,
        "rationale_short": "keep local pressure on run-best",
    })
    assert validate_planner_response(ok, req) == []


def test_local_must_come_from_elites():
    resp = rules_planner(make_request())
    # Tamper with a local smile
    workers = []
    for w in resp.workers:
        data = w.model_dump()
        if w.mode == "local":
            data["smiles"] = "CCO"
        workers.append(data)
    bad = PlannerResponse.model_validate({
        **resp.model_dump(),
        "workers": workers,
    })
    reasons = validate_planner_response(bad, make_request())
    assert any("smiles must match elite" in r or "not in elite_pool" in r for r in reasons)


def test_invalid_smarts_in_digest_rejected():
    with pytest.raises(ValidationError):
        make_request(digest={"avoid_smarts": ["((((invalid"], "rounds_since_improvement": 0})


def test_llm_failure_keeps_rules_draft():
    class FakeCompletions:
        def create(self, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="not-json"))],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            )

    client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    resp = run_planner(make_request(), client=client, max_attempts=2)
    assert resp.meta["source"] == "rules"
    assert "llm_soft_failure_reasons" in resp.meta
    assert len(resp.workers) == N_WORKERS


def test_api_timeout_retries_then_keeps_rules_draft():
    class APITimeoutError(Exception):
        pass

    calls = {"n": 0}

    class FakeCompletions:
        def create(self, **kwargs):
            calls["n"] += 1
            raise APITimeoutError("Request timed out.")

    client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    resp = run_planner(make_request(), client=client, max_attempts=2)
    assert calls["n"] == 2
    assert resp.meta["source"] == "rules"
    assert resp.meta["llm_soft_failure_reasons"] == ["NRP transport error: APITimeoutError"]
    assert len(resp.workers) == N_WORKERS


def test_api_timeout_then_valid_soft_llm_succeeds():
    class APITimeoutError(Exception):
        pass

    req = make_request()
    soft = {
        "stance": "diversify",
        "focus_lineage_ids": [],
        "avoid_lineage_ids": [],
        "knob_deltas": {"max_locals_on_leader_scaffold": 1},
        "rationale_short": "Spread dock budget.",
    }
    good = json.dumps(soft)
    calls = {"n": 0}

    class FakeCompletions:
        def create(self, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise APITimeoutError("Request timed out.")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=good))],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            )

    client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    resp = run_planner(req, client=client, max_attempts=2)
    assert calls["n"] == 2
    assert resp.meta["source"] == "rules_llm_soft"
    assert resp.meta["attempts"] == 2
    assert resp.meta["soft_knob_proposal"]["stance"] == "diversify"
    assert resp.meta["soft_knob_proposal"]["knob_deltas"]["max_locals_on_leader_scaffold"] == 1


def test_repair_attempt_uses_small_model_without_thinking():
    """Attempt 1: configured model + thinking; attempt 2: qwen3-small, no thinking."""
    from strategy_planner.planner import REPAIR_MODEL

    req = make_request()
    soft = {
        "stance": "balanced",
        "focus_lineage_ids": [],
        "avoid_lineage_ids": [],
        "knob_deltas": {},
        "rationale_short": "ok",
    }
    good = json.dumps(soft)
    calls: list[dict] = []

    class FakeCompletions:
        def create(self, **kwargs):
            calls.append({
                "model": kwargs.get("model"),
                "extra_body": dict(kwargs.get("extra_body") or {}),
            })
            if len(calls) == 1:
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="not-json"))],
                    usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
                )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=good))],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2),
            )

    client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    resp = run_planner(
        req,
        client=client,
        model="qwen3",
        max_attempts=2,
        enable_thinking=True,
        reasoning_effort="medium",
    )
    assert len(calls) == 2
    assert calls[0]["model"] == "qwen3"
    assert calls[0]["extra_body"].get("reasoning_effort") == "medium"
    assert "chat_template_kwargs" not in calls[0]["extra_body"]
    assert calls[1]["model"] == REPAIR_MODEL
    assert calls[1]["extra_body"].get("chat_template_kwargs") == {"enable_thinking": False}
    assert resp.meta["source"] == "rules_llm_soft"
    assert resp.meta["attempts"] == 2
    assert resp.meta["model"] == REPAIR_MODEL
    assert resp.meta["enable_thinking"] is False


def test_wrapped_runtime_timeout_is_retriable():
    """Controller-wrapped transport errors must still retry / keep rules draft."""
    calls = {"n": 0}

    class FakeCompletions:
        def create(self, **kwargs):
            calls["n"] += 1
            raise RuntimeError("Planner request failed (APITimeoutError); see saved artifacts")

    client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    resp = run_planner(make_request(), client=client, max_attempts=2)
    assert calls["n"] == 2
    assert resp.meta["source"] == "rules"


def test_non_retriable_nrp_error_still_raises():
    class AuthenticationError(Exception):
        pass

    class FakeCompletions:
        def create(self, **kwargs):
            raise AuthenticationError("bad key")

    client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    with pytest.raises(AuthenticationError, match="bad key"):
        run_planner(make_request(), client=client, max_attempts=2)


def test_parse_valid_rules_json():
    req = make_request()
    planned = rules_planner(req)
    parsed = parse_planner_response(json.dumps(planned.model_dump(mode="json")), req)
    assert parsed.ok


def test_invalid_smarts_in_plan_are_dropped_not_rejected():
    req = make_request()
    planned = rules_planner(req)
    payload = planned.model_dump(mode="json")
    payload["round_spec"]["global_avoid_smarts"] = [
        "[N+](=O)[O-]",
        "c1cc(F)cc",  # unclosed ring
        "",
    ]
    payload["workers"][0]["keep_smarts"] = [
        "c1ccccc1",
        "n1ncc",  # invalid
        "Fc1cc(F)cc",  # invalid
    ]
    payload["workers"][0]["avoid_smarts"] = ["N=C(N)C1=NC", "c1ccc(F)cc1"]
    parsed = parse_planner_response(json.dumps(payload), req)
    assert parsed.ok and parsed.response is not None
    assert parsed.response.round_spec.global_avoid_smarts == ["[N+](=O)[O-]"]
    assert parsed.response.workers[0].keep_smarts == ["c1ccccc1"]
    assert parsed.response.workers[0].avoid_smarts == ["c1ccc(F)cc1"]


def test_build_planner_request_round1_uses_starters():
    seeds = [{"candidate_id": "mol_a", "canonical_smiles": "CCO"}]
    req = build_planner_request(
        round_id="r1",
        round_index=1,
        target="F2",
        soft_threshold=-9.4,
        max_propose=50,
        max_dock_k=8,
        max_rounds=10,
        rounds_remaining=10,
        starter_seeds=seeds,
    )
    assert req.round_index == 0
    assert req.elite_pool[0].seed_id == "mol_a"
    assert req.last_scorecard is None


def test_build_planner_request_attaches_known_starter_scores():
    seeds = [
        {"candidate_id": "mol_weak", "canonical_smiles": "CCO"},
        {"candidate_id": "mol_strong", "canonical_smiles": "CCCO"},
    ]
    req = build_planner_request(
        round_id="r1",
        round_index=1,
        target="F2",
        soft_threshold=-14.0,
        max_propose=50,
        max_dock_k=8,
        max_rounds=10,
        rounds_remaining=10,
        starter_seeds=seeds,
        known_scores={"CCCO": -13.4, "CCO": -11.0},
    )
    assert req.elite_pool[0].seed_id == "mol_strong"
    assert req.elite_pool[0].dock == -13.4
    assert req.elite_pool[1].dock == -11.0


def test_merge_portfolio_keeps_better_seeds_without_redock(tmp_path):
    from workflow_controller.planning import merge_portfolio_into_elites
    from strategy_planner.schemas import EliteMolecule

    in_run = [
        EliteMolecule(seed_id="mol_run", smiles="CCCC", dock=-12.6, short_label="local"),
    ]
    starters = [
        {"candidate_id": "mol_port", "canonical_smiles": "CCCO"},
        {"candidate_id": "mol_worse", "canonical_smiles": "CCO"},
    ]
    known = {"CCCO": -13.4, "CCO": -11.0}
    merged = merge_portfolio_into_elites(in_run, starters, known)
    assert merged[0].seed_id == "mol_port"
    assert merged[0].dock == -13.4
    assert merged[0].short_label == "portfolio"
    assert merged[1].seed_id == "mol_run"
    # Weaker portfolio seed is not merged when worse than best in-run.
    assert all(e.seed_id != "mol_worse" for e in merged)

    # Later-round request path merges via elites.json + known_scores.
    round_dir = tmp_path / "round_001"
    round_dir.mkdir()
    (round_dir / "docking_analysis.json").write_text(
        json.dumps({
            "funnel": {},
            "novelty": {},
            "diversity": {},
            "improvement": {"rounds_since_improvement": 2, "best_by_round": []},
            "success": {},
            "parent_improvement": {},
            "elites": {"members": []},
            "cost": {},
        }),
        encoding="utf-8",
    )
    (round_dir / "elites.json").write_text(
        json.dumps({
            "members": [
                {"candidate_id": "mol_run", "smiles": "CCCC", "score": -12.6, "mode": "local"},
            ]
        }),
        encoding="utf-8",
    )
    req = build_planner_request(
        round_id="r2",
        round_index=2,
        target="F2",
        soft_threshold=-14.0,
        max_propose=50,
        max_dock_k=8,
        max_rounds=10,
        rounds_remaining=9,
        starter_seeds=starters,
        previous_round_dir=round_dir,
        known_scores=known,
    )
    assert req.elite_pool[0].seed_id == "mol_port"
    assert req.elite_pool[0].dock == -13.4
    assert any(e.seed_id == "mol_run" for e in req.elite_pool)


def test_worker_to_designer_request_local():
    worker = WorkerPacket(
        worker_id="W01",
        seed_id="mol_starter",
        smiles="CCO",
        mode="local",
        instruction="edit",
        n_propose=5,
        sim_to_parent=(0.4, 0.7),
    )
    req = worker_to_designer_request(
        worker,
        round_id="r1",
        target="F2",
        soft_threshold=-9.4,
        global_avoid_smarts=["[N+](=O)[O-]"],
        mw=(200.0, 500.0),
        neighbors=[],
    )
    assert req.seed.mode == "local"
    assert req.n_for_this_seed == 5
    assert req.global_constraints.avoid_smarts == ["[N+](=O)[O-]"]


def test_concurrent_planned_generation_deterministic_order(tmp_path):
    from workflow_controller.team_scoring import TeamChemistry

    chemistry = TeamChemistry({"min_mw": 10, "max_mw": 500})
    plan = rules_planner(make_request())

    class FakeCompletions:
        def __init__(self):
            self.calls = 0

        def create(self, **kwargs):
            # Sequential call index is not reliable under threads; use a lock-free
            # response that always returns 5 ethanol-like chains from the prompt seed.
            content = json.dumps({
                "candidates": [
                    {"smiles": "CCO", "note": "a"},
                    {"smiles": "CCCO", "note": "b"},
                    {"smiles": "CCCCO", "note": "c"},
                    {"smiles": "CCCCCO", "note": "d"},
                    {"smiles": "CCCCCCO", "note": "e"},
                ]
            })
            self.calls += 1
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason="stop")],
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                id=f"id-{self.calls}",
                model="fake",
                model_dump=lambda **kw: {
                    "id": f"id-{self.calls}",
                    "model": "fake",
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
                    "choices": [{"finish_reason": "stop", "message": {"content": content}}],
                },
            )

    client = SimpleNamespace(chat=SimpleNamespace(completions=FakeCompletions()))
    generator = TeamGenerator(chemistry, client=client, max_attempts=1, allow_partial=True)
    # Pre-screen seeds so MW limits accept short alcohols.
    seed = chemistry.screen("COc1cccc(Nc2ncnc3ccccc23)c1")
    seed["candidate_id"] = "mol_starter"
    result = generator.generate(
        {
            "target": "F2",
            "max_proposals": 50,
            "seeds": [seed],
            "previous_results": [],
            "planner_response": plan.model_dump(mode="json"),
        },
        tmp_path / "generation",
    )
    assert len(result["designer_responses"]) == N_WORKERS
    # Worker order preserved regardless of completion order.
    assert [r["seed_id"] for r in result["designer_responses"]] == [
        (w.seed_id or w.worker_id) for w in plan.workers
    ]
    assert (tmp_path / "generation" / "worker_001" / "designer_request.json").exists()
    assert (tmp_path / "generation" / "worker_010" / "designer_response.json").exists()
