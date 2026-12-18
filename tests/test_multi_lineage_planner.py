"""Multi-lineage knobs, lineage rollups, objective stub, and strategist."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from experiment_memory.lineage_summary import lineage_summary
from experiment_memory.planner_integration import attach_memory_to_planner_request
from strategy_planner.chemotype import (
    chemotype_preferred_elites,
    instruction_matches_chemotype,
    tag_chemotype,
)
from strategy_planner.enforce import (
    bind_local_instructions_to_parents,
    enforce_max_locals_on_leader_scaffold,
    enforce_plan_safety,
    ensure_plateau_explore_floor,
    strip_niche_keep_smarts,
)
from strategy_planner.rules import PLATEAU_EXPLORE_FLOOR
from strategy_planner.prompts import render_user_prompt
from strategy_planner.schemas import (
    N_PER_WORKER,
    N_WORKERS,
    EliteMolecule,
    ModeCounts,
    NicheSlot,
    NicheSlotsState,
    NoveltyPolicy,
    PlannerRequest,
    PlannerResponse,
    RoundSpec,
    WorkerPacket,
)
from strategy_planner.strategist import (
    decide_strategy,
    run_strategist,
    should_deep_exploit,
)
from workflow_controller.state import ExperimentStore
from workflow_controller.team_generation import worker_to_designer_request

Q_3OME = "COc1cccc(Nc2ncnc3ccccc23)c1"
ASPIRIN = "CC(=O)Oc1ccccc1C(=O)O"
CAFFEINE = "Cn1cnc2c1c(=O)n(C)c(=O)n2C"
# Same Murcko family as Q_3OME (quinazoline) — used as leader scaffold locals.
Q_CLOSE = "COc1ccc(Nc2ncnc3ccccc23)cc1"


def _request(**overrides) -> PlannerRequest:
    payload = {
        "round_id": "r3",
        "round_index": 2,
        "human_objective": {
            "target": "F2",
            "goal": "lower dockstring score",
            "soft_threshold": -14.0,
        },
        "budgets": {
            "max_propose": 50,
            "max_dock_k": 8,
            "max_rounds": 10,
            "rounds_remaining": 8,
        },
        "elite_pool": [
            {"seed_id": "leader", "smiles": Q_3OME, "dock": -12.8},
            {"seed_id": "asp", "smiles": ASPIRIN, "dock": -11.5},
            {"seed_id": "caf", "smiles": CAFFEINE, "dock": -11.0},
        ],
        "digest": {"rounds_since_improvement": 0, "avoid_smarts": []},
        "objective": "strong_diverse_lineages",
        "max_locals_on_leader_scaffold": 2,
        "niche_max_similarity_to_leader": 0.50,
    }
    payload.update(overrides)
    return PlannerRequest.model_validate(payload)


def _local_worker(wid: str, seed_id: str, smiles: str, dock: float, *, keep=None) -> WorkerPacket:
    return WorkerPacket(
        worker_id=wid,
        seed_id=seed_id,
        smiles=smiles,
        mode="local",
        dock=dock,
        instruction="local SAR",
        keep_smarts=list(keep or []),
        n_propose=N_PER_WORKER,
        sim_to_parent=(0.4, 0.7),
    )


def _plan_with_locals(locals_: list[WorkerPacket]) -> PlannerResponse:
    explore_n = N_WORKERS - len(locals_)
    workers = list(locals_)
    for i in range(explore_n):
        workers.append(
            WorkerPacket(
                worker_id=f"E{i+1:02d}",
                seed_id=None,
                smiles=None,
                mode="explore",
                instruction="explore",
                n_propose=N_PER_WORKER,
            )
        )
    return PlannerResponse(
        round_id="r3",
        stop=False,
        round_spec=RoundSpec(
            n_propose=N_WORKERS * N_PER_WORKER,
            mix=ModeCounts(local=len(locals_), diverse=0, explore=explore_n),
            dock_k=8,
            novelty=NoveltyPolicy(),
        ),
        workers=workers,
        rationale_short="test",
        meta={},
    )


def test_enforce_max_locals_on_leader_scaffold_reassigns():
    req = _request()
    # 4 locals on leader scaffold + niches elsewhere would exceed cap=2.
    locals_ = [
        _local_worker("W01", "leader", Q_3OME, -12.8),
        _local_worker("W02", "leader", Q_3OME, -12.8),
        _local_worker("W03", "leader2", Q_CLOSE, -12.5),
        _local_worker("W04", "leader3", Q_CLOSE, -12.4),
        _local_worker("W05", "asp", ASPIRIN, -11.5),
    ]
    # Need exactly enough for N_WORKERS — pad with explore in helper.
    # Above is 5 locals → 5 explore to fill 10.
    resp = _plan_with_locals(locals_)
    out = enforce_max_locals_on_leader_scaffold(req, resp, max_locals=2)
    from docking_selection.fingerprints import Fingerprinter

    fp = Fingerprinter()
    leader_scaf = fp.scaffold(Q_3OME, generic=True)
    on_leader = [
        w
        for w in out.workers
        if w.mode == "local" and fp.scaffold(w.smiles, generic=True) == leader_scaf
    ]
    assert len(on_leader) <= 2
    assert out.meta.get("leader_scaffold_reassigned", 0) >= 1


def test_ensure_plateau_explore_floor_converts_leader_locals_first():
    req = _request(digest={"rounds_since_improvement": 4, "avoid_smarts": []})
    niches = NicheSlotsState(
        slots=[
            NicheSlot(
                slot_id="N1",
                seed_id="asp",
                smiles=ASPIRIN,
                best_dock=-11.5,
            )
        ]
    )
    req = req.model_copy(update={"niche_slots": niches})
    # Late-schedule style: 9 local + 1 explore (below escape floor).
    locals_ = [
        _local_worker("W01", "leader", Q_3OME, -12.8),
        _local_worker("W02", "leader", Q_3OME, -12.8),
        _local_worker("W03", "leader2", Q_CLOSE, -12.5),
        _local_worker("W04", "leader3", Q_CLOSE, -12.4),
        _local_worker("W05", "caf", CAFFEINE, -11.0),
        _local_worker("W06", "asp", ASPIRIN, -11.5, keep=["c1ccccc1"]),
        _local_worker("W07", "leader", Q_3OME, -12.8),
        _local_worker("W08", "leader", Q_3OME, -12.8),
        _local_worker("W09", "leader", Q_3OME, -12.8),
    ]
    resp = _plan_with_locals(locals_)
    assert sum(1 for w in resp.workers if w.mode == "explore") == 1
    out = ensure_plateau_explore_floor(req, resp)
    explore = [w for w in out.workers if w.mode == "explore"]
    assert len(explore) >= PLATEAU_EXPLORE_FLOOR
    assert out.round_spec.mix.explore >= PLATEAU_EXPLORE_FLOOR
    assert out.meta.get("plateau_explore_converted", 0) >= 2
    # Niche parent should remain local when floor can be met from leader locals.
    niche_locals = [
        w for w in out.workers if w.mode == "local" and w.seed_id == "asp"
    ]
    assert niche_locals
    assert all("escape explore" in (w.instruction or "").lower() for w in explore)


def test_enforce_plan_safety_applies_explore_floor_on_plateau():
    req = _request(digest={"rounds_since_improvement": 6, "avoid_smarts": []})
    locals_ = [
        _local_worker("W01", "leader", Q_3OME, -12.8),
        _local_worker("W02", "leader", Q_3OME, -12.8),
        _local_worker("W03", "leader2", Q_CLOSE, -12.5),
        _local_worker("W04", "leader3", Q_CLOSE, -12.4),
        _local_worker("W05", "asp", ASPIRIN, -11.5),
        _local_worker("W06", "caf", CAFFEINE, -11.0),
        _local_worker("W07", "leader", Q_3OME, -12.8),
        _local_worker("W08", "leader", Q_3OME, -12.8),
        _local_worker("W09", "leader", Q_3OME, -12.8),
    ]
    resp = _plan_with_locals(locals_)
    out = enforce_plan_safety(req, resp, max_locals_on_leader_scaffold=2)
    assert sum(1 for w in out.workers if w.mode == "explore") >= PLATEAU_EXPLORE_FLOOR


def test_strip_niche_keep_smarts():
    niches = NicheSlotsState(
        slots=[
            NicheSlot(
                slot_id="N1",
                seed_id="asp",
                smiles=ASPIRIN,
                best_dock=-11.5,
                rounds_since_improvement=0,
                admitted_round=1,
            )
        ]
    )
    resp = _plan_with_locals(
        [
            _local_worker("W01", "asp", ASPIRIN, -11.5, keep=["c1ccccc1"]),
            _local_worker("W02", "leader", Q_3OME, -12.8, keep=["c1ccccc1"]),
        ]
    )
    out = strip_niche_keep_smarts(resp, niches)
    by_id = {w.worker_id: w for w in out.workers}
    assert by_id["W01"].keep_smarts == []
    assert by_id["W02"].keep_smarts == ["c1ccccc1"]


def test_enforce_soft_smiles_cap_spreads_alternates():
    """Excess locals should not all pile onto one alternate SMILES (soft cap≈2)."""
    # Enough off-scaffold elites that soft cap=2 can be met without exhaustion.
    ibuprofen = "CC(C)Cc1ccc(C(C)C(=O)O)cc1"
    naphthalene = "c1ccc2ccccc2c1"
    req = _request(
        elite_pool=[
            {"seed_id": "leader", "smiles": Q_3OME, "dock": -12.8},
            {"seed_id": "asp", "smiles": ASPIRIN, "dock": -11.5},
            {"seed_id": "caf", "smiles": CAFFEINE, "dock": -11.0},
            {"seed_id": "ibu", "smiles": ibuprofen, "dock": -10.5},
            {"seed_id": "nap", "smiles": naphthalene, "dock": -10.0},
        ]
    )
    locals_ = [
        _local_worker("W01", "leader", Q_3OME, -12.8),
        _local_worker("W02", "leader", Q_3OME, -12.8),
        _local_worker("W03", "leader2", Q_CLOSE, -12.5),
        _local_worker("W04", "leader3", Q_CLOSE, -12.4),
        _local_worker("W05", "leader4", Q_CLOSE, -12.3),
        _local_worker("W06", "leader5", Q_CLOSE, -12.2),
        _local_worker("W07", "leader6", Q_CLOSE, -12.1),
        _local_worker("W08", "leader7", Q_CLOSE, -12.0),
    ]
    resp = _plan_with_locals(locals_)
    out = enforce_max_locals_on_leader_scaffold(
        req, resp, max_locals=2, max_locals_per_smiles=2
    )
    from docking_selection.fingerprints import Fingerprinter

    fp = Fingerprinter()
    leader_scaf = fp.scaffold(Q_3OME, generic=True)
    off = [
        w
        for w in out.workers
        if w.mode == "local" and fp.scaffold(w.smiles, generic=True) != leader_scaf
    ]
    assert len(off) >= 4
    counts: dict[str, int] = {}
    for w in off:
        counts[w.smiles] = counts.get(w.smiles, 0) + 1
    assert max(counts.values()) <= 2
    assert len(counts) >= 2
    assert "Multi-lineage" not in (off[0].instruction or "")
    assert out.meta.get("leader_scaffold_reassigned", 0) >= 1


def test_bind_local_instructions_rewrites_mismatch_and_blanket():
    of_pyr = "Cc1ccc2cc3c(c(-c4nn5c(-c6ncccc6F)nc(=O)n5o4)c2c1)CC1=C3C=CC=C(F)C1"
    cl_f = "Cc1ccc2cc3c(c(-c4nn5c(-c6ccc(Cl)nc6F)nc(=O)n5o4)c2c1)CC1=C3CC=C[C@@H]1C"
    locals_ = [
        WorkerPacket(
            worker_id="W01",
            seed_id="of",
            smiles=of_pyr,
            mode="local",
            dock=-15.3,
            instruction="Multi-lineage cap: reassigned off run-best scaffold; local SAR.",
            n_propose=N_PER_WORKER,
            sim_to_parent=(0.4, 0.7),
        ),
        WorkerPacket(
            worker_id="W02",
            seed_id="clf",
            smiles=cl_f,
            mode="local",
            dock=-14.7,
            instruction="Local SAR on oF-pyridine twin: F-migrate / aza.",
            n_propose=N_PER_WORKER,
            sim_to_parent=(0.4, 0.7),
        ),
        WorkerPacket(
            worker_id="W03",
            seed_id="of2",
            smiles=of_pyr,
            mode="local",
            dock=-15.3,
            instruction="Local SAR on oF-pyridine twin: keep oF-pyr contacts.",
            n_propose=N_PER_WORKER,
            sim_to_parent=(0.4, 0.7),
        ),
    ]
    resp = _plan_with_locals(locals_)
    out = bind_local_instructions_to_parents(resp)
    by_id = {w.worker_id: w for w in out.workers}
    assert "Multi-lineage" not in (by_id["W01"].instruction or "")
    assert "oF-pyridine" in (by_id["W01"].instruction or "") or "oF-pyr" in (
        by_id["W01"].instruction or ""
    )
    assert "Cl-pyridazine" in (by_id["W02"].instruction or "")
    # Matching chemotype text is preserved.
    assert by_id["W03"].instruction == locals_[2].instruction
    assert out.meta.get("local_instructions_rebound", 0) >= 2


def test_chemotype_tags_and_preferred_elites():
    of_pyr = "Cc1ccc2cc3c(c(-c4nn5c(-c6ncccc6F)nc(=O)n5o4)c2c1)CC1=C3C=CC=C(F)C1"
    cl_f = "Cc1ccc2cc3c(c(-c4nn5c(-c6ccc(Cl)nc6F)nc(=O)n5o4)c2c1)CC1=C3CC=C[C@@H]1C"
    open_ring = (
        "C=CC=C(F)CCCc1ccc2ccc(F)cc2c1-c1nn2c(-c3ccc(F)nc3C)nc(=O)n2o1"
    )
    assert tag_chemotype(of_pyr) == "of_pyr"
    assert tag_chemotype(cl_f) == "cl_pyridazine"
    assert tag_chemotype(open_ring) == "open_ring"
    assert instruction_matches_chemotype("Local SAR on Cl-pyridazine elite", "cl_pyridazine")
    pool = [
        EliteMolecule(seed_id="a", smiles=of_pyr, dock=-15.3),
        EliteMolecule(seed_id="b", smiles=cl_f, dock=-14.7),
        EliteMolecule(seed_id="c", smiles=open_ring, dock=-15.2),
        EliteMolecule(seed_id="d", smiles=ASPIRIN, dock=-11.0),
    ]
    preferred = chemotype_preferred_elites(pool)
    tags = {tag_chemotype(e.smiles) for e in preferred}
    assert "cl_pyridazine" in tags
    assert "of_pyr" in tags
    assert "open_ring" in tags
    # Cl-pyridazine comes first in niche priority.
    assert tag_chemotype(preferred[0].smiles) == "cl_pyridazine"


def test_team_generation_strips_niche_keep_smarts():
    worker = _local_worker("W01", "asp", ASPIRIN, -11.5, keep=["c1ccccc1"])
    req = worker_to_designer_request(
        worker,
        round_id="round_003",
        target="F2",
        soft_threshold=-14.0,
        global_avoid_smarts=[],
        mw=(200.0, 500.0),
        neighbors=[],
        strip_keep_smarts=True,
    )
    assert req.seed.keep_smarts == []


def test_objective_appears_in_prompt():
    req = _request(objective="strong_diverse_lineages", objective_prompt="many Murckos")
    text = render_user_prompt(req)
    assert "strong_diverse_lineages" in text
    assert "RUN OBJECTIVE" in text
    assert "many Murckos" in text


def test_lineage_summary_math(tmp_path):
    store = ExperimentStore(tmp_path / "state.sqlite")
    for rid in (1, 2, 3):
        config = SimpleNamespace(
            round_id=rid,
            target="F2",
            docking_budget=10,
            docking_budget_scope="round",
            to_dict=lambda rid=rid: {"round_id": rid, "target": "F2"},
        )
        store.initialize(config, {})

    def _dock(round_id: int, key: str, smiles: str, score: float):
        reserved = store.reserve(
            round_id,
            key,
            {"candidate_id": key, "canonical_smiles": smiles},
            10,
        )
        store.finish(
            key,
            {
                **reserved,
                "status": "completed",
                "measurement": {
                    "score": score,
                    "endpoint": "F2_docking_score",
                    "units": "kcal/mol",
                    "direction": "minimize",
                },
            },
        )

    _dock(1, "d1", Q_3OME, -12.0)
    _dock(1, "d2", Q_CLOSE, -12.2)
    _dock(2, "d3", ASPIRIN, -12.6)
    _dock(2, "d4", ASPIRIN, -12.7)
    _dock(3, "d5", CAFFEINE, -11.0)
    summary = lineage_summary(store, before_round=4, top_k=10)
    store.close()

    assert summary["n_successful_docks"] == 5
    assert summary["n_lineages"] >= 2
    assert summary["n_lineages_le_12_5"] >= 1
    assert summary["best_dock"] <= -12.6
    assert summary["leader_murcko"]
    assert 0 < summary["leader_dock_fraction"] <= 1
    assert all("trend" in row for row in summary["lineages"])


def test_memory_attach_includes_lineage_rollup(tmp_path, monkeypatch):
    from experiment_memory import retrieval

    store = ExperimentStore(tmp_path / "state.sqlite")
    config = SimpleNamespace(
        round_id=1,
        target="F2",
        docking_budget=5,
        docking_budget_scope="round",
        to_dict=lambda: {"round_id": 1, "target": "F2"},
    )
    store.initialize(config, {})
    reserved = store.reserve(
        1, "d1", {"candidate_id": "d1", "canonical_smiles": ASPIRIN}, 5
    )
    store.finish(
        "d1",
        {
            **reserved,
            "status": "completed",
            "measurement": {"score": -12.6, "endpoint": "F2", "units": "kcal/mol"},
        },
    )

    monkeypatch.setattr(
        retrieval,
        "experiment_history",
        lambda *a, **k: [
            {
                "round_id": 1,
                "candidate_id": "d1",
                "parent_id": "p",
                "mode": "local",
                "docking_status": "completed",
                "docking_score": -12.6,
            }
        ],
    )
    req = _request()
    updated = attach_memory_to_planner_request(req, store, before_round=2, enabled=True)
    store.close()
    assert updated.lineage_summary is not None
    assert updated.lineage_summary["n_successful_docks"] >= 1
    assert "Lineage rollup" in (updated.optional_trajectory_hint.note or "")


def test_strategist_diversify_when_leader_dominates():
    req = _request(
        lineage_summary={
            "n_lineages": 2,
            "n_lineages_le_12_5": 1,
            "n_lineages_le_13": 0,
            "leader_murcko": "leader_scaf",
            "leader_dock_fraction": 0.85,
            "best_dock": -12.8,
            "lineages": [
                {
                    "murcko": "leader_scaf",
                    "best_dock": -12.8,
                    "n_docked": 20,
                    "fraction_of_all_docks": 0.85,
                    "trend": "flat",
                    "rounds_since_lineage_improve": 2,
                },
                {
                    "murcko": "other_scaf",
                    "best_dock": -11.5,
                    "n_docked": 4,
                    "fraction_of_all_docks": 0.15,
                    "trend": "improving",
                    "rounds_since_lineage_improve": 0,
                },
            ],
        }
    )
    decision = decide_strategy(req)
    assert decision.stance == "diversify"
    assert decision.knob_deltas is not None
    assert decision.knob_deltas.max_locals_on_leader_scaffold == 1


def test_strategist_exploit_improving_champ():
    req = _request(
        lineage_summary={
            "n_lineages": 4,
            "n_lineages_le_12_5": 3,
            "n_lineages_le_13": 0,
            "leader_murcko": "a",
            "leader_dock_fraction": 0.3,
            "best_dock": -12.9,
            "lineages": [
                {
                    "murcko": "a",
                    "best_dock": -12.9,
                    "n_docked": 5,
                    "fraction_of_all_docks": 0.3,
                    "trend": "improving",
                    "rounds_since_lineage_improve": 0,
                },
                {
                    "murcko": "b",
                    "best_dock": -12.6,
                    "n_docked": 4,
                    "fraction_of_all_docks": 0.25,
                    "trend": "flat",
                    "rounds_since_lineage_improve": 2,
                },
                {
                    "murcko": "c",
                    "best_dock": -12.55,
                    "n_docked": 4,
                    "fraction_of_all_docks": 0.25,
                    "trend": "stalled",
                    "rounds_since_lineage_improve": 5,
                },
            ],
        }
    )
    decision = decide_strategy(req)
    assert decision.stance == "exploit_lineage"
    assert decision.focus_lineage_ids == ["a"]


def test_strategist_deep_exploit_stalled_champs_on_high_rsi():
    """Phase B: n_le≥3 + RSI≥10 → exploit best ≤−12.5 even if stalled."""
    req = _request(
        digest={
            "rounds_since_improvement": 40,
            "best_dock_so_far": -13.0,
            "avoid_smarts": [],
        },
        lineage_summary={
            "n_lineages": 5,
            "n_lineages_le_12_5": 3,
            "n_lineages_le_13": 1,
            "leader_murcko": "champ",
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
                {
                    "murcko": "weak",
                    "best_dock": -11.0,
                    "n_docked": 40,
                    "fraction_of_all_docks": 0.50,
                    "trend": "flat",
                    "rounds_since_lineage_improve": 5,
                },
            ],
        },
    )
    assert should_deep_exploit(req) is True
    decision = decide_strategy(req)
    assert decision.stance == "exploit_lineage"
    assert decision.focus_lineage_ids[0] == "champ"
    assert "Deep exploit" in decision.rationale
    assert decision.knob_deltas is not None
    assert decision.knob_deltas.max_locals_on_leader_scaffold == 3


def test_strategist_phase_a_still_diversifies_few_strong_even_high_rsi():
    req = _request(
        digest={"rounds_since_improvement": 50, "avoid_smarts": []},
        lineage_summary={
            "n_lineages": 2,
            "n_lineages_le_12_5": 1,
            "leader_murcko": "only",
            "leader_dock_fraction": 0.4,
            "best_dock": -12.8,
            "lineages": [
                {
                    "murcko": "only",
                    "best_dock": -12.8,
                    "n_docked": 10,
                    "fraction_of_all_docks": 0.4,
                    "trend": "stalled",
                    "rounds_since_lineage_improve": 30,
                },
                {
                    "murcko": "other",
                    "best_dock": -11.2,
                    "n_docked": 8,
                    "fraction_of_all_docks": 0.3,
                    "trend": "improving",
                    "rounds_since_lineage_improve": 0,
                },
            ],
        },
    )
    assert should_deep_exploit(req) is False
    assert decide_strategy(req).stance == "diversify"


def test_soft_diversify_overridden_during_deep_exploit():
    from strategy_planner.strategist import run_strategist

    req = _request(
        digest={
            "rounds_since_improvement": 40,
            "best_dock_so_far": -13.0,
            "avoid_smarts": [],
        },
        lineage_summary={
            "n_lineages_le_12_5": 3,
            "leader_dock_fraction": 0.1,
            "best_dock": -13.0,
            "lineages": [
                {
                    "murcko": "champ",
                    "best_dock": -13.0,
                    "n_docked": 5,
                    "fraction_of_all_docks": 0.1,
                    "trend": "stalled",
                    "rounds_since_lineage_improve": 20,
                },
                {
                    "murcko": "b",
                    "best_dock": -12.7,
                    "n_docked": 4,
                    "fraction_of_all_docks": 0.08,
                    "trend": "flat",
                    "rounds_since_lineage_improve": 8,
                },
                {
                    "murcko": "c",
                    "best_dock": -12.55,
                    "n_docked": 4,
                    "fraction_of_all_docks": 0.07,
                    "trend": "stalled",
                    "rounds_since_lineage_improve": 12,
                },
            ],
        },
    )
    locals_ = [_local_worker("W01", "leader", Q_3OME, -13.0)]
    resp = _plan_with_locals(locals_)
    soft_instr = (
        "Edit the champ elite with Me/F on the outer aryl; preserve core; stay in-limit."
    )
    resp = resp.model_copy(
        update={
            "meta": {
                **(resp.meta or {}),
                "soft_knob_proposal": {
                    "stance": "diversify",
                    "focus_lineage_ids": [],
                    "avoid_lineage_ids": ["champ"],
                    "knob_deltas": {"max_locals_on_leader_scaffold": 1},
                    "worker_instructions": {"W01": soft_instr},
                    "rationale": "soft wants wander",
                    "source": "llm_soft_knob",
                },
            }
        }
    )
    _, out, decision = run_strategist(req, resp)
    assert decision.stance == "exploit_lineage"
    assert decision.source == "rules"
    assert decision.focus_lineage_ids[0] == "champ"
    assert "overrode soft diversify" in decision.rationale
    assert out.meta["strategy_decision"]["stance"] == "exploit_lineage"
    # Stance overridden, but soft Designer advice still applied.
    assert decision.worker_instructions is not None
    assert "outer aryl" in decision.worker_instructions["W01"]
    w01 = next(w for w in out.workers if w.worker_id == "W01")
    assert "outer aryl" in (w01.instruction or "")


def test_soft_exploit_overridden_on_escape_keeps_worker_instructions():
    from strategy_planner.strategist import run_strategist

    req = PlannerRequest.model_validate(
        {
            "round_id": "r20",
            "round_index": 20,
            "human_objective": {
                "target": "F2",
                "goal": "beat -14",
                "soft_threshold": -14.0,
            },
            "budgets": {
                "max_propose": 50,
                "max_dock_k": 10,
                "max_rounds": 100,
                "rounds_remaining": 80,
            },
            "elite_pool": [
                {
                    "seed_id": "leader",
                    "smiles": Q_3OME,
                    "dock": -13.8,
                    "scaffold_id": "hit_family",
                }
            ],
            "digest": {
                "rounds_since_improvement": 5,
                "best_dock_so_far": -13.8,
                "avoid_smarts": [],
            },
            "lineage_summary": {
                "n_lineages_le_12_5": 4,
                "leader_dock_fraction": 0.2,
                "best_dock": -13.8,
                "lineages": [
                    {
                        "murcko": "hit_family",
                        "best_dock": -13.8,
                        "n_docked": 10,
                        "fraction_of_all_docks": 0.2,
                        "trend": "stalled",
                        "rounds_since_lineage_improve": 5,
                    }
                ],
            },
            "objective": "strong_diverse_lineages",
            "campaign_mode_enabled": False,
        }
    )
    locals_ = [_local_worker("W01", "leader", Q_3OME, -13.8)]
    resp = _plan_with_locals(locals_)
    soft_instr = (
        "Swap the para-fluoro for methoxy on this elite; keep oxadiazole; stay in-limit."
    )
    resp = resp.model_copy(
        update={
            "meta": {
                **(resp.meta or {}),
                "soft_knob_proposal": {
                    "stance": "exploit_lineage",
                    "focus_lineage_ids": ["hit_family"],
                    "avoid_lineage_ids": [],
                    "knob_deltas": {"max_locals_on_leader_scaffold": 3},
                    "worker_instructions": {"W01": soft_instr},
                    "rationale": "soft wants grind",
                    "source": "llm_soft_knob",
                },
            }
        }
    )
    _, out, decision = run_strategist(req, resp)
    assert decision.stance == "diversify"
    assert "overrode soft exploit" in decision.rationale
    assert decision.worker_instructions is not None
    assert "para-fluoro" in decision.worker_instructions["W01"]
    w01 = next(w for w in out.workers if w.worker_id == "W01")
    assert "para-fluoro" in (w01.instruction or "")
    flags = out.meta["designer_prompt_flags"]
    assert flags["soft_worker_instructions_hits"] >= 1


def _phase_b_lineage_summary() -> dict:
    return {
        "n_lineages_le_12_5": 3,
        "leader_dock_fraction": 0.1,
        "best_dock": -13.0,
        "lineages": [
            {
                "murcko": "champ",
                "best_dock": -13.0,
                "n_docked": 5,
                "fraction_of_all_docks": 0.1,
                "trend": "stalled",
                "rounds_since_lineage_improve": 20,
            },
            {
                "murcko": "b",
                "best_dock": -12.7,
                "n_docked": 4,
                "fraction_of_all_docks": 0.08,
                "trend": "flat",
                "rounds_since_lineage_improve": 8,
            },
            {
                "murcko": "c",
                "best_dock": -12.55,
                "n_docked": 4,
                "fraction_of_all_docks": 0.07,
                "trend": "stalled",
                "rounds_since_lineage_improve": 12,
            },
        ],
    }


def test_soft_exploit_empty_focus_filled_during_phase_b():
    from strategy_planner.strategist import run_strategist

    req = _request(
        digest={
            "rounds_since_improvement": 40,
            "best_dock_so_far": -13.0,
            "avoid_smarts": [],
        },
        lineage_summary=_phase_b_lineage_summary(),
    )
    locals_ = [_local_worker("W01", "leader", Q_3OME, -13.0)]
    resp = _plan_with_locals(locals_)
    resp = resp.model_copy(
        update={
            "meta": {
                **(resp.meta or {}),
                "soft_knob_proposal": {
                    "stance": "exploit_lineage",
                    "focus_lineage_ids": [],
                    "avoid_lineage_ids": [],
                    "knob_deltas": {
                        "max_locals_on_leader_scaffold": 1,
                        "backtrack_max_fraction": 0.85,
                    },
                    "rationale": "soft exploit without focus",
                    "source": "llm_soft_knob",
                },
            }
        }
    )
    _, _, decision = run_strategist(req, resp)
    assert decision.stance == "exploit_lineage"
    assert decision.source == "llm_soft_knob"
    assert decision.focus_lineage_ids[0] == "champ"
    assert decision.knob_deltas is not None
    assert decision.knob_deltas.max_locals_on_leader_scaffold == 3
    assert decision.knob_deltas.backtrack_max_fraction == 0.45
    assert "filled empty exploit focus" in decision.rationale
    assert "clamped Phase B knobs" in decision.rationale


def test_soft_knob_proposal_preferred_over_rules():
    from strategy_planner.strategist import run_strategist

    req = _request(
        lineage_summary={
            "n_lineages_le_12_5": 0,
            "leader_dock_fraction": 0.9,
            "lineages": [],
        }
    )
    locals_ = [_local_worker("W01", "leader", Q_3OME, -12.8)]
    resp = _plan_with_locals(locals_)
    resp = resp.model_copy(
        update={
            "meta": {
                **(resp.meta or {}),
                "soft_knob_proposal": {
                    "stance": "exploit_lineage",
                    "focus_lineage_ids": [],
                    "avoid_lineage_ids": [],
                    "knob_deltas": {"max_locals_on_leader_scaffold": 3},
                    "rationale": "LLM override",
                    "source": "llm_soft_knob",
                },
            }
        }
    )
    tuned, out, decision = run_strategist(req, resp)
    assert decision.stance == "exploit_lineage"
    assert decision.source == "llm_soft_knob"
    assert tuned.max_locals_on_leader_scaffold == 3
    assert out.meta["strategy_decision"]["stance"] == "exploit_lineage"


def test_run_strategist_attaches_meta():
    req = _request(
        lineage_summary={
            "n_lineages_le_12_5": 0,
            "leader_dock_fraction": 0.9,
            "lineages": [
                {
                    "murcko": "x",
                    "best_dock": -11.0,
                    "fraction_of_all_docks": 0.9,
                    "trend": "stalled",
                    "rounds_since_lineage_improve": 4,
                }
            ],
        }
    )
    locals_ = [
        _local_worker("W01", "leader", Q_3OME, -12.8),
        _local_worker("W02", "leader", Q_3OME, -12.8),
        _local_worker("W03", "asp", ASPIRIN, -11.5),
    ]
    resp = _plan_with_locals(locals_)
    _tuned_req, out, decision = run_strategist(req, resp)
    assert out.meta.get("strategy_decision", {}).get("stance") == decision.stance
    assert decision.stance == "diversify"
