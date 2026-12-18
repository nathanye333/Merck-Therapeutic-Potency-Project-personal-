"""Build PlannerRequest from configured starters or prior-round analysis artifacts."""

from __future__ import annotations

import json
from pathlib import Path

from strategy_planner.schemas import (
    Budgets,
    Digest,
    EliteMolecule,
    HumanObjective,
    PlannerRequest,
    Scorecard,
)
from strategy_planner.planner import (
    DEFAULT_ENABLE_THINKING,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MODEL,
    DEFAULT_REASONING_EFFORT,
    DEFAULT_TEMPERATURE,
    run_planner,
)
from strategy_planner.schemas import PlannerResponse


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def elite_pool_from_starters(
    seeds: list[dict],
    known_scores: dict[str, float] | None = None,
) -> list[EliteMolecule]:
    """Configured starters as elites; attach known dock scores when available (no redock)."""
    known = known_scores or {}
    elites: list[EliteMolecule] = []
    for seed in seeds:
        smiles = seed["canonical_smiles"]
        elites.append(
            EliteMolecule(
                seed_id=seed["candidate_id"],
                smiles=smiles,
                dock=known.get(smiles),
                chemprop=None,
                short_label="starter",
            )
        )
    # Prefer stronger known docks first (minimize).
    elites.sort(
        key=lambda e: (
            e.dock is None,
            float(e.dock) if e.dock is not None else 0.0,
            e.seed_id,
        )
    )
    return elites


def elite_pool_from_analysis(elites_payload: dict) -> list[EliteMolecule]:
    members = elites_payload.get("members") or []
    elites: list[EliteMolecule] = []
    for member in members:
        elites.append(
            EliteMolecule(
                seed_id=member["candidate_id"],
                smiles=member["smiles"],
                dock=member.get("score"),
                chemprop=None,
                mode=member.get("mode") if member.get("mode") in {"local", "diverse", "explore"} else None,
                short_label=member.get("mode"),
            )
        )
    return elites


def merge_portfolio_into_elites(
    in_run: list[EliteMolecule],
    starter_seeds: list[dict],
    known_scores: dict[str, float] | None,
    *,
    max_portfolio: int = 5,
    always_keep_at_least: float | None = None,
) -> list[EliteMolecule]:
    """Keep portfolio parents with recorded scores in the planner elite pool.

    Seeds whose known dock is at least as good as the best in-run elite (minimize)
    are prepended so the planner can grind them without redocking. Exact SMILES
    already present in ``in_run`` are left as the in-run entry.

    ``always_keep_at_least`` (minimize): also keep portfolio seeds with dock ≤ this
    even if the in-run best is worse — used in shrink phase so −14 parents stay visible.
    """
    if not known_scores or not starter_seeds:
        return list(in_run)

    in_run_smiles = {e.smiles for e in in_run}
    scored_in_run = [e.dock for e in in_run if e.dock is not None]
    best_in_run = min(scored_in_run) if scored_in_run else None

    portfolio: list[EliteMolecule] = []
    for seed in starter_seeds:
        smiles = seed.get("canonical_smiles") or seed.get("smiles")
        if not isinstance(smiles, str) or smiles in in_run_smiles:
            continue
        score = known_scores.get(smiles)
        if score is None:
            continue
        keep = best_in_run is None or float(score) <= float(best_in_run)
        if (
            not keep
            and always_keep_at_least is not None
            and float(score) <= float(always_keep_at_least)
        ):
            keep = True
        if not keep:
            continue
        portfolio.append(
            EliteMolecule(
                seed_id=seed["candidate_id"],
                smiles=smiles,
                dock=float(score),
                chemprop=None,
                short_label="portfolio",
            )
        )

    portfolio.sort(key=lambda e: (float(e.dock), e.seed_id))  # type: ignore[arg-type]
    portfolio = portfolio[: max(0, int(max_portfolio))]
    # Portfolio first (stronger known parents), then in-run elites.
    return portfolio + list(in_run)


