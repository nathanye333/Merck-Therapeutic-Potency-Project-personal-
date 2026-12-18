"""Post-plan safety rails: leader-scaffold local cap and niche keep_smarts strip."""

from __future__ import annotations

from strategy_planner.chemotype import (
    chemotype_preferred_elites,
    instruction_for_chemotype,
    instruction_matches_chemotype,
    tag_chemotype,
)
from strategy_planner.incubate_parents import (
    DEFAULT_DOCK_HALF_LIFE,
    DEFAULT_DOCK_HARD_CAP,
    DEFAULT_RESERVED_LOCAL_SEATS,
    DEFAULT_RSI_HALF_LIFE,
    DEFAULT_RSI_HARD_PATIENCE,
    INCUBATE_INSTRUCTION,
    is_incubate_elite,
    lineage_decay_weight,
    murcko_lineage_stats_lookup,
)
from strategy_planner.niche_slots import elite_for_slot, far_from_run_best_elites
from strategy_planner.rules import (
    explore_floor_for,
    explore_instruction_for,
    explore_instruction_matches,
    PLATEAU_EXPLORE_FLOOR,
    is_plateau,
)
from strategy_planner.schemas import (
    EliteMolecule,
    ModeCounts,
    NicheSlotsState,
    PlannerRequest,
    PlannerResponse,
    WorkerPacket,
)

DEFAULT_MAX_LOCALS_ON_LEADER = 2
# Soft per-parent reuse: allow a few locals on the same SMILES with distinct SAR.
DEFAULT_MAX_LOCALS_PER_SMILES = 2


def _fingerprinter():
    from docking_selection.fingerprints import Fingerprinter

    return Fingerprinter()


def _scaffold(smiles: str | None, fingerprinter) -> str:
    if not smiles:
        return ""
    try:
        return fingerprinter.scaffold(smiles, generic=True)
    except ValueError:
        return ""


def _run_best(elite_pool: list[EliteMolecule]) -> EliteMolecule | None:
    scored = [e for e in elite_pool if e.dock is not None]
    if scored:
        return min(scored, key=lambda e: (float(e.dock), e.seed_id))
    return elite_pool[0] if elite_pool else None


def _dock_key(elite: EliteMolecule) -> float:
    return float(elite.dock) if elite.dock is not None else float("inf")


def _append_alternate(
    alternates: list[EliteMolecule],
    seen: set[str],
    elite: EliteMolecule,
    *,
    leader_scaf: str,
    fingerprinter,
) -> None:
    if not elite.smiles or elite.smiles in seen:
        return
    if leader_scaf and _scaffold(elite.smiles, fingerprinter) == leader_scaf:
        return
    seen.add(elite.smiles)
    alternates.append(elite)


def _build_alternates(
    request: PlannerRequest,
    *,
    leader_scaf: str,
    niche_state: NicheSlotsState | None,
    fingerprinter,
) -> list[EliteMolecule]:
    """Far parents for reassignment: niches → chemotype elites → far → backtrack → pool."""
    alternates: list[EliteMolecule] = []
    seen: set[str] = set()

    if niche_state is not None:
        for slot in niche_state.slots:
            elite = elite_for_slot(slot, request.elite_pool)
            _append_alternate(
                alternates, seen, elite, leader_scaf=leader_scaf, fingerprinter=fingerprinter
            )

    for elite in chemotype_preferred_elites(request.elite_pool):
        _append_alternate(
            alternates, seen, elite, leader_scaf=leader_scaf, fingerprinter=fingerprinter
        )

    for elite, _sim in far_from_run_best_elites(
        request.elite_pool,
        max_sim_to_leader=request.niche_max_similarity_to_leader,
        fingerprinter=fingerprinter,
    ):
        _append_alternate(
            alternates, seen, elite, leader_scaf=leader_scaf, fingerprinter=fingerprinter
        )

    for elite in request.backtrack_pool or []:
        _append_alternate(
            alternates, seen, elite, leader_scaf=leader_scaf, fingerprinter=fingerprinter
        )

    # Remaining elite_pool off leader scaffold (expand pool when far_* is thin).
    pool_sorted = sorted(
        [e for e in request.elite_pool if e.smiles],
        key=_dock_key,
    )
    for elite in pool_sorted:
        _append_alternate(
            alternates, seen, elite, leader_scaf=leader_scaf, fingerprinter=fingerprinter
        )

    return alternates


