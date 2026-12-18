"""Soft incubate explore parents + lineage RSI seat weights."""

from __future__ import annotations

from strategy_planner.enforce import (
    enforce_lineage_rsi_seat_decay,
    enforce_max_locals_on_leader_scaffold,
    enforce_plan_safety,
    ensure_champion_local_seat,
    reserve_incubate_local_seats,
)
from strategy_planner.incubate_parents import (
    lineage_decay_weight,
    lineage_effort_weight,
    lineage_rsi_weight,
    select_incubate_parents,
    update_incubate_state,
)
from strategy_planner.schemas import (
    Budgets,
    EliteMolecule,
    HumanObjective,
    ModeCounts,
    NoveltyPolicy,
    PlannerRequest,
    PlannerResponse,
    RoundSpec,
    WorkerPacket,
)


def test_lineage_rsi_weight_halves_and_hard_stops():
    assert lineage_rsi_weight(0, half_life=8.0, hard_patience=20) == 1.0
    w8 = lineage_rsi_weight(8, half_life=8.0, hard_patience=20)
    assert abs(w8 - 0.5) < 1e-9
    assert lineage_rsi_weight(20, half_life=8.0, hard_patience=20) == 0.0
    assert lineage_rsi_weight(25, half_life=8.0, hard_patience=20) == 0.0


def test_lineage_effort_and_hybrid_decay():
    assert lineage_effort_weight(0, half_life=24.0, hard_cap=64) == 1.0
    w24 = lineage_effort_weight(24, half_life=24.0, hard_cap=64)
    assert abs(w24 - 0.5) < 1e-9
    assert lineage_effort_weight(64, half_life=24.0, hard_cap=64) == 0.0
    # Fresh RSI but heavily sprayed → product << 1.
    hybrid = lineage_decay_weight(
        0,
        24,
        rsi_half_life=5.0,
        rsi_hard_patience=12,
        dock_half_life=24.0,
        dock_hard_cap=64,
    )
    assert abs(hybrid - 0.5) < 1e-9
    # Stale RSI × low effort still decays via time.
    hybrid_stale = lineage_decay_weight(
        5,
        0,
        rsi_half_life=5.0,
        rsi_hard_patience=12,
        dock_half_life=24.0,
        dock_hard_cap=64,
    )
    assert abs(hybrid_stale - 0.5) < 1e-9


def test_select_incubate_on_soft_dock_qed_and_near_best():
    ranking = [
        {
            "candidate_id": "ex1",
            "smiles": "Cc1ccccc1",
            "score": -9.2,
            "raw_docking_score": -9.8,
            "qed": 0.80,
            "mode": "explore",
        },
        {
            "candidate_id": "ex_weak",
            "smiles": "CCO",
            "score": -6.0,
            "raw_docking_score": -7.0,
            "qed": 0.90,
            "mode": "explore",
        },
        {
            "candidate_id": "loc1",
            "smiles": "CCN",
            "score": -9.4,
            "raw_docking_score": -10.0,
            "qed": 0.80,
            "mode": "local",
        },
    ]
    parents = select_incubate_parents(
        ranking,
        run_best=-9.56,
        dock_ceil=-9.5,
        qed_floor=0.75,
        f_margin=0.5,
        max_parents=4,
        explore_only=True,
    )
    ids = {p.seed_id for p in parents}
    assert "ex1" in ids  # f=-9.2 within run_best+0.5
    assert "loc1" not in ids  # explore_only
    assert "ex_weak" not in ids
    assert all((p.short_label or "").startswith("incubate:") for p in parents)


def test_incubate_ttl_ages_and_drops(tmp_path):
    path = tmp_path / "incubate_parents.json"
    promo = [
        EliteMolecule(
            seed_id="a",
            smiles="Cc1ccccc1",
            dock=-9.2,
            mode="explore",
            short_label="incubate:soft",
        )
    ]
    active = update_incubate_state(path, promo, round_index=10, ttl_rounds=2)
    assert len(active) == 1
    active = update_incubate_state(path, [], round_index=11, ttl_rounds=2)
    assert len(active) == 1
    active = update_incubate_state(path, [], round_index=12, ttl_rounds=2)
    assert active == []


def _request_with_elites(elites, lineage_summary=None):
    return PlannerRequest(
        round_id="r2",
        round_index=2,
        human_objective=HumanObjective(target="F2", soft_threshold=-12.5),
        budgets=Budgets(
            max_propose=50, max_dock_k=50, max_rounds=100, rounds_remaining=98
        ),
        elite_pool=elites,
        lineage_summary=lineage_summary,
        n_workers=4,
        n_per_worker=2,
    )


def _local(wid, seed_id, smiles, dock, instruction="local SAR"):
    return WorkerPacket(
        worker_id=wid,
        seed_id=seed_id,
        smiles=smiles,
        mode="local",
        dock=dock,
        instruction=instruction,
        n_propose=2,
        sim_to_parent=(0.4, 0.7),
    )