def scorecard_from_analysis(analysis: dict) -> Scorecard:
    funnel = analysis.get("funnel") or {}
    novelty_block = analysis.get("novelty") or {}
    novelty = novelty_block.get("docked_this_round") or novelty_block
    diversity_block = analysis.get("diversity") or {}
    diversity = diversity_block.get("docked_this_round") or diversity_block
    # Prefer elite-archive pairwise similarity for planner observability.
    elite_diversity = ((analysis.get("elites") or {}).get("diversity") or {})
    mean_pairwise = elite_diversity.get("mean_pairwise_tanimoto")
    if mean_pairwise is None:
        mean_pairwise = diversity.get("mean_pairwise_tanimoto")
    if mean_pairwise is None and diversity.get("internal_diversity") is not None:
        mean_pairwise = 1.0 - float(diversity["internal_diversity"])
    n_scaffolds = elite_diversity.get("n_scaffolds")
    if n_scaffolds is None:
        n_scaffolds = diversity.get("n_scaffolds")
    improvement = analysis.get("improvement") or {}
    success = analysis.get("success") or {}
    parent = analysis.get("parent_improvement") or {}
    best = improvement.get("best_this_round")
    best_dock = best.get("score") if isinstance(best, dict) else best
    return Scorecard(
        validity=funnel.get("validity_rate"),
        success_rate=success.get("success_rate_of_docked"),
        mean_dock=None,
        best_dock=best_dock,
        mean_parent_relative_improvement=parent.get("mean_delta", parent.get("mean")),
        novelty_rate=novelty.get("fraction_novel_exact", novelty.get("exact_novelty_rate", novelty.get("novelty_rate"))),
        diversity_n_scaffolds=n_scaffolds,
        diversity_mean_pairwise=mean_pairwise,
        n_docked=funnel.get("n_docked_ok", funnel.get("docked_ok")),
        cost=analysis.get("cost"),
        top_ids=[
            m.get("candidate_id")
            for m in (analysis.get("elites") or {}).get("members") or []
            if m.get("candidate_id")
        ][:8],
    )


def digest_from_analysis(analysis: dict, elites_payload: dict | None = None) -> Digest:
    """Planner digest: run-best RSI + parent-relative RSI + ``best_known_f``."""
    improvement = analysis.get("improvement") or {}
    best = None
    known = improvement.get("best_known_f") or improvement.get("best_so_far")
    if isinstance(known, dict) and known.get("score") is not None:
        best = known.get("score")
    if best is None:
        by_round = improvement.get("best_by_round") or []
        if by_round:
            best = by_round[-1].get("run_best_score")
    parent_rsi = improvement.get("rounds_since_parent_improvement")
    if parent_rsi is None:
        # Fallback when analysis lacks the parent clock: use this-round parent hits,
        # else fall back to global RSI so MCTS still has a signal.
        parent = analysis.get("parent_improvement") or {}
        n_improved = parent.get("n_improved")
        if n_improved is not None and int(n_improved) > 0:
            parent_rsi = 0
        elif parent.get("n_with_baseline"):
            parent_rsi = int(improvement.get("rounds_since_improvement") or 0)
        else:
            parent_rsi = 0
    return Digest(
        avoid_smarts=[],
        hypotheses=[],
        calibration_notes=[],
        rounds_since_improvement=int(improvement.get("rounds_since_improvement") or 0),
        rounds_since_parent_improvement=int(parent_rsi or 0),
        best_dock_so_far=best,
    )