def _pick_alternate(
    alternates: list[EliteMolecule],
    usage: dict[str, int],
    *,
    max_per_smiles: int,
    cursor: int,
) -> tuple[EliteMolecule, int]:
    """Prefer unused / under soft cap parents; only reuse when pool is exhausted."""
    n = len(alternates)
    # First pass: under soft per-SMILES cap, round-robin from cursor.
    for offset in range(n):
        alt = alternates[(cursor + offset) % n]
        if usage.get(alt.smiles, 0) < max_per_smiles:
            return alt, cursor + offset + 1
    # Exhausted: least-used, then best dock.
    ranked = sorted(
        range(n),
        key=lambda i: (usage.get(alternates[i].smiles, 0), _dock_key(alternates[i]), i),
    )
    pick_i = ranked[0]
    return alternates[pick_i], cursor + 1


def strip_niche_keep_smarts(
    response: PlannerResponse,
    niche_slots: NicheSlotsState | None,
) -> PlannerResponse:
    """Force keep_smarts=[] for workers assigned to sticky niche parents."""
    if response.stop or not niche_slots or not niche_slots.slots:
        return response
    niche_ids = {s.seed_id for s in niche_slots.slots}
    niche_smiles = {s.smiles for s in niche_slots.slots}
    workers: list[WorkerPacket] = []
    changed = False
    for worker in response.workers:
        if worker.seed_id in niche_ids or (worker.smiles and worker.smiles in niche_smiles):
            if worker.keep_smarts:
                workers.append(worker.model_copy(update={"keep_smarts": []}))
                changed = True
                continue
        workers.append(worker)
    if not changed:
        return response
    return response.model_copy(update={"workers": workers})


def enforce_max_locals_on_leader_scaffold(
    request: PlannerRequest,
    response: PlannerResponse,
    *,
    max_locals: int = DEFAULT_MAX_LOCALS_ON_LEADER,
    max_locals_per_smiles: int = DEFAULT_MAX_LOCALS_PER_SMILES,
    fingerprinter=None,
) -> PlannerResponse:
    """Reassign excess local workers off the run-best Murcko onto far/backtrack parents.

    Soft per-SMILES reuse (default 2): prefer unused parents when expanding excess
    locals; chemotype-aware instructions instead of Multi-lineage blanketing.

    Champion-aware: the exact run-best SMILES keeps ≥1 seat even when
    ``max_locals`` is 0; total locals on the leader Murcko still respect
    ``max(max_locals, 1)`` when a champion seat is present.
    """
    if response.stop or max_locals < 0 or not request.elite_pool:
        return response
    fp = fingerprinter or _fingerprinter()
    leader = _run_best(request.elite_pool)
    if leader is None or not leader.smiles:
        return response
    leader_scaf = _scaffold(leader.smiles, fp)
    if not leader_scaf:
        return response

    niche_state = None
    meta_niches = (response.meta or {}).get("niche_slots")
    if meta_niches is not None:
        niche_state = NicheSlotsState.model_validate(meta_niches)
    elif request.niche_slots is not None:
        niche_state = request.niche_slots

    alternates = _build_alternates(
        request,
        leader_scaf=leader_scaf,
        niche_state=niche_state,
        fingerprinter=fp,
    )
    if not alternates:
        return response

    incubate_smiles = {e.smiles for e in request.elite_pool if is_incubate_elite(e) and e.smiles}
    locals_on_leader: list[int] = []
    for index, worker in enumerate(response.workers):
        if worker.mode != "local":
            continue
        # Never displace reserved incubate parents for the leader-cap rail.
        if worker.smiles and worker.smiles in incubate_smiles:
            continue
        if _scaffold(worker.smiles, fp) == leader_scaf:
            locals_on_leader.append(index)

    champion_smi = leader.smiles
    protected: list[int] = []
    displaceable: list[int] = []
    for index in locals_on_leader:
        if response.workers[index].smiles == champion_smi:
            protected.append(index)
        else:
            displaceable.append(index)
    # Champion-aware budget: keep ≥1 exact run-best seat even when max_locals=0,
    # but total locals on the leader Murcko still respect max(max_locals, 1).
    if protected:
        champ_keep = 1
        total_budget = max(int(max_locals), 1)
        remaining = max(0, total_budget - champ_keep)
        extra_champ = protected[champ_keep:]
        keep_extra_champ = min(len(extra_champ), remaining)
        keep_displaceable = max(0, remaining - keep_extra_champ)
        excess = (
            extra_champ[keep_extra_champ:] + displaceable[keep_displaceable:]
        )
    else:
        excess = displaceable[max(0, int(max_locals)) :]
    if not excess:
        return response

    # Count current local SMILES usage (kept leader locals + non-leader locals).
    usage: dict[str, int] = {}
    excess_set = set(excess)
    for index, worker in enumerate(response.workers):
        if worker.mode != "local" or not worker.smiles:
            continue
        if index in excess_set:
            continue
        usage[worker.smiles] = usage.get(worker.smiles, 0) + 1

    workers = list(response.workers)
    cursor = 0
    reassigned = 0
    for worker_i in excess:
        alt, cursor = _pick_alternate(
            alternates,
            usage,
            max_per_smiles=max(1, int(max_locals_per_smiles)),
            cursor=cursor,
        )
        usage[alt.smiles] = usage.get(alt.smiles, 0) + 1
        old = workers[worker_i]
        tag = tag_chemotype(alt.smiles)
        workers[worker_i] = old.model_copy(
            update={
                "seed_id": alt.seed_id,
                "smiles": alt.smiles,
                "dock": alt.dock,
                "chemprop": alt.chemprop,
                "keep_smarts": [],
                "instruction": instruction_for_chemotype(tag),
            }
        )
        reassigned += 1

    meta = dict(response.meta or {})
    meta["leader_scaffold_reassigned"] = reassigned
    meta["max_locals_on_leader_scaffold"] = int(max_locals)
    meta["max_locals_per_smiles"] = int(max_locals_per_smiles)
    return response.model_copy(update={"workers": workers, "meta": meta})