def test_reserve_incubate_local_seats_forces_parents():
    incubate = EliteMolecule(
        seed_id="inc1",
        smiles="Cc1ccccc1",
        dock=-9.2,
        mode="explore",
        short_label="incubate:pareto",
    )
    other = EliteMolecule(seed_id="lead", smiles="c1ccccc1", dock=-9.5)
    request = _request_with_elites([incubate, other])
    response = PlannerResponse(
        round_id="r2",
        stop=False,
        round_spec=RoundSpec(
            n_propose=8,
            mix=ModeCounts(local=1, diverse=0, explore=3),
            dock_k=8,
            novelty=NoveltyPolicy(),
        ),
        workers=[
            _local("w0", "lead", "c1ccccc1", -9.5, "grind leader"),
            WorkerPacket(
                worker_id="w1", mode="explore", instruction="escape", n_propose=2
            ),
            WorkerPacket(
                worker_id="w2", mode="explore", instruction="escape", n_propose=2
            ),
            WorkerPacket(
                worker_id="w3", mode="explore", instruction="escape", n_propose=2
            ),
        ],
        rationale_short="test",
        meta={},
    )
    out = reserve_incubate_local_seats(request, response, reserved_seats=2)
    incubate_locals = [
        w for w in out.workers if w.mode == "local" and w.smiles == incubate.smiles
    ]
    assert len(incubate_locals) >= 1
    assert out.meta.get("incubate_locals_forced", 0) >= 1
    assert all(w.sim_to_parent is not None for w in incubate_locals)


def test_lineage_rsi_decay_moves_off_hard_stalled(monkeypatch):
    from strategy_planner import enforce as enforce_mod

    def fake_scaffold(smiles, fingerprinter=None):
        return {"OLD": "murcko_old", "NEW": "murcko_new", "INC": "murcko_inc"}.get(
            smiles, smiles
        )

    monkeypatch.setattr(enforce_mod, "_scaffold", fake_scaffold)

    # Champion is NEW (−9.5); stalled OLD must not be run-best or champion-aware
    # RSI protection would keep it.
    stalled = EliteMolecule(seed_id="old", smiles="OLD", dock=-8.5)
    fresh = EliteMolecule(seed_id="new", smiles="NEW", dock=-9.5)
    incubate = EliteMolecule(
        seed_id="inc",
        smiles="INC",
        dock=-9.1,
        mode="explore",
        short_label="incubate:soft",
    )
    request = _request_with_elites(
        [stalled, fresh, incubate],
        lineage_summary={
            "lineages": [
                {"murcko": "murcko_old", "rounds_since_lineage_improve": 25},
                {"murcko": "murcko_new", "rounds_since_lineage_improve": 1},
                {"murcko": "murcko_inc", "rounds_since_lineage_improve": 0},
            ]
        },
    )
    response = PlannerResponse(
        round_id="r2",
        stop=False,
        round_spec=RoundSpec(
            n_propose=4,
            mix=ModeCounts(local=2, diverse=0, explore=0),
            dock_k=4,
            novelty=NoveltyPolicy(),
        ),
        workers=[
            _local("w0", "old", "OLD", -8.5, "stalled"),
            _local("w1", "old", "OLD", -8.5, "stalled"),
        ],
        rationale_short="test",
        meta={},
    )
    out = enforce_lineage_rsi_seat_decay(
        request, response, half_life=8.0, hard_patience=20
    )
    assert out.meta.get("lineage_rsi_reassigned", 0) >= 1
    assert all(w.smiles != "OLD" for w in out.workers if w.mode == "local")


def test_reserve_incubate_does_not_steal_champion_seat():
    incubate = EliteMolecule(
        seed_id="inc1",
        smiles="Cc1ccccc1",
        dock=-9.2,
        mode="explore",
        short_label="incubate:pareto",
    )
    champion = EliteMolecule(seed_id="champ", smiles="c1ccccc1", dock=-9.8)
    request = _request_with_elites([incubate, champion])
    response = PlannerResponse(
        round_id="r2",
        stop=False,
        round_spec=RoundSpec(
            n_propose=6,
            mix=ModeCounts(local=1, diverse=0, explore=2),
            dock_k=6,
            novelty=NoveltyPolicy(),
        ),
        workers=[
            _local("w0", "champ", "c1ccccc1", -9.8, "grind champion"),
            WorkerPacket(
                worker_id="w1", mode="explore", instruction="escape", n_propose=2
            ),
            WorkerPacket(
                worker_id="w2", mode="explore", instruction="escape", n_propose=2
            ),
        ],
        rationale_short="test",
        meta={},
    )
    out = reserve_incubate_local_seats(request, response, reserved_seats=2)
    assert any(w.mode == "local" and w.smiles == champion.smiles for w in out.workers)
    assert any(w.mode == "local" and w.smiles == incubate.smiles for w in out.workers)