def build_planner_request(
    *,
    round_id: str,
    round_index: int,
    target: str,
    soft_threshold: float | None,
    max_propose: int,
    max_dock_k: int,
    max_rounds: int,
    rounds_remaining: int,
    starter_seeds: list[dict],
    previous_round_dir: Path | None = None,
    critique: dict | None = None,
    mw: tuple[float, float] = (200.0, 500.0),
    max_heavy_atoms: int | None = None,
    known_scores: dict[str, float] | None = None,
    niche_slots=None,
    campaign_mode_enabled: bool = True,
    niche_local_patience: int = 4,
    niche_max_similarity_to_leader: float = 0.70,
    qed_niche_slots: int = 0,
    qed_niche_floor: float = 0.55,
    diversity_niche_qed_floor: float | None = None,
    max_locals_on_leader_scaffold: int = 2,
    incubate_enabled: bool = False,
    incubate_reserved_local_seats: int = 0,
    incubate_dock_ceil: float = -9.5,
    incubate_qed_floor: float = 0.75,
    incubate_f_margin: float = 0.5,
    incubate_max_parents: int = 4,
    incubate_ttl_rounds: int = 3,
    mcts_enabled: bool = False,
    mcts_explore_c: float = 1.4,
    mcts_dock_leaf_n: int = 24,
    mcts_explore_reserve_frac: float = 0.25,
    mcts_reward_baseline: float | None = None,
    mcts_macro_enabled: bool = False,
    mcts_escape_rsi: int = 3,
    mcts_reseed_rsi: int = 6,
    mcts_macro_global_grace: int = 2,
    mcts_escape_sticky_rounds: int = 2,
    mcts_escape_landing_cooldown: int = 1,
    mcts_escape_fail_latch: bool = True,
    mcts_escape_credit_margin: float = 1.0,
    champion_deplete_force_escape: bool = True,
    champion_deplete_escape_rsi: int = 2,
    champion_stall_escape_rsi: int = 8,
    parent_board_enabled: bool = False,
    parent_board_max_rows: int = 32,
    parent_board_focus_k: int = 4,
    allocation_memory_enabled: bool = False,
    allocation_memory_max_rows: int = 8,
    qed_polish_rounds: int = 6,
    plateau_deepen_max_rsi: int = 12,
    escape_phase_a_margin: float = 0.8,
    escape_soft_relative_to_frontier: bool = False,
    escape_frontier_horizon: float = 2.5,
    novelty_rsi_start: int = 3,
    novelty_rsi_full: int = 12,
    novelty_rsi_max_weight: float = 0.40,
    best_f_pin_rsi: int = 12,
    qed_recovery_ttl: int = 3,
    diversify_focus_max_delta_f: float = 1.25,
    lineage_rsi_half_life: float | None = None,
    lineage_rsi_hard_patience: int = 20,
    lineage_dock_half_life: float | None = 24.0,
    lineage_dock_hard_cap: int = 64,
    lineage_effort_metric: str = "n_docked",
    objective: str = "strong_diverse_lineages",
    objective_prompt: str | None = None,
    run_dir: Path | None = None,
    global_backtrack_path: Path | str | None = None,
    global_backtrack: bool = True,
    required_metric_kind: str | None = None,
    required_metric_weight: float | None = None,
    n_workers: int | None = None,
    n_per_worker: int | None = None,
    force_escape_budget: bool = False,
) -> PlannerRequest:
    """Assemble a compact PlannerRequest for the upcoming round.

    ``known_scores`` maps canonical SMILES → recorded dock scores (e.g. from
    ``analysis.seed_scores_file``). Portfolio parents with scores are merged into
    the elite pool when they are at least as good as the best in-run elite so the
    planner can keep grinding them without redocking.
    """
    last_scorecard = None
    last_critique = None
    digest = Digest()
    elites: list[EliteMolecule]

    if round_index <= 1 or previous_round_dir is None:
        elites = elite_pool_from_starters(starter_seeds, known_scores)
    else:
        analysis_path = previous_round_dir / "docking_analysis.json"
        elites_path = previous_round_dir / "elites.json"
        if not analysis_path.is_file() or not elites_path.is_file():
            raise FileNotFoundError(
                f"Prior analysis artifacts required for round {round_index}: "
                f"{analysis_path.name} and {elites_path.name}"
            )
        analysis = _load_json(analysis_path)
        elites_payload = _load_json(elites_path)
        elites = elite_pool_from_analysis(elites_payload)
        shrink = any(
            m in (objective_prompt or "").lower()
            for m in ("phase 2", "shrink phase", "raise-then-shrink", "shrink toward")
        )
        if not elites:
            elites = elite_pool_from_starters(starter_seeds, known_scores)
        else:
            elites = merge_portfolio_into_elites(
                elites,
                starter_seeds,
                known_scores,
                max_portfolio=8 if shrink else 5,
                always_keep_at_least=-13.5 if shrink else None,
            )
        # Always keep Pareto near-hits (raw F2 × QED × scaffold), even when the
        # scalar elite archive is empty below elite_score_threshold.
        from strategy_planner.pareto_parents import (
            merge_pareto_into_elites,
            select_pareto_parents,
        )

        metric = analysis.get("optimization_metric") or {}
        weight = 10.0
        try:
            if metric.get("weight") is not None:
                weight = float(metric["weight"])
            elif required_metric_weight is not None:
                weight = float(required_metric_weight)
        except (TypeError, ValueError):
            weight = 10.0
        ranking = analysis.get("ranking") or []
        pareto = select_pareto_parents(
            elites,
            ranking=ranking,
            starter_seeds=starter_seeds,
            known_scores=known_scores,
            max_parents=6,
            weight=weight,
        )
        elites = merge_pareto_into_elites(elites, pareto, max_extra=6)

        if incubate_enabled or int(incubate_reserved_local_seats) > 0:
            from strategy_planner.incubate_parents import (
                INCUBATE_STATE_FILE,
                merge_incubates_into_elites,
                select_incubate_parents,
                update_incubate_state,
            )

            digest_preview = digest_from_analysis(analysis, elites_payload)
            promotions = select_incubate_parents(
                ranking,
                run_best=digest_preview.best_dock_so_far,
                weight=weight,
                dock_ceil=float(incubate_dock_ceil),
                qed_floor=float(incubate_qed_floor),
                f_margin=float(incubate_f_margin),
                max_parents=int(incubate_max_parents),
                explore_only=True,
            )
            state_path = None
            if run_dir is not None:
                state_path = Path(run_dir) / INCUBATE_STATE_FILE
            incubates = update_incubate_state(
                state_path,
                promotions,
                round_index=int(round_index),
                ttl_rounds=int(incubate_ttl_rounds),
            )
            elites = merge_incubates_into_elites(
                elites, incubates, max_extra=max(int(incubate_max_parents), 4)
            )
        last_scorecard = scorecard_from_analysis(analysis)
        digest = digest_from_analysis(analysis, elites_payload)

    if critique is not None:
        from strategy_planner.schemas import Critique

        last_critique = Critique.model_validate(critique)

    from strategy_planner.backtrack_archive import (
        ARCHIVE_FILE,
        archive_as_elite_molecules,
        load_backtrack_archive,
    )
    from strategy_planner.niche_slots import load_niche_slots
    from strategy_planner.schemas import NicheSlotsState

    prior_niches = niche_slots
    if prior_niches is None and previous_round_dir is not None:
        prior_niches = load_niche_slots(previous_round_dir / "niche_slots.json")
    if prior_niches is not None and not isinstance(prior_niches, NicheSlotsState):
        prior_niches = NicheSlotsState.model_validate(prior_niches)

    backtrack_pool = []
    archive = None
    if previous_round_dir is not None:
        archive = load_backtrack_archive(previous_round_dir.parent / ARCHIVE_FILE)
        if archive is None:
            archive = load_backtrack_archive(previous_round_dir / ARCHIVE_FILE)
    elif run_dir is not None:
        archive = load_backtrack_archive(Path(run_dir) / ARCHIVE_FILE)
    # Fresh run / empty archive: seed from global near-hits of prior runs.
    if (
        global_backtrack
        and (archive is None or not archive.members)
        and global_backtrack_path
    ):
        from strategy_planner.backtrack_archive import (
            archive_metric_compatible,
            seed_run_archive_from_global,
        )

        seed_dir = Path(run_dir) if run_dir is not None else (
            previous_round_dir.parent if previous_round_dir is not None else None
        )
        if seed_dir is not None:
            archive = seed_run_archive_from_global(
                seed_dir,
                global_backtrack_path,
                required_metric_kind=required_metric_kind,
                required_metric_weight=required_metric_weight,
            ) or archive
        if archive is None or not archive.members:
            loaded = load_backtrack_archive(global_backtrack_path)
            if archive_metric_compatible(
                loaded,
                required_kind=required_metric_kind,
                required_weight=required_metric_weight,
            ):
                archive = loaded
    backtrack_pool = archive_as_elite_molecules(archive)

    from strategy_planner.schemas import N_PER_WORKER, N_WORKERS

    topo: dict = {}
    if n_workers is not None:
        topo["n_workers"] = int(n_workers)
    else:
        topo["n_workers"] = N_WORKERS
    if n_per_worker is not None:
        topo["n_per_worker"] = int(n_per_worker)
    else:
        topo["n_per_worker"] = N_PER_WORKER

    return PlannerRequest(
        round_id=round_id,
        round_index=max(0, round_index - 1),  # 0-based schedule index
        human_objective=HumanObjective(
            target=target,
            goal="lower dockstring score",
            soft_threshold=soft_threshold,
            constraints={
                "mw": list(mw),
                **(
                    {"max_heavy_atoms": int(max_heavy_atoms)}
                    if max_heavy_atoms is not None
                    else {}
                ),
            },
        ),
        budgets=Budgets(
            max_propose=max_propose,
            max_dock_k=max_dock_k,
            max_rounds=max_rounds,
            rounds_remaining=rounds_remaining,
        ),
        last_scorecard=last_scorecard,
        last_critique=last_critique,
        elite_pool=elites,
        digest=digest,
        backtrack_pool=backtrack_pool,
        niche_slots=prior_niches,
        niche_local_patience=int(niche_local_patience),
        niche_max_similarity_to_leader=float(niche_max_similarity_to_leader),
        qed_niche_slots=int(qed_niche_slots),
        qed_niche_floor=float(qed_niche_floor),
        diversity_niche_qed_floor=(
            float(diversity_niche_qed_floor)
            if diversity_niche_qed_floor is not None
            else None
        ),
        max_locals_on_leader_scaffold=int(max_locals_on_leader_scaffold),
        incubate_reserved_local_seats=int(incubate_reserved_local_seats),
        mcts_enabled=bool(mcts_enabled),
        mcts_explore_c=float(mcts_explore_c),
        mcts_dock_leaf_n=int(mcts_dock_leaf_n),
        mcts_explore_reserve_frac=float(mcts_explore_reserve_frac),
        mcts_reward_baseline=(
            float(mcts_reward_baseline) if mcts_reward_baseline is not None else None
        ),
        mcts_macro_enabled=bool(mcts_macro_enabled),
        mcts_escape_rsi=int(mcts_escape_rsi),
        mcts_reseed_rsi=int(mcts_reseed_rsi),
        mcts_macro_global_grace=int(mcts_macro_global_grace),
        mcts_escape_sticky_rounds=int(mcts_escape_sticky_rounds),
        mcts_escape_landing_cooldown=int(mcts_escape_landing_cooldown),
        mcts_escape_fail_latch=bool(mcts_escape_fail_latch),
        mcts_escape_credit_margin=float(mcts_escape_credit_margin),
        champion_deplete_force_escape=bool(champion_deplete_force_escape),
        champion_deplete_escape_rsi=int(champion_deplete_escape_rsi),
        champion_stall_escape_rsi=int(champion_stall_escape_rsi),
        parent_board_enabled=bool(parent_board_enabled),
        parent_board_max_rows=int(parent_board_max_rows),
        parent_board_focus_k=int(parent_board_focus_k),
        allocation_memory_enabled=bool(allocation_memory_enabled),
        allocation_memory_max_rows=int(allocation_memory_max_rows),
        qed_polish_rounds=int(qed_polish_rounds),
        plateau_deepen_max_rsi=int(plateau_deepen_max_rsi),
        escape_phase_a_margin=float(escape_phase_a_margin),
        escape_soft_relative_to_frontier=bool(escape_soft_relative_to_frontier),
        escape_frontier_horizon=float(escape_frontier_horizon),
        novelty_rsi_start=int(novelty_rsi_start),
        novelty_rsi_full=int(novelty_rsi_full),
        novelty_rsi_max_weight=float(novelty_rsi_max_weight),
        best_f_pin_rsi=int(best_f_pin_rsi),
        qed_recovery_ttl=int(qed_recovery_ttl),
        diversify_focus_max_delta_f=float(diversify_focus_max_delta_f),
        lineage_rsi_half_life=(
            float(lineage_rsi_half_life) if lineage_rsi_half_life is not None else None
        ),
        lineage_rsi_hard_patience=int(lineage_rsi_hard_patience),
        lineage_dock_half_life=(
            float(lineage_dock_half_life)
            if lineage_dock_half_life is not None
            else None
        ),
        lineage_dock_hard_cap=int(lineage_dock_hard_cap),
        lineage_effort_metric=str(lineage_effort_metric or "n_docked"),
        objective=str(objective or "strong_diverse_lineages"),
        objective_prompt=objective_prompt,
        campaign_mode_enabled=bool(campaign_mode_enabled),
        force_escape_budget=bool(force_escape_budget),
        **topo,
    )