def _is_qed_pen_specialist_instruction(instruction: str | None) -> bool:
    """Keep f2_qed_pen / QED-lift / high-QED niche contracts (do not chemotype-overwrite)."""
    low = (instruction or "").lower()
    markers = (
        "f = f2 + 10*(1-qed)",
        "f2 + 10*(1-qed)",
        "qed-lift",
        "f2-deepen",
        "qed-pen",
        "high-qed niche",
        "1-qed",
    )
    return any(m in low for m in markers)


def bind_local_instructions_to_parents(
    response: PlannerResponse,
) -> PlannerResponse:
    """Rewrite mismatched / blanketed local instructions to match final parent chemotype.

    Runs after the last parent reassignment so soft/stance text cannot stick to the
    wrong SMILES. Keeps instructions that already name the parent's chemotype.
    Also preserves QED-pen / QED-lift specialist contracts (LE chemotype tags would
    otherwise overwrite them on halo-naph-looking fused cores).
    """
    if response.stop:
        return response
    workers: list[WorkerPacket] = []
    rebound = 0
    for worker in response.workers:
        if worker.mode != "local" or not worker.smiles:
            workers.append(worker)
            continue
        if _is_qed_pen_specialist_instruction(worker.instruction):
            workers.append(worker)
            continue
        tag = tag_chemotype(worker.smiles)
        if instruction_matches_chemotype(worker.instruction, tag):
            workers.append(worker)
            continue
        workers.append(
            worker.model_copy(update={"instruction": instruction_for_chemotype(tag)})
        )
        rebound += 1
    if rebound == 0:
        return response
    meta = dict(response.meta or {})
    meta["local_instructions_rebound"] = rebound
    return response.model_copy(update={"workers": workers, "meta": meta})


