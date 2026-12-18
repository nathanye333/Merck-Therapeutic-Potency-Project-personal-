"""Hard checks for PlannerResponse against PlannerRequest budgets and elites."""

from __future__ import annotations

from strategy_planner.schemas import (
    PlannerRequest,
    PlannerResponse,
)


def validate_planner_response(
    response: PlannerResponse,
    request: PlannerRequest,
) -> list[str]:
    """Return human-readable violation strings (empty means OK)."""
    reasons: list[str] = []
    need = request.propose_total

    if response.round_id != request.round_id:
        reasons.append(
            f"round_id mismatch: got {response.round_id!r}, expected {request.round_id!r}"
        )

    if request.budgets.max_propose < need:
        if not response.stop:
            reasons.append(
                f"max_propose={request.budgets.max_propose} < {need}; "
                "must stop=true with empty workers"
            )
        return reasons

    if response.stop:
        if response.workers:
            reasons.append("stop=true but workers is non-empty")
        return reasons

    if request.budgets.rounds_remaining <= 0:
        reasons.append("rounds_remaining is 0; must stop=true")
        return reasons

    spec = response.round_spec
    if spec is None:
        reasons.append("missing round_spec")
        return reasons

    if spec.n_propose > request.budgets.max_propose:
        reasons.append(
            f"n_propose {spec.n_propose} exceeds max_propose {request.budgets.max_propose}"
        )
    if spec.dock_k > request.budgets.max_dock_k:
        reasons.append(
            f"dock_k {spec.dock_k} exceeds max_dock_k {request.budgets.max_dock_k}"
        )
    if len(response.workers) != request.n_workers:
        reasons.append(
            f"expected {request.n_workers} workers, got {len(response.workers)}"
        )
    if any(w.n_propose != request.n_per_worker for w in response.workers):
        reasons.append(
            f"each worker must have n_propose={request.n_per_worker}"
        )
    if spec.n_propose != need:
        reasons.append(f"n_propose must be {need}")

    elite_by_id = {e.seed_id: e for e in request.elite_pool}
    elite_smiles = {e.smiles for e in request.elite_pool}
    pick_smiles: set[str] = set()
    pick_ids: set[str] = set()
    if request.dockstring_seed_picks is not None:
        for pick in request.dockstring_seed_picks.all_picks():
            pick_smiles.add(pick.smiles)
            pick_ids.add(pick.seed_id)
        # Role-split lists may differ from candidates; accept either.
        for pick in list(request.dockstring_seed_picks.diverse) + list(
            request.dockstring_seed_picks.explore
        ):
            pick_smiles.add(pick.smiles)
            pick_ids.add(pick.seed_id)

    for worker in response.workers:
        if worker.mode == "local":
            if worker.seed_id not in elite_by_id:
                reasons.append(
                    f"local worker {worker.worker_id}: seed_id {worker.seed_id!r} "
                    "not in elite_pool"
                )
                continue
            elite = elite_by_id[worker.seed_id]
            if worker.smiles != elite.smiles:
                reasons.append(
                    f"local worker {worker.worker_id}: smiles must match elite "
                    f"{worker.seed_id!r}"
                )
            if worker.smiles not in elite_smiles:
                reasons.append(
                    f"local worker {worker.worker_id}: smiles not in elite_pool"
                )
            # Do not invent scores: if provided, must match elite values.
            if worker.dock is not None and elite.dock is not None and worker.dock != elite.dock:
                reasons.append(
                    f"local worker {worker.worker_id}: dock must match elite value"
                )
            if (
                worker.chemprop is not None
                and elite.chemprop is not None
                and worker.chemprop != elite.chemprop
            ):
                reasons.append(
                    f"local worker {worker.worker_id}: chemprop must match elite value"
                )
            continue

        # Diverse/explore: when a shortlist exists, any parent must come from it.
        if worker.smiles and pick_smiles and worker.smiles not in pick_smiles:
            reasons.append(
                f"{worker.mode} worker {worker.worker_id}: smiles must come from "
                "pick_dockstring_seeds shortlist"
            )
        if worker.seed_id and pick_ids and worker.seed_id not in pick_ids:
            reasons.append(
                f"{worker.mode} worker {worker.worker_id}: seed_id must come from "
                "pick_dockstring_seeds shortlist"
            )

    if spec.mix.local > 0 and not request.elite_pool:
        reasons.append("local workers requested but elite_pool is empty")

    return reasons