def _attach_niche_slots_meta(request: PlannerRequest, response: PlannerResponse) -> PlannerResponse:
    """Ensure response.meta carries updated sticky niche_slots for persistence."""
    if response.stop:
        return response
    meta = dict(response.meta or {})
    if meta.get("niche_slots") is not None:
        return response if response.meta == meta else response.model_copy(update={"meta": meta})

    from strategy_planner.niche_slots import update_niche_slots
    from strategy_planner.rules import niche_local_count_for
    from strategy_planner.schemas import EliteMolecule

    from strategy_planner.chemotype import chemotype_preferred_elites

    n_local = sum(1 for w in response.workers if w.mode == "local")
    n_niche = min(niche_local_count_for(request), n_local) if request.elite_pool else 0
    preferred: list[EliteMolecule] = list(chemotype_preferred_elites(request.elite_pool))
    preferred.extend(request.backtrack_pool or [])
    if request.dockstring_seed_picks is not None:
        for pick in request.dockstring_seed_picks.all_picks():
            preferred.append(
                EliteMolecule(
                    seed_id=pick.seed_id,
                    smiles=pick.smiles,
                    dock=pick.dock,
                )
            )
    from strategy_planner.rules import is_qed_pen_objective

    n_qed = 0
    div_floor = getattr(request, "diversity_niche_qed_floor", None)
    if is_qed_pen_objective(request):
        n_qed = min(n_niche, max(0, int(getattr(request, "qed_niche_slots", 0) or 0)))
        if div_floor is None:
            div_floor = 0.55
    state = update_niche_slots(
        request.niche_slots,
        request.elite_pool,
        n_slots=n_niche,
        patience=request.niche_local_patience,
        max_similarity_to_leader=request.niche_max_similarity_to_leader,
        round_index=request.round_index,
        preferred_parents=preferred or None,
        n_qed_slots=n_qed,
        qed_floor=float(getattr(request, "qed_niche_floor", 0.55) or 0.55),
        diversity_qed_floor=float(div_floor) if div_floor is not None else None,
    )
    meta["niche_slots"] = state.model_dump(mode="json")
    meta["n_niche_local"] = len(state.slots)
    meta["n_qed_niche_local"] = sum(1 for s in state.slots if s.kind == "qed")
    return response.model_copy(update={"meta": meta})