def ensure_plateau_explore_floor(
    request: PlannerRequest,
    response: PlannerResponse,
    *,
    floor: int | None = None,
    fingerprinter=None,
    preserve_incubate: bool = True,
) -> PlannerResponse:
    """On plateau, convert locals → explore until explore >= floor.

    Prefer converting leader-scaffold locals and other non-niche locals first so
    sticky niche-local slots survive when possible. Syncs ``round_spec.mix``.
    """
    if floor is None:
        floor = explore_floor_for(request) if request is not None else PLATEAU_EXPLORE_FLOOR
    if response.stop or not is_plateau(request) or floor <= 0:
        return response
    explore_n = sum(1 for w in response.workers if w.mode == "explore")
    need = max(0, int(floor) - explore_n)

    workers = list(response.workers)
    converted = 0
    if need > 0:
        fp = fingerprinter or _fingerprinter()
        leader = _run_best(request.elite_pool)
        leader_scaf = _scaffold(leader.smiles, fp) if leader is not None else ""

        niche_state = None
        meta_niches = (response.meta or {}).get("niche_slots")
        if meta_niches is not None:
            niche_state = NicheSlotsState.model_validate(meta_niches)
        elif request.niche_slots is not None:
            niche_state = request.niche_slots
        niche_ids = {s.seed_id for s in niche_state.slots} if niche_state else set()
        niche_smiles = {s.smiles for s in niche_state.slots} if niche_state else set()

        incubate_smiles = {
            e.smiles for e in request.elite_pool if is_incubate_elite(e) and e.smiles
        }
        champion_smi = leader.smiles if leader is not None else None
        leader_locals: list[int] = []
        other_non_niche: list[int] = []
        niche_locals: list[int] = []
        for index, worker in enumerate(workers):
            if worker.mode != "local":
                continue
            # Keep forced incubate SAR seats off the explore-floor conversion path.
            if preserve_incubate and worker.smiles and worker.smiles in incubate_smiles:
                continue
            # Never convert the exact run-best off local (champion-aware).
            if champion_smi and worker.smiles == champion_smi:
                continue
            is_niche = worker.seed_id in niche_ids or (
                bool(worker.smiles) and worker.smiles in niche_smiles
            )
            on_leader = bool(leader_scaf) and _scaffold(worker.smiles, fp) == leader_scaf
            if is_niche:
                niche_locals.append(index)
            elif on_leader:
                leader_locals.append(index)
            else:
                other_non_niche.append(index)

        convert_order = leader_locals + other_non_niche + niche_locals
        for worker_i in convert_order[:need]:
            old = workers[worker_i]
            workers[worker_i] = old.model_copy(
                update={
                    "mode": "explore",
                    "seed_id": None,
                    "smiles": None,
                    "dock": None,
                    "chemprop": None,
                    "keep_smarts": [],
                    "instruction": explore_instruction_for(request, plateau=True),
                    "sim_to_parent": None,
                }
            )
            converted += 1

    # Stamp escape contract on every explore worker (including pre-existing ones).
    explore_instruction = explore_instruction_for(request, plateau=True)
    stamped = 0
    for index, worker in enumerate(workers):
        if worker.mode != "explore":
            continue
        if explore_instruction_matches(worker.instruction, request):
            continue
        workers[index] = worker.model_copy(
            update={"instruction": explore_instruction}
        )
        stamped += 1

    if converted == 0 and stamped == 0:
        return response

    local_n = sum(1 for w in workers if w.mode == "local")
    diverse_n = sum(1 for w in workers if w.mode == "diverse")
    explore_n = sum(1 for w in workers if w.mode == "explore")
    round_spec = response.round_spec
    if round_spec is not None and converted:
        round_spec = round_spec.model_copy(
            update={
                "mix": ModeCounts(local=local_n, diverse=diverse_n, explore=explore_n)
            }
        )
    meta = dict(response.meta or {})
    meta["plateau_explore_floor"] = int(floor)
    if converted:
        meta["plateau_explore_converted"] = converted
    if stamped:
        meta["plateau_explore_stamped"] = stamped
    return response.model_copy(
        update={"workers": workers, "round_spec": round_spec, "meta": meta}
    )