def test_ensure_champion_local_seat_forces_missing_peak():
    champion = EliteMolecule(seed_id="champ", smiles="c1ccccc1", dock=-9.8)
    other = EliteMolecule(
        seed_id="inc1",
        smiles="Cc1ccccc1",
        dock=-9.0,
        mode="explore",
        short_label="incubate:soft",
    )
    request = _request_with_elites([champion, other])
    response = PlannerResponse(
        round_id="r2",
        stop=False,
        round_spec=RoundSpec(
            n_propose=4,
            mix=ModeCounts(local=1, diverse=0, explore=1),
            dock_k=4,
            novelty=NoveltyPolicy(),
        ),
        workers=[
            _local("w0", "inc1", "Cc1ccccc1", -9.0, "incubate"),
            WorkerPacket(
                worker_id="w1", mode="explore", instruction="escape", n_propose=2
            ),
        ],
        rationale_short="test",
        meta={},
    )
    out = ensure_champion_local_seat(request, response)
    assert out.meta.get("champion_local_forced") == 1
    assert any(w.mode == "local" and w.smiles == champion.smiles for w in out.workers)


def test_enforce_plan_safety_keeps_champion_with_incubate_and_zero_leader_cap(
    monkeypatch,
):
    from strategy_planner import enforce as enforce_mod

    def fake_scaffold(smiles, fingerprinter=None):
        # Champion + analog share a scaffold so leader-cap would otherwise wipe them.
        return {
            "c1ccccc1": "scaf_lead",
            "c1ccc(O)cc1": "scaf_lead",
            "Cc1ccccc1": "scaf_inc",
        }.get(smiles, smiles or "")

    monkeypatch.setattr(enforce_mod, "_scaffold", fake_scaffold)

    champion = EliteMolecule(seed_id="champ", smiles="c1ccccc1", dock=-9.8)
    analog = EliteMolecule(seed_id="ana", smiles="c1ccc(O)cc1", dock=-9.1)
    incubate = EliteMolecule(
        seed_id="inc1",
        smiles="Cc1ccccc1",
        dock=-9.0,
        mode="explore",
        short_label="incubate:soft",
    )
    request = _request_with_elites([champion, analog, incubate])
    response = PlannerResponse(
        round_id="r2",
        stop=False,
        round_spec=RoundSpec(
            n_propose=6,
            mix=ModeCounts(local=2, diverse=0, explore=1),
            dock_k=6,
            novelty=NoveltyPolicy(),
        ),
        workers=[
            _local("w0", "champ", "c1ccccc1", -9.8, "grind"),
            _local("w1", "ana", "c1ccc(O)cc1", -9.1, "analog"),
            WorkerPacket(
                worker_id="w2", mode="explore", instruction="escape", n_propose=2
            ),
        ],
        rationale_short="test",
        meta={},
    )
    out = enforce_plan_safety(
        request,
        response,
        max_locals_on_leader_scaffold=0,
        incubate_reserved_local_seats=2,
    )
    assert any(w.mode == "local" and w.smiles == champion.smiles for w in out.workers)


def test_leader_cap_zero_keeps_exact_champion(monkeypatch):
    from strategy_planner import enforce as enforce_mod

    def fake_scaffold(smiles, fingerprinter=None):
        return {
            "c1ccccc1": "scaf_lead",
            "c1ccc(O)cc1": "scaf_lead",
            "Cc1ccccc1": "scaf_alt",
        }.get(smiles, smiles or "")

    monkeypatch.setattr(enforce_mod, "_scaffold", fake_scaffold)

    champion = EliteMolecule(seed_id="champ", smiles="c1ccccc1", dock=-9.8)
    analog = EliteMolecule(seed_id="ana", smiles="c1ccc(O)cc1", dock=-9.1)
    alt = EliteMolecule(seed_id="alt", smiles="Cc1ccccc1", dock=-8.5)
    request = _request_with_elites([champion, analog, alt])
    response = PlannerResponse(
        round_id="r2",
        stop=False,
        round_spec=RoundSpec(
            n_propose=4,
            mix=ModeCounts(local=2, diverse=0, explore=0),
            dock_k=4,
            novelty=NoveltyPolicy(),
        ),
        workers=[
            _local("w0", "champ", "c1ccccc1", -9.8, "grind"),
            _local("w1", "ana", "c1ccc(O)cc1", -9.1, "analog"),
        ],
        rationale_short="test",
        meta={},
    )
    out = enforce_max_locals_on_leader_scaffold(request, response, max_locals=0)
    assert any(w.mode == "local" and w.smiles == champion.smiles for w in out.workers)
    # Non-champion same-scaffold analog should be reassigned off.
    assert not any(w.mode == "local" and w.smiles == analog.smiles for w in out.workers)
