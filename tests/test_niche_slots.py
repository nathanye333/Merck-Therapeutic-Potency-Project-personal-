"""Sticky niche-local parent assignment."""

from __future__ import annotations

from strategy_planner.niche_slots import (
    far_from_run_best_elites,
    high_qed_elites,
    load_niche_slots,
    qed_of,
    update_niche_slots,
    write_niche_slots,
)
from strategy_planner.rules import (
    PLATEAU_MIX,
    QED_NICHE_LOCAL_INSTRUCTION,
    rules_planner,
)
from strategy_planner.schemas import EliteMolecule, NicheSlotsState, PlannerRequest, schedule_mode_counts


ASPIRIN = "CC(=O)Oc1ccccc1C(=O)O"
CAFFEINE = "Cn1cnc2c1c(=O)n(C)c(=O)n2C"
SULFONAMIDE = "Cc1ccc(cc1)S(=O)(=O)Nc1ccccc1"
Q_3OME = "COc1cccc(Nc2ncnc3ccccc23)c1"
# Compact druglike-ish; typically higher QED than greasy polyaromatics.
IBUPROFEN = "CC(C)Cc1ccc(C(C)C(=O)O)cc1"
PROPRANOLOL = "CC(C)NCC(O)COc1cccc2ccccc12"


def _elites():
    return [
        EliteMolecule(seed_id="best", smiles=Q_3OME, dock=-12.0),
        EliteMolecule(seed_id="asp", smiles=ASPIRIN, dock=-10.5),
        EliteMolecule(seed_id="caf", smiles=CAFFEINE, dock=-10.0),
        EliteMolecule(seed_id="sul", smiles=SULFONAMIDE, dock=-9.5),
    ]


def test_far_from_run_best_excludes_leader_and_near_analogs():
    ranked = far_from_run_best_elites(_elites(), max_sim_to_leader=0.70)
    ids = [e.seed_id for e, _ in ranked]
    assert "best" not in ids
    assert set(ids) >= {"asp", "caf", "sul"}
    # Better dock first among niches.
    assert ids[0] == "asp"


def test_update_niche_slots_prefers_basin_parents_for_empty_seats():
    from strategy_planner.schemas import EliteMolecule

    # Only a leader elite — no far elites to fill niches.
    pool = [
        EliteMolecule(seed_id="leader", smiles="CCO", dock=-12.0),
    ]
    preferred = [
        EliteMolecule(seed_id="basin_01", smiles="c1ccccc1N", dock=-10.0),
        EliteMolecule(seed_id="basin_02", smiles="CC(=O)Oc1ccccc1C(=O)O", dock=-9.5),
    ]
    state = update_niche_slots(
        None,
        pool,
        n_slots=2,
        preferred_parents=preferred,
        max_similarity_to_leader=0.99,
        round_index=3,
    )
    assert len(state.slots) >= 1
    assert {s.seed_id for s in state.slots} <= {"basin_01", "basin_02"}


def test_update_niche_slots_sticky_until_plateau(tmp_path):
    pool = _elites()
    state = update_niche_slots(None, pool, n_slots=2, patience=4, round_index=0)
    assert len(state.slots) == 2
    first_ids = [s.seed_id for s in state.slots]
    assert first_ids[0] == "asp"

    # Same pool, no improvement → rounds_since_improvement increments; still sticky.
    again = update_niche_slots(state, pool, n_slots=2, patience=4, round_index=1)
    assert [s.seed_id for s in again.slots] == first_ids
    assert again.slots[0].rounds_since_improvement == 1

    # Improve aspirin niche dock via a better same-scaffold analog (salicylic acid).
    improved = list(pool)
    improved.append(EliteMolecule(seed_id="sal", smiles="O=C(O)c1ccccc1O", dock=-11.0))
    refreshed = update_niche_slots(again, improved, n_slots=2, patience=4, round_index=2)
    assert refreshed.slots[0].seed_id == "sal"
    assert refreshed.slots[0].rounds_since_improvement == 0
    assert refreshed.slots[0].best_dock == -11.0

    # Exhaust patience → slot replaced/dropped and refilled.
    stalled = NicheSlotsState(
        slots=[
            refreshed.slots[0].model_copy(update={"rounds_since_improvement": 3, "best_dock": -11.0}),
            refreshed.slots[1],
        ],
        patience=4,
        max_similarity_to_leader=0.70,
        round_index=2,
    )
    after = update_niche_slots(stalled, improved, n_slots=2, patience=4, round_index=3)
    # Plateaued sal niche is dropped (may refill fresh with rsi=0); no slot keeps rsi>=patience.
    assert len(after.slots) == 2
    assert all(s.rounds_since_improvement < 4 for s in after.slots)
    assert all(
        s.rounds_since_improvement == 0
        for s in after.slots
        if s.seed_id == "sal"
    )

    path = tmp_path / "niche_slots.json"
    write_niche_slots(path, after)
    loaded = load_niche_slots(path)
    assert loaded is not None
    assert loaded.model_dump() == after.model_dump()