def reserve_incubate_local_seats(
    request: PlannerRequest,
    response: PlannerResponse,
    *,
    reserved_seats: int = DEFAULT_RESERVED_LOCAL_SEATS,
) -> PlannerResponse:
    """Force up to ``reserved_seats`` local workers onto incubate explore parents.

    Never steals the run-best (champion) SMILES seat — new peaks must stay on
    at least one LLM local worker so designer SAR can deepen them.
    """
    if response.stop or reserved_seats <= 0 or not request.elite_pool:
        return response
    incubates = [e for e in request.elite_pool if is_incubate_elite(e) and e.smiles]
    if not incubates:
        return response
    # Prefer stronger f (minimize), round-robin across incubates.
    incubates = sorted(
        incubates,
        key=lambda e: (
            float(e.dock) if e.dock is not None else 0.0,
            e.seed_id,
        ),
    )
    target = min(int(reserved_seats), len(incubates), len(response.workers))
    if target <= 0:
        return response

    champion = _run_best(request.elite_pool)
    champion_smi = champion.smiles if champion is not None else None

    covered = {
        w.smiles
        for w in response.workers
        if w.mode == "local" and w.smiles in {e.smiles for e in incubates}
    }
    need = max(0, target - len(covered))
    if need <= 0:
        return response

    workers = list(response.workers)
    # Steal non-incubate locals first, then explores/diverses — never the champion.
    steal_order: list[int] = []
    for index, worker in enumerate(workers):
        if worker.mode == "local" and worker.smiles not in {e.smiles for e in incubates}:
            if champion_smi and worker.smiles == champion_smi:
                continue
            steal_order.append(index)
    for index, worker in enumerate(workers):
        if worker.mode in {"explore", "diverse"} and index not in steal_order:
            steal_order.append(index)

    assigned = 0
    cursor = 0
    incubate_smiles = {e.smiles for e in incubates}
    for worker_i in steal_order:
        if assigned >= need:
            break
        # Round-robin unused incubate first.
        pick = None
        for offset in range(len(incubates)):
            cand = incubates[(cursor + offset) % len(incubates)]
            if cand.smiles not in covered:
                pick = cand
                cursor = cursor + offset + 1
                break
        if pick is None:
            pick = incubates[cursor % len(incubates)]
            cursor += 1
        old = workers[worker_i]
        sim = old.sim_to_parent if old.mode == "local" and old.sim_to_parent else (0.4, 0.7)
        workers[worker_i] = old.model_copy(
            update={
                "mode": "local",
                "seed_id": pick.seed_id,
                "smiles": pick.smiles,
                "dock": pick.dock,
                "chemprop": pick.chemprop,
                "keep_smarts": [],
                "instruction": INCUBATE_INSTRUCTION,
                "sim_to_parent": sim,
            }
        )
        covered.add(pick.smiles)
        assigned += 1

    if assigned == 0:
        return response

    local_n = sum(1 for w in workers if w.mode == "local")
    diverse_n = sum(1 for w in workers if w.mode == "diverse")
    explore_n = sum(1 for w in workers if w.mode == "explore")
    round_spec = response.round_spec
    if round_spec is not None:
        round_spec = round_spec.model_copy(
            update={
                "mix": ModeCounts(local=local_n, diverse=diverse_n, explore=explore_n)
            }
        )
    meta = dict(response.meta or {})
    meta["incubate_reserved_seats"] = int(reserved_seats)
    meta["incubate_locals_forced"] = assigned
    meta["incubate_parent_ids"] = [e.seed_id for e in incubates[:target]]
    return response.model_copy(
        update={"workers": workers, "round_spec": round_spec, "meta": meta}
    )