def plan_round(
    request: PlannerRequest,
    *,
    client=None,
    model: str = DEFAULT_MODEL,
    temperature: float = DEFAULT_TEMPERATURE,
    reasoning_effort: str = DEFAULT_REASONING_EFFORT,
    enable_thinking: bool = DEFAULT_ENABLE_THINKING,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    use_llm: bool = True,
    dockstring_seed_picks=None,
    run_dir: Path | None = None,
    tool_caps=None,
) -> PlannerResponse:
    """Run the Planner; optionally attach pick_dockstring_seeds tool results first."""
    from strategy_planner.tools import assign_reseed_parents, attach_picks_to_request

    working = request
    if dockstring_seed_picks is not None:
        working = attach_picks_to_request(request, dockstring_seed_picks)
    # Plateau parent board + allocation memory for soft LLM (no-op when disabled).
    if getattr(working, "parent_board_enabled", False):
        try:
            from strategy_planner.parent_board import build_parent_board
            from strategy_planner.rules import is_plateau

            memory = None
            mem_block = None
            if (
                run_dir is not None
                and getattr(working, "allocation_memory_enabled", False)
            ):
                from experiment_memory.allocation_journal import (
                    compact_allocation_memory_block,
                    parent_memory_stats,
                )

                memory = parent_memory_stats(run_dir)
                mem_block = compact_allocation_memory_block(
                    run_dir,
                    max_rows=int(
                        getattr(working, "allocation_memory_max_rows", 8) or 8
                    ),
                )
            if is_plateau(working):
                board = build_parent_board(
                    working,
                    max_rows=int(getattr(working, "parent_board_max_rows", 32) or 32),
                    memory=memory,
                )
                pb = board.model_dump(mode="json")
                if mem_block:
                    pb["_allocation_memory_block"] = mem_block
                if run_dir is not None:
                    pb["_run_dir"] = str(run_dir)
                working = working.model_copy(update={"parent_board": pb})
            elif mem_block:
                # Non-plateau: still expose allocation memory without a board.
                working = working.model_copy(
                    update={
                        "parent_board": {
                            "rows": [],
                            "run_best_f": None,
                            "plateau": False,
                            "_allocation_memory_block": mem_block,
                            "_run_dir": str(run_dir) if run_dir else None,
                        }
                    }
                )
        except Exception:
            pass
    response = run_planner(
        working,
        client=client,
        model=model,
        temperature=temperature,
        reasoning_effort=reasoning_effort,
        enable_thinking=enable_thinking,
        max_attempts=max_attempts,
        use_llm=use_llm,
    )
    # Ensure explore parents are filled even if the LLM left them null.
    if working.dockstring_seed_picks is not None:
        response = assign_reseed_parents(response, working.dockstring_seed_picks)
    response = _attach_niche_slots_meta(working, response)
    from strategy_planner.campaign_inbox import load_campaign_inbox
    from strategy_planner.enforce import enforce_plan_safety, retain_focus_workers
    from strategy_planner.strategist import run_strategist

    inbox = load_campaign_inbox(run_dir) if run_dir is not None else None
    working, response, _decision = run_strategist(
        working, response, campaign_inbox=inbox, tool_caps=tool_caps
    )
    # Consume one QED-recovery TTL after the strategist has used sticky parents.
    if run_dir is not None:
        try:
            from strategy_planner.qed_pen_escape import tick_qed_recovery

            tick_qed_recovery(run_dir)
        except Exception:
            pass
    # Optional MCTS allocation overlay (no-op unless planner.mcts_enabled).
    from strategy_planner.mcts_policy import apply_mcts_policy

    soft_thr = None
    obj = getattr(working, "human_objective", None)
    if obj is not None and getattr(obj, "soft_threshold", None) is not None:
        try:
            soft_thr = float(obj.soft_threshold)
        except (TypeError, ValueError):
            soft_thr = None
    run_best = None
    sc = getattr(working, "last_scorecard", None)
    if sc is not None and getattr(sc, "best_dock", None) is not None:
        try:
            run_best = float(sc.best_dock)
        except (TypeError, ValueError):
            run_best = None
    if run_best is None:
        digest = getattr(working, "digest", None)
        if digest is not None and getattr(digest, "best_dock_so_far", None) is not None:
            try:
                run_best = float(digest.best_dock_so_far)
            except (TypeError, ValueError):
                run_best = None
    mcts_baseline = getattr(working, "mcts_reward_baseline", None)
    try:
        mcts_baseline = float(mcts_baseline) if mcts_baseline is not None else None
    except (TypeError, ValueError):
        mcts_baseline = None
    mcts_settings = {
        "mcts_enabled": bool(getattr(working, "mcts_enabled", False)),
        "mcts_explore_c": float(getattr(working, "mcts_explore_c", 1.4) or 1.4),
        "mcts_dock_leaf_n": int(getattr(working, "mcts_dock_leaf_n", 24) or 24),
        "mcts_explore_reserve_frac": float(
            getattr(working, "mcts_explore_reserve_frac", 0.25) or 0.25
        ),
        "soft_threshold": soft_thr,
        "run_best": run_best,
        "mcts_reward_baseline": mcts_baseline,
        "mcts_macro_enabled": bool(getattr(working, "mcts_macro_enabled", False)),
        "mcts_escape_rsi": int(getattr(working, "mcts_escape_rsi", 3) or 3),
        "mcts_reseed_rsi": int(getattr(working, "mcts_reseed_rsi", 6) or 6),
        "mcts_macro_global_grace": int(
            2
            if getattr(working, "mcts_macro_global_grace", None) is None
            else getattr(working, "mcts_macro_global_grace")
        ),
        "mcts_escape_sticky_rounds": max(
            1, int(getattr(working, "mcts_escape_sticky_rounds", 2) or 2)
        ),
        "mcts_escape_landing_cooldown": max(
            0,
            int(
                1
                if getattr(working, "mcts_escape_landing_cooldown", 1) is None
                else getattr(working, "mcts_escape_landing_cooldown", 1)
            ),
        ),
        "mcts_escape_fail_latch": bool(
            getattr(working, "mcts_escape_fail_latch", True)
        ),
        "mcts_escape_credit_margin": float(
            1.0
            if getattr(working, "mcts_escape_credit_margin", 1.0) is None
            else getattr(working, "mcts_escape_credit_margin", 1.0)
        ),
        "champion_deplete_force_escape": bool(
            getattr(working, "champion_deplete_force_escape", True)
        ),
        "champion_deplete_escape_rsi": max(
            0, int(getattr(working, "champion_deplete_escape_rsi", 2) or 0)
        ),
        "champion_stall_escape_rsi": max(
            0, int(getattr(working, "champion_stall_escape_rsi", 8) or 0)
        ),
        "rounds_since_improvement": int(
            getattr(getattr(working, "digest", None), "rounds_since_improvement", 0) or 0
        ),
        "rounds_since_parent_improvement": int(
            getattr(
                getattr(working, "digest", None),
                "rounds_since_parent_improvement",
                0,
            )
            or 0
        ),
        "tool_parent_gate": getattr(working, "tool_parent_gate", None),
    }
    focus_draft = response
    response = apply_mcts_policy(
        working,
        response,
        enabled=bool(mcts_settings["mcts_enabled"]),
        run_dir=run_dir,
        settings=mcts_settings,
    )
    max_locals = getattr(working, "max_locals_on_leader_scaffold", 2)
    response = enforce_plan_safety(
        working,
        response,
        max_locals_on_leader_scaffold=int(max_locals),
        incubate_reserved_local_seats=int(
            getattr(working, "incubate_reserved_local_seats", 0) or 0
        ),
        lineage_rsi_half_life=getattr(working, "lineage_rsi_half_life", None),
        lineage_rsi_hard_patience=int(
            getattr(working, "lineage_rsi_hard_patience", 20) or 20
        ),
        lineage_dock_half_life=getattr(working, "lineage_dock_half_life", 24.0),
        lineage_dock_hard_cap=int(
            getattr(working, "lineage_dock_hard_cap", 64) or 64
        ),
        lineage_effort_metric=str(
            getattr(working, "lineage_effort_metric", "n_docked") or "n_docked"
        ),
    )
    return retain_focus_workers(working, response, focus_draft)