def test_rules_planner_emits_niche_locals_not_diverse():
    req = PlannerRequest.model_validate({
        "round_id": "r1",
        "round_index": 0,
        "human_objective": {"target": "F2", "goal": "lower dockstring score"},
        "budgets": {
            "max_propose": 50,
            "max_dock_k": 8,
            "max_rounds": 30,
            "rounds_remaining": 30,
        },
        "elite_pool": [e.model_dump() for e in _elites()],
        "digest": {"rounds_since_improvement": 0, "avoid_smarts": []},
    })
    plan = rules_planner(req)
    assert plan.round_spec.mix == schedule_mode_counts(0)
    assert plan.round_spec.mix.diverse == 0
    assert all(w.mode != "diverse" for w in plan.workers)
    assert plan.meta["n_niche_local"] >= 1
    niche_ids = {s["seed_id"] for s in plan.meta["niche_slots"]["slots"]}
    local = [w for w in plan.workers if w.mode == "local"]
    assert niche_ids <= {w.seed_id for w in local}
    assert "best" not in niche_ids


def test_plateau_mix_has_no_diverse():
    assert PLATEAU_MIX.diverse == 0
    assert PLATEAU_MIX.local + PLATEAU_MIX.explore == 10


def test_high_qed_elites_filters_and_ranks():
    greasy = EliteMolecule(
        seed_id="greasy",
        smiles="CCCCCCCCCCCCCCCCCC(=O)O",
        dock=-14.0,
    )
    high = EliteMolecule(seed_id="ibu", smiles=IBUPROFEN, dock=-9.0)
    mid = EliteMolecule(seed_id="pro", smiles=PROPRANOLOL, dock=-10.0)
    ranked = high_qed_elites(
        [greasy, high, mid],
        qed_floor=0.55,
        exclude_seed_ids={"greasy"},
    )
    ids = [e.seed_id for e, _ in ranked]
    assert "greasy" not in ids
    assert set(ids) <= {"ibu", "pro"}
    assert all(q >= 0.55 for _, q in ranked)
    # Better dock first among high-QED.
    if len(ranked) >= 2:
        assert ranked[0][0].dock <= ranked[1][0].dock


def test_update_niche_slots_reserves_qed_seats():
    leader = EliteMolecule(
        seed_id="leader",
        smiles="Cc1ccc2cc3c(ccc2c1)cccc3",  # low-ish QED polycycle
        dock=-12.0,
    )
    high_a = EliteMolecule(seed_id="ibu", smiles=IBUPROFEN, dock=-8.5)
    high_b = EliteMolecule(seed_id="asp", smiles=ASPIRIN, dock=-8.0)
    far = EliteMolecule(seed_id="caf", smiles=CAFFEINE, dock=-9.0)
    pool = [leader, high_a, high_b, far]
    # Sanity: at least one high-QED molecule clears the floor.
    assert any((qed_of(e.smiles) or 0) >= 0.55 for e in (high_a, high_b))

    state = update_niche_slots(
        None,
        pool,
        n_slots=3,
        n_qed_slots=2,
        qed_floor=0.55,
        max_similarity_to_leader=0.70,
        round_index=1,
    )
    kinds = [s.kind for s in state.slots]
    assert kinds.count("qed") >= 1
    assert all(s.kind != "qed" or (s.qed is not None and s.qed >= 0.55) for s in state.slots)
    assert "leader" not in {s.seed_id for s in state.slots}