def enforce_lineage_rsi_seat_decay(
    request: PlannerRequest,
    response: PlannerResponse,
    *,
    half_life: float = DEFAULT_RSI_HALF_LIFE,
    hard_patience: int = DEFAULT_RSI_HARD_PATIENCE,
    dock_half_life: float | None = DEFAULT_DOCK_HALF_LIFE,
    dock_hard_cap: int = DEFAULT_DOCK_HARD_CAP,
    effort_metric: str = "n_docked",
    max_locals_per_smiles: int = DEFAULT_MAX_LOCALS_PER_SMILES,
    fingerprinter=None,
) -> PlannerResponse:
    """Reassign locals off over-worked / stale Murckos onto fresher / incubate parents.

    Seat prior = RSI_weight × effort_weight (docks or unique molecules).
    Incubate parents keep weight 1.0 (never decayed away by this rail).
    """
    if response.stop or half_life <= 0 or not request.elite_pool:
        return response
    stats_map = murcko_lineage_stats_lookup(
        request.lineage_summary, effort_metric=effort_metric
    )
    if not stats_map and not any(is_incubate_elite(e) for e in request.elite_pool):
        # Nothing to decay against; still allow incubate preference via alternates.
        pass
    fp = fingerprinter or _fingerprinter()

    def _stats_for_smiles(smiles: str | None) -> tuple[int, int]:
        if not smiles:
            return 0, 0
        scaf = _scaffold(smiles, fp)
        if not scaf:
            return 0, 0
        stats = stats_map.get(scaf) or {}
        return int(stats.get("rsi") or 0), int(stats.get("n_effort") or 0)

    def _weight_for_elite(elite: EliteMolecule) -> float:
        if is_incubate_elite(elite):
            return 1.0
        rsi, n_effort = _stats_for_smiles(elite.smiles)
        return lineage_decay_weight(
            rsi,
            n_effort,
            rsi_half_life=half_life,
            rsi_hard_patience=hard_patience,
            dock_half_life=dock_half_life,
            dock_hard_cap=dock_hard_cap,
        )

    champion = _run_best(request.elite_pool)
    champion_smi = champion.smiles if champion is not None else None

    # Identify local workers on dead-weight lineages (weight==0) or over-represented
    # stagnant scaffolds relative to fresher parents.
    stagnant_idxs: list[int] = []
    for index, worker in enumerate(response.workers):
        if worker.mode != "local" or not worker.smiles:
            continue
        # Never RSI-decay the exact run-best off LLM local seats.
        if champion_smi and worker.smiles == champion_smi:
            continue
        if any(e.smiles == worker.smiles and is_incubate_elite(e) for e in request.elite_pool):
            continue
        rsi, n_effort = _stats_for_smiles(worker.smiles)
        w = lineage_decay_weight(
            rsi,
            n_effort,
            rsi_half_life=half_life,
            rsi_hard_patience=hard_patience,
            dock_half_life=dock_half_life,
            dock_hard_cap=dock_hard_cap,
        )
        if w <= 0.0:
            stagnant_idxs.append(index)
            continue
        # Soft: stale / over-sampled enough that fresher parents should take the seat.
        if w < 0.6:
            stagnant_idxs.append(index)

    if not stagnant_idxs:
        return response

    # Build alternates sorted by RSI weight then dock.
    leader = champion
    leader_scaf = _scaffold(leader.smiles, fp) if leader is not None else ""
    niche_state = None
    meta_niches = (response.meta or {}).get("niche_slots")
    if meta_niches is not None:
        niche_state = NicheSlotsState.model_validate(meta_niches)
    elif request.niche_slots is not None:
        niche_state = request.niche_slots
    alternates = _build_alternates(
        request,
        leader_scaf=leader_scaf,
        niche_state=niche_state,
        fingerprinter=fp,
    )
    # Prefer incubates, then high-weight / strong dock.
    incubates = [e for e in request.elite_pool if is_incubate_elite(e) and e.smiles]
    ranked_alts = sorted(
        list(incubates) + [a for a in alternates if a.smiles not in {e.smiles for e in incubates}],
        key=lambda e: (
            -_weight_for_elite(e),
            float(e.dock) if e.dock is not None else float("inf"),
            e.seed_id,
        ),
    )
    # Drop zero-weight alternates (unless incubate).
    ranked_alts = [e for e in ranked_alts if _weight_for_elite(e) > 0.0]
    if not ranked_alts:
        return response

    usage: dict[str, int] = {}
    stagnant_set = set(stagnant_idxs)
    for index, worker in enumerate(response.workers):
        if worker.mode != "local" or not worker.smiles or index in stagnant_set:
            continue
        usage[worker.smiles] = usage.get(worker.smiles, 0) + 1

    workers = list(response.workers)
    cursor = 0
    reassigned = 0
    for worker_i in stagnant_idxs:
        alt, cursor = _pick_alternate(
            ranked_alts,
            usage,
            max_per_smiles=max(1, int(max_locals_per_smiles)),
            cursor=cursor,
        )
        # Skip no-op reassignment onto same stagnant smiles.
        if alt.smiles == workers[worker_i].smiles:
            continue
        usage[alt.smiles] = usage.get(alt.smiles, 0) + 1
        old = workers[worker_i]
        if is_incubate_elite(alt):
            instruction = INCUBATE_INSTRUCTION
        else:
            instruction = instruction_for_chemotype(tag_chemotype(alt.smiles))
        workers[worker_i] = old.model_copy(
            update={
                "seed_id": alt.seed_id,
                "smiles": alt.smiles,
                "dock": alt.dock,
                "chemprop": alt.chemprop,
                "keep_smarts": [],
                "instruction": instruction,
            }
        )
        reassigned += 1

    if reassigned == 0:
        return response
    meta = dict(response.meta or {})
    meta["lineage_rsi_reassigned"] = reassigned
    meta["lineage_rsi_half_life"] = float(half_life)
    meta["lineage_rsi_hard_patience"] = int(hard_patience)
    meta["lineage_dock_half_life"] = (
        float(dock_half_life) if dock_half_life is not None else None
    )
    meta["lineage_dock_hard_cap"] = int(dock_hard_cap)
    meta["lineage_effort_metric"] = str(effort_metric)
    return response.model_copy(update={"workers": workers, "meta": meta})


