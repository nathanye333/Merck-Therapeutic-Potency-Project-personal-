"""Typed contracts for the Strategy Planner."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from molecular_designer.schemas import SearchMode, coerce_smarts_list, validate_smarts_list

N_WORKERS = 10
N_PER_WORKER = 5
N_PROPOSE_TOTAL = N_WORKERS * N_PER_WORKER  # 50
# Optional planner overrides may raise workers / shrink n_per_worker (widen recipe).
MAX_N_WORKERS = 32
MAX_N_PER_WORKER = 10


def propose_total(n_workers: int = N_WORKERS, n_per_worker: int = N_PER_WORKER) -> int:
    return int(n_workers) * int(n_per_worker)


class HumanObjective(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str = "F2"
    goal: str = "lower dockstring score"
    soft_threshold: float | None = None
    constraints: dict = Field(default_factory=dict)


class Budgets(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_propose: int = Field(ge=1)
    max_dock_k: int = Field(ge=0)
    max_rounds: int = Field(ge=1)
    rounds_remaining: int = Field(ge=0)
    tokens_remaining: int | None = None


class Scorecard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    validity: float | None = None
    success_rate: float | None = None
    mean_dock: float | None = None
    best_dock: float | None = None
    mean_parent_relative_improvement: float | None = None
    novelty_rate: float | None = None
    diversity_n_scaffolds: int | None = None
    diversity_mean_pairwise: float | None = None
    consensus_rate: float | None = None
    n_docked: int | None = None
    cost: dict | None = None
    top_ids: list[str] = Field(default_factory=list)
    weak_series_ids: list[str] = Field(default_factory=list)


class Critique(BaseModel):
    model_config = ConfigDict(extra="forbid")

    promote_ids: list[str] = Field(default_factory=list)
    demote_ids: list[str] = Field(default_factory=list)
    mix_hint: str | None = None
    motif_rules: list[str] = Field(default_factory=list)
    notes: str | None = None


class EliteMolecule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    seed_id: str
    smiles: str
    dock: float | None = None
    chemprop: float | None = None
    scaffold_id: str | None = None
    novelty_flag: bool | None = None
    n_children: int | None = None
    last_improved_round: int | None = None
    short_label: str | None = None
    mode: SearchMode | None = None


class Digest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    avoid_smarts: list[str] = Field(default_factory=list)
    hypotheses: list[str] = Field(default_factory=list)
    calibration_notes: list[str] = Field(default_factory=list)
    rounds_since_improvement: int = 0
    # Consecutive rounds with no near-champion child-beats-parent (MCTS macro escape/reseed).
    rounds_since_parent_improvement: int = 0
    best_dock_so_far: float | None = None

    @field_validator("avoid_smarts")
    @classmethod
    def check_avoid_smarts(cls, value: list[str]) -> list[str]:
        return validate_smarts_list(value, field_name="avoid_smarts")


class TrajectoryHint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    similar_seed_id: str | None = None
    tool_or_mix_plan: str | None = None
    note: str | None = None
    # Separate bounded JSON facts; legacy note/aggregate limits remain unchanged.
    structure_observations: str | None = Field(default=None, max_length=9000)


class DockstringSeedPick(BaseModel):
    """One parent molecule returned by the pick_dockstring_seeds planner tool."""

    model_config = ConfigDict(extra="forbid")

    seed_id: str
    smiles: str
    dock: float | None = None
    scaffold: str | None = None
    role: Literal["diverse", "explore", "candidate"] = "candidate"
    source: str = "dockstring_pick_dockstring_seeds"
    cluster: int | None = None


class CrossoverChild(BaseModel):
    """One child molecule from deterministic BRICS crossover."""

    model_config = ConfigDict(extra="forbid")

    smiles: str
    parent_a: str
    parent_b: str
    source: str = "brics_crossover"


class CrossoverPicks(BaseModel):
    """Children produced by the brics_crossover planner tool."""

    model_config = ConfigDict(extra="forbid")

    tool: str = "brics_crossover"
    arguments: dict = Field(default_factory=dict)
    children: list[CrossoverChild] = Field(default_factory=list)
    status: Literal["ok", "empty", "failed"] = "ok"
    error_type: str | None = None


class DockstringSeedPicks(BaseModel):
    """Shortlist of DOCKSTRING parents for the planner to choose from.

    Prefer ``candidates`` (planner-selected). ``diverse`` / ``explore`` remain for
    older role-split callers and are also valid membership sources.
    """

    model_config = ConfigDict(extra="forbid")

    tool: str = "pick_dockstring_seeds"
    arguments: dict = Field(default_factory=dict)
    candidates: list[DockstringSeedPick] = Field(default_factory=list)
    diverse: list[DockstringSeedPick] = Field(default_factory=list)
    explore: list[DockstringSeedPick] = Field(default_factory=list)

    def all_picks(self) -> list[DockstringSeedPick]:
        """Flat shortlist: candidates if present, else role-split lists."""
        if self.candidates:
            return list(self.candidates)
        return list(self.diverse) + list(self.explore)


class NicheSlot(BaseModel):
    """One sticky niche-local parent (far-from-leader or high-QED)."""

    model_config = ConfigDict(extra="forbid")

    slot_id: str
    seed_id: str
    smiles: str
    best_dock: float | None = None
    rounds_since_improvement: int = 0
    admitted_round: int = 0
    sim_to_leader: float | None = None
    # diversity = far-from-leader chemotype; qed = high-QED f-optimizing parent.
    kind: Literal["diversity", "qed"] = "diversity"
    qed: float | None = None


class NicheSlotsState(BaseModel):
    """Persisted sticky niche-local assignments across rounds."""

    model_config = ConfigDict(extra="forbid")

    slots: list[NicheSlot] = Field(default_factory=list)
    patience: int = 4
    max_similarity_to_leader: float = 0.70
    round_index: int = 0
    qed_floor: float | None = None


class PlannerRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_id: str
    round_index: int = Field(ge=0)
    human_objective: HumanObjective = Field(default_factory=HumanObjective)
    budgets: Budgets
    last_scorecard: Scorecard | None = None
    last_critique: Critique | None = None
    elite_pool: list[EliteMolecule] = Field(default_factory=list)
    digest: Digest = Field(default_factory=Digest)
    f2_feedback: dict | None = None
    qed_potency_action_enabled: bool = False
    qed_potency_decision_required: bool = False
    optional_trajectory_hint: TrajectoryHint | None = None
    # Filled when the planner tool pick_dockstring_seeds runs (usually on plateau).
    dockstring_seed_picks: DockstringSeedPicks | None = None
    # In-run diverse docked archive for niche preferred_parents / backtrack.
    backtrack_pool: list[EliteMolecule] = Field(default_factory=list)
    # Sticky niche-local parents (far-from-leader elite SAR); updated each round.
    niche_slots: NicheSlotsState | None = None
    niche_local_patience: int = 4
    niche_max_similarity_to_leader: float = 0.70
    # Reserved sticky locals for high-QED parents (f2_qed_pen campaigns).
    qed_niche_slots: int = Field(default=0, ge=0)
    qed_niche_floor: float = Field(default=0.55, gt=0.0, le=1.0)
    # When set, diversity niches must also clear this QED (anti-grease).
    diversity_niche_qed_floor: float | None = Field(default=None, ge=0.0, le=1.0)
    # Cap how many local workers may stay on the run-best Murcko scaffold.
    max_locals_on_leader_scaffold: int = Field(default=2, ge=0)
    # Force N local workers onto soft-incubated explore parents (0 = off).
    incubate_reserved_local_seats: int = Field(default=0, ge=0)
    # Optional MCTS/UCB allocation module (false = strategist owns tool mix).
    mcts_enabled: bool = False
    mcts_explore_c: float = Field(default=1.4, gt=0.0)
    mcts_dock_leaf_n: int = Field(default=24, ge=0)
    mcts_explore_reserve_frac: float = Field(default=0.25, ge=0.0, le=1.0)
    # Fallback MCTS reward baseline when run-best is unknown (round 1).
    # Reward = baseline - dock; prefer run-best when available.
    mcts_reward_baseline: float | None = None
    # Macro policy bandit (grind / escape / reseed) for island hopping.
    # Gates use max(parent_rsi, global_rsi - mcts_macro_global_grace).
    mcts_macro_enabled: bool = False
    mcts_escape_rsi: int = Field(default=3, ge=0)
    mcts_reseed_rsi: int = Field(default=6, ge=0)
    mcts_macro_global_grace: int = Field(default=2, ge=0)
    # Sticky escape episode + optional grind landing; failed latch skips landing.
    mcts_escape_sticky_rounds: int = Field(default=2, ge=1)
    mcts_escape_landing_cooldown: int = Field(default=1, ge=0)
    mcts_escape_fail_latch: bool = True
    mcts_escape_credit_margin: float = Field(default=1.0, ge=0.0)
    # Peak Me/F exhausted or long stall → force escape even when UCB prefers grind.
    champion_deplete_force_escape: bool = True
    champion_deplete_escape_rsi: int = Field(default=2, ge=0)
    champion_stall_escape_rsi: int = Field(default=8, ge=0)
    # Lineage seat decay: RSI × dock-effort (None RSI half-life = off).
    lineage_rsi_half_life: float | None = Field(default=None, gt=0.0)
    lineage_rsi_hard_patience: int = Field(default=20, ge=1)
    # Molecules docked (or unique) half-life / hard cap for effort decay.
    lineage_dock_half_life: float | None = Field(default=24.0, gt=0.0)
    lineage_dock_hard_cap: int = Field(default=64, ge=1)
    # Effort metric from lineage_summary: n_docked | n_unique.
    lineage_effort_metric: str = "n_docked"
    # Run objective for the strategist planner (Phase 1 stub / Phase 2 stance).
    objective: str = "strong_diverse_lineages"
    objective_prompt: str | None = None
    # When True, near soft_threshold plateaus grind ≤−13.7 Murckos. When False,
    # that band triggers scaffold escape (diversify / avoid saturated leaders)
    # instead of exploit — and Phase B soft overrides will not undo it.
    campaign_mode_enabled: bool = True
    # Meta/inbox forced scaffold-escape budget (overrides Phase-B local grind).
    force_escape_budget: bool = False
    # Optional lineage rollup from experiment memory (attached when available).
    lineage_summary: dict | None = None
    # Optional rolling molecular-edit win-rate trends (attached when available).
    edit_trends: dict | None = None
    # Plateau parent board (soft-LLM seat picks); None/empty when not plateau.
    parent_board: dict | None = None
    parent_board_enabled: bool = False
    parent_board_max_rows: int = Field(default=32, ge=1)
    parent_board_focus_k: int = Field(default=4, ge=1)
    allocation_memory_enabled: bool = False
    allocation_memory_max_rows: int = Field(default=8, ge=1)
    # f2_qed_pen escape rails (polish / pin / recovery).
    qed_polish_rounds: int = Field(default=6, ge=0)
    # After this RSI, abandon deepen / local grind and force diversify escape.
    plateau_deepen_max_rsi: int = Field(default=12, ge=0)
    # Best > soft_threshold + margin → treat as far-from-soft (escape, not deepen).
    escape_phase_a_margin: float = Field(default=0.8, ge=0.0)
    # When True, soft-distance / soft-lineage escape gates engage only once the
    # frontier is within escape_frontier_horizon of absolute soft_threshold.
    escape_soft_relative_to_frontier: bool = False
    escape_frontier_horizon: float = Field(default=2.5, ge=0.0)
    # Selection: raise novelty weight as RSI climbs (controller scales PortfolioSelector).
    novelty_rsi_start: int = Field(default=3, ge=0)
    novelty_rsi_full: int = Field(default=12, ge=1)
    novelty_rsi_max_weight: float = Field(default=0.40, ge=0.0, le=1.0)
    best_f_pin_rsi: int = Field(default=12, ge=0)
    qed_recovery_ttl: int = Field(default=3, ge=1)
    # Diversify focus: drop board seats farther than this δF from run-best.
    diversify_focus_max_delta_f: float = Field(default=1.25, ge=0.0)
    # Designer topology (defaults = classic 10×5=50). Widen configs raise workers.
    n_workers: int = Field(default=N_WORKERS, ge=1, le=MAX_N_WORKERS)
    n_per_worker: int = Field(default=N_PER_WORKER, ge=1, le=MAX_N_PER_WORKER)

    @property
    def propose_total(self) -> int:
        return propose_total(self.n_workers, self.n_per_worker)


class ModeCounts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    local: int = Field(ge=0)
    diverse: int = Field(ge=0)
    explore: int = Field(ge=0)

    @model_validator(mode="after")
    def validate_nonnegative_total(self) -> ModeCounts:
        if self.local + self.diverse + self.explore < 1:
            raise ValueError("mode counts must include at least one worker")
        return self

    @property
    def total(self) -> int:
        return self.local + self.diverse + self.explore

    def as_fractions(self) -> dict[str, float]:
        n = self.total
        return {
            "local": self.local / n,
            "diverse": self.diverse / n,
            "explore": self.explore / n,
        }


def scale_mode_counts(
    local: int,
    explore: int,
    n_workers: int,
    *,
    base_workers: int = N_WORKERS,
) -> ModeCounts:
    """Scale a base-(local, explore) mix (diverse=0) onto ``n_workers`` slots."""
    if n_workers == base_workers:
        return ModeCounts(local=local, diverse=0, explore=explore)
    if n_workers < 1:
        raise ValueError("n_workers must be >= 1")
    loc = int(round(local * n_workers / base_workers))
    loc = max(0, min(n_workers, loc))
    if local > 0 and loc < 1 and n_workers > 1:
        loc = 1
    exp = n_workers - loc
    if explore > 0 and exp < 1 and n_workers > 1:
        exp = 1
        loc = n_workers - 1
    return ModeCounts(local=loc, diverse=0, explore=exp)


class NoveltyPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reject_exact_library: bool = True
    soft_penalize_tanimoto_ge: float | None = 0.7


class RoundSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    n_propose: int = N_PROPOSE_TOTAL
    mix: ModeCounts
    dock_k: int = Field(ge=0)
    novelty: NoveltyPolicy = Field(default_factory=NoveltyPolicy)
    local_sim_to_parent: tuple[float, float] = (0.4, 0.7)
    global_avoid_smarts: list[str] = Field(default_factory=list)

    @field_validator("global_avoid_smarts")
    @classmethod
    def check_global_avoid(cls, value: list[str]) -> list[str]:
        # LLM plans: drop unparseable SMARTS instead of rejecting the whole plan.
        return coerce_smarts_list(value)


class WorkerPacket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    worker_id: str
    seed_id: str | None = None
    smiles: str | None = None
    mode: SearchMode
    dock: float | None = None
    chemprop: float | None = None
    instruction: str
    keep_smarts: list[str] = Field(default_factory=list)
    avoid_smarts: list[str] = Field(default_factory=list)
    n_propose: int = N_PER_WORKER
    sim_to_parent: tuple[float, float] | None = None

    @field_validator("keep_smarts")
    @classmethod
    def check_keep(cls, value: list[str]) -> list[str]:
        # LLM plans: drop unparseable SMARTS instead of rejecting the whole plan.
        return coerce_smarts_list(value)

    @field_validator("avoid_smarts")
    @classmethod
    def check_avoid(cls, value: list[str]) -> list[str]:
        return coerce_smarts_list(value)

    @model_validator(mode="after")
    def validate_mode_fields(self) -> WorkerPacket:
        if self.n_propose < 1:
            raise ValueError("each worker must propose at least 1 candidate")
        if self.mode == "local":
            if not self.smiles or not self.seed_id:
                raise ValueError("local workers require seed_id and smiles")
            if self.sim_to_parent is None:
                raise ValueError("local workers require sim_to_parent")
            lo, hi = self.sim_to_parent
            if not (0.0 <= lo <= hi <= 1.0):
                raise ValueError("sim_to_parent must satisfy 0 <= lo <= hi <= 1")
        else:
            # Diverse/explore may carry DOCKSTRING reseed parents (paired fields).
            if (self.smiles is None) != (self.seed_id is None):
                raise ValueError(
                    f"{self.mode} workers require both seed_id and smiles, or neither"
                )
            if self.sim_to_parent is not None:
                lo, hi = self.sim_to_parent
                if not (0.0 <= lo <= hi <= 1.0):
                    raise ValueError("sim_to_parent must satisfy 0 <= lo <= hi <= 1")
        return self


class PlannerResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    round_id: str
    stop: bool = False
    stop_reason: str | None = None
    round_spec: RoundSpec | None = None
    workers: list[WorkerPacket] = Field(default_factory=list)
    rationale_short: str = ""
    meta: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_stop_or_workers(self) -> PlannerResponse:
        if self.stop:
            if self.workers:
                raise ValueError("stop=true responses must have empty workers")
            return self
        if self.round_spec is None:
            raise ValueError("continuing plans require round_spec")
        n_workers = len(self.workers)
        if n_workers < 1:
            raise ValueError("continuing plans require at least one worker")
        ids = [w.worker_id for w in self.workers]
        if len(set(ids)) != n_workers:
            raise ValueError("worker_id values must be unique")
        if sum(w.n_propose for w in self.workers) != self.round_spec.n_propose:
            raise ValueError("sum(worker.n_propose) must equal round_spec.n_propose")
        n_per = {w.n_propose for w in self.workers}
        if len(n_per) != 1:
            raise ValueError("all workers must share the same n_propose")
        if self.round_spec.mix.total != n_workers:
            raise ValueError("round_spec.mix must sum to the number of workers")
        counts = {"local": 0, "diverse": 0, "explore": 0}
        for worker in self.workers:
            counts[worker.mode] += 1
        mix = self.round_spec.mix
        if (
            counts["local"] != mix.local
            or counts["diverse"] != mix.diverse
            or counts["explore"] != mix.explore
        ):
            raise ValueError("worker mode counts must match round_spec.mix")
        return self


def schedule_mode_counts(
    round_index: int,
    n_workers: int = N_WORKERS,
) -> ModeCounts:
    """Explore-first schedule with diverse folded into local (niche-local SAR).

    ``diverse`` is always 0; former diverse counts are part of ``local`` and tracked
    separately via ``schedule_niche_local_count``. When ``n_workers`` ≠ 10, the
    classic 10-slot ratios are scaled.
    """
    if round_index <= 1:
        return scale_mode_counts(4, 6, n_workers)
    if round_index <= 3:
        return scale_mode_counts(7, 3, n_workers)
    return scale_mode_counts(9, 1, n_workers)


def schedule_niche_local_count(round_index: int) -> int:
    """How many of the local workers are sticky niche-local (former diverse count)."""
    if round_index <= 1:
        return 3
    if round_index <= 3:
        return 4
    return 3