def test_diversity_niches_respect_qed_floor():
    """Greasy far-from-leader parents must not occupy diversity seats when floored."""
    leader = EliteMolecule(
        seed_id="leader",
        smiles=IBUPROFEN,
        dock=-9.5,
    )
    greasy = EliteMolecule(
        seed_id="greasy",
        smiles="CCCCCCCCCCCCCCCCCCCC(=O)O",  # QED ~0.27
        dock=-15.0,
    )
    ok = EliteMolecule(seed_id="asp", smiles=ASPIRIN, dock=-9.0)
    assert (qed_of(greasy.smiles) or 0) < 0.55
    assert (qed_of(ok.smiles) or 0) >= 0.55
    state = update_niche_slots(
        None,
        [leader, greasy, ok],
        n_slots=2,
        n_qed_slots=0,
        diversity_qed_floor=0.55,
        max_similarity_to_leader=0.99,
        round_index=1,
    )
    ids = {s.seed_id for s in state.slots}
    assert "greasy" not in ids
    assert "asp" in ids
    assert all(s.qed is not None and s.qed >= 0.55 for s in state.slots)


def test_qed_niches_stay_sticky_when_patience_exhausted_without_refill():
    """Patience alone must not empty both QED seats when no better refill exists."""
    leader = EliteMolecule(
        seed_id="leader",
        smiles="Cc1ccc2cc3c(ccc2c1)cccc3",
        dock=-12.0,
    )
    high_a = EliteMolecule(seed_id="ibu", smiles=IBUPROFEN, dock=-8.5)
    high_b = EliteMolecule(seed_id="asp", smiles=ASPIRIN, dock=-8.0)
    pool = [leader, high_a, high_b]
    state = update_niche_slots(
        None,
        pool,
        n_slots=2,
        n_qed_slots=2,
        qed_floor=0.55,
        patience=2,
        max_similarity_to_leader=0.99,
        round_index=0,
    )
    assert len([s for s in state.slots if s.kind == "qed"]) == 2
    stalled = NicheSlotsState(
        slots=[
            s.model_copy(update={"rounds_since_improvement": 1, "best_dock": s.best_dock})
            for s in state.slots
        ],
        patience=2,
        max_similarity_to_leader=0.99,
        round_index=1,
        qed_floor=0.55,
    )
    after = update_niche_slots(
        stalled,
        pool,
        n_slots=2,
        n_qed_slots=2,
        qed_floor=0.55,
        patience=2,
        max_similarity_to_leader=0.99,
        round_index=2,
    )
    qed_after = [s for s in after.slots if s.kind == "qed"]
    assert len(qed_after) == 2
    assert all(s.rounds_since_improvement < 2 for s in qed_after)


def test_rules_planner_emits_qed_niche_instruction():
    elites = [
        EliteMolecule(seed_id="best", smiles=Q_3OME, dock=-12.0),
        EliteMolecule(seed_id="ibu", smiles=IBUPROFEN, dock=-8.8),
        EliteMolecule(seed_id="asp", smiles=ASPIRIN, dock=-8.2),
        EliteMolecule(seed_id="caf", smiles=CAFFEINE, dock=-9.0),
    ]
    req = PlannerRequest.model_validate({
        "round_id": "r1",
        "round_index": 2,
        "human_objective": {
            "target": "F2",
            "goal": "minimize f = F2 + 10*(1-QED)",
            "soft_threshold": -9.5,
        },
        "budgets": {
            "max_propose": 50,
            "max_dock_k": 8,
            "max_rounds": 30,
            "rounds_remaining": 28,
        },
        "elite_pool": [e.model_dump() for e in elites],
        "digest": {"rounds_since_improvement": 0, "avoid_smarts": []},
        "objective": "strong_diverse_lineages",
        "objective_prompt": "QED-pen / f2_qed_pen: minimize f = F2 + 10*(1-QED)",
        "qed_niche_slots": 2,
        "qed_niche_floor": 0.55,
    })
    plan = rules_planner(req)
    assert plan.meta.get("n_qed_niche_local", 0) >= 1
    qed_workers = [
        w for w in plan.workers
        if w.instruction == QED_NICHE_LOCAL_INSTRUCTION
    ]
    assert qed_workers
    assert all("High-QED" in (w.instruction or "") for w in qed_workers)