def ensure_champion_local_seat(
    request: PlannerRequest,
    response: PlannerResponse,
) -> PlannerResponse:
    """Guarantee ≥1 LLM local worker sits on the run-best SMILES.

    Runs after incubate / leader-cap / RSI rails so a new peak cannot be left
    with only explore/incubate seats.

    Skipped under MCTS escape/reseed or when champion Me/F SAR is depleted and
    escape was forced — otherwise we yank explore seats back onto a dead peak.
    """
    if response.stop or not request.elite_pool or not response.workers:
        return response
    meta = response.meta or {}
    mcts = meta.get("mcts") if isinstance(meta.get("mcts"), dict) else {}
    policy = str(mcts.get("policy") or "")
    champ_sar = mcts.get("champion_sar") if isinstance(mcts.get("champion_sar"), dict) else {}
    if policy in {"escape", "reseed"} or champ_sar.get("forced_escape"):
        return response
    champion = _run_best(request.elite_pool)
    if champion is None or not champion.smiles:
        return response
    champion_smi = champion.smiles
    if any(
        w.mode == "local" and w.smiles == champion_smi for w in response.workers
    ):
        return response

    workers = list(response.workers)
    # Prefer converting explore/diverse; else non-champion local (incubates last).
    incubate_smiles = {
        e.smiles for e in request.elite_pool if is_incubate_elite(e) and e.smiles
    }
    steal_i: int | None = None
    for index, worker in enumerate(workers):
        if worker.mode in {"explore", "diverse"}:
            steal_i = index
            break
    if steal_i is None:
        for index, worker in enumerate(workers):
            if worker.mode == "local" and worker.smiles not in incubate_smiles:
                steal_i = index
                break
    if steal_i is None:
        for index, worker in enumerate(workers):
            if worker.mode == "local":
                steal_i = index
                break
    if steal_i is None:
        return response

    old = workers[steal_i]
    sim = old.sim_to_parent if old.mode == "local" and old.sim_to_parent else (0.40, 0.75)
    workers[steal_i] = old.model_copy(
        update={
            "mode": "local",
            "seed_id": champion.seed_id,
            "smiles": champion_smi,
            "dock": champion.dock,
            "chemprop": champion.chemprop,
            "keep_smarts": [],
            "sim_to_parent": sim,
            "instruction": old.instruction
            or "Deepen SAR on the run-best parent; improve f while protecting QED.",
        }
    )

    local_n = sum(1 for w in workers if w.mode == "local")
    diverse_n = sum(1 for w in workers if w.mode == "diverse")
    explore_n = sum(1 for w in workers if w.mode == "explore")
    round_spec = response.round_spec
    if round_spec is not None:
        round_spec = round_spec.model_copy(
            update={
                "mix": ModeCounts(local=local_n, diverse=diverse_n, explore=explore_n)
            }
        )
    meta = dict(response.meta or {})
    meta["champion_local_forced"] = 1
    meta["champion_local_smiles"] = champion_smi
    return response.model_copy(
        update={"workers": workers, "round_spec": round_spec, "meta": meta}
    )


def retain_focus_workers(
    request: PlannerRequest, response: PlannerResponse, draft: PlannerResponse
) -> PlannerResponse:
    """Retain one drafted local worker per actionable parent within the final local mix."""
    meta = dict(response.meta or {})
    parents = (draft.meta or {}).get("focus_parent_actions") or []
    if response.stop or not parents:
        return response
    workers = list(response.workers)
    champion = _run_best(request.elite_pool)
    protected = set(parents)
    if champion is not None:
        protected.add(champion.smiles)
    protected.update(e.smiles for e in request.elite_pool if is_incubate_elite(e))
    niches = NicheSlotsState.model_validate(meta["niche_slots"]) if meta.get("niche_slots") else request.niche_slots
    if niches:
        protected.update(slot.smiles for slot in niches.slots)
    drafts = {w.smiles: w for w in reversed(draft.workers) if w.mode == "local"}
    available = [
        i for i, worker in enumerate(workers)
        if worker.mode == "local" and worker.smiles not in protected
        and "shrink oversize" not in (worker.instruction or "").lower()
        and "grow lean parent" not in (worker.instruction or "").lower()
    ]
    for parent in parents:
        if not available or parent not in drafts or any(
            w.mode == "local" and w.smiles == parent for w in workers
        ):
            continue
        i = available.pop(0)
        old = workers[i]
        workers[i] = drafts[parent].model_copy(
            update={"worker_id": old.worker_id, "n_propose": old.n_propose}
        )
    meta["focus_parent_workers"] = {
        parent: [w.worker_id for w in workers if w.mode == "local" and w.smiles == parent]
        for parent in parents
    }
    return bind_local_instructions_to_parents(
        response.model_copy(update={"workers": workers, "meta": meta})
    )


def enforce_plan_safety(
    request: PlannerRequest,
    response: PlannerResponse,
    *,
    max_locals_on_leader_scaffold: int = DEFAULT_MAX_LOCALS_ON_LEADER,
    max_locals_per_smiles: int = DEFAULT_MAX_LOCALS_PER_SMILES,
    incubate_reserved_local_seats: int = 0,
    lineage_rsi_half_life: float | None = None,
    lineage_rsi_hard_patience: int = DEFAULT_RSI_HARD_PATIENCE,
    lineage_dock_half_life: float | None = DEFAULT_DOCK_HALF_LIFE,
    lineage_dock_hard_cap: int = DEFAULT_DOCK_HARD_CAP,
    lineage_effort_metric: str = "n_docked",
) -> PlannerResponse:
    """Incubate seats, niche strip, leader cap, RSI×effort decay, champion seat, explore floor."""
    niche_state = None
    meta_niches = (response.meta or {}).get("niche_slots")
    if meta_niches is not None:
        niche_state = NicheSlotsState.model_validate(meta_niches)
    elif request.niche_slots is not None:
        niche_state = request.niche_slots
    response = reserve_incubate_local_seats(
        request,
        response,
        reserved_seats=int(incubate_reserved_local_seats),
    )
    response = strip_niche_keep_smarts(response, niche_state)
    response = enforce_max_locals_on_leader_scaffold(
        request,
        response,
        max_locals=int(max_locals_on_leader_scaffold),
        max_locals_per_smiles=int(max_locals_per_smiles),
    )
    if lineage_rsi_half_life is not None and float(lineage_rsi_half_life) > 0:
        response = enforce_lineage_rsi_seat_decay(
            request,
            response,
            half_life=float(lineage_rsi_half_life),
            hard_patience=int(lineage_rsi_hard_patience),
            dock_half_life=lineage_dock_half_life,
            dock_hard_cap=int(lineage_dock_hard_cap),
            effort_metric=str(lineage_effort_metric or "n_docked"),
            max_locals_per_smiles=int(max_locals_per_smiles),
        )
    response = ensure_plateau_explore_floor(request, response)
    # After all diversify rails: force ≥1 local on the run-best if still missing.
    response = ensure_champion_local_seat(request, response)
    return bind_local_instructions_to_parents(response)
