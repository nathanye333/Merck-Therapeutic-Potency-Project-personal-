"""Deterministic rules Planner (fallback / round-0 policy)."""

from __future__ import annotations

from rdkit import Chem
from rdkit.Chem import Descriptors

from strategy_planner.niche_slots import (
    DEFAULT_NICHE_MAX_SIM_TO_LEADER,
    DEFAULT_NICHE_PATIENCE,
    elite_for_slot,
    update_niche_slots,
)
from strategy_planner.schemas import (
    EliteMolecule,
    N_WORKERS,
    ModeCounts,
    NoveltyPolicy,
    PlannerRequest,
    PlannerResponse,
    RoundSpec,
    WorkerPacket,
    scale_mode_counts,
    schedule_mode_counts,
    schedule_niche_local_count,
)
from strategy_planner.tools import assign_reseed_parents


def _clamp_counts(
    local: int,
    diverse: int,
    explore: int,
    n_workers: int = N_WORKERS,
) -> ModeCounts:
    total = local + diverse + explore
    if total != n_workers:
        # Normalize by truncating from explore first, then diverse.
        values = [max(0, local), max(0, diverse), max(0, explore)]
        while sum(values) > n_workers:
            for i in (2, 1, 0):
                if values[i] > 0 and sum(values) > n_workers:
                    values[i] -= 1
        while sum(values) < n_workers:
            values[2] += 1
        local, diverse, explore = values
    # Keep at least one local if any elite exists and we had local intent.
    return ModeCounts(local=local, diverse=diverse, explore=explore)


PLATEAU_ROUNDS = 2
DEEP_PLATEAU_ROUNDS = 5
# Minimum explore workers once the run is plateaued (escape dock budget).
PLATEAU_EXPLORE_FLOOR = 3
# Shallow plateau: locals include niche-local SAR; explore for Dockstring hops.
PLATEAU_MIX = ModeCounts(local=6, diverse=0, explore=4)
PLATEAU_NICHE_LOCAL = 3
# Deep plateau: grind top / near-best harder; keep niche + escape explore floor.
DEEP_PLATEAU_MIX = ModeCounts(local=7, diverse=0, explore=3)
DEEP_PLATEAU_NICHE_LOCAL = 2
# QED-pen Phase A / forced escape: invert deep plateau toward scaffold hops.
QED_PEN_ESCAPE_DEEP_MIX = ModeCounts(local=3, diverse=0, explore=7)
QED_PEN_ESCAPE_DEEP_NICHE_LOCAL = 1
# Elites within this dock window of run-best are preferred exploit-local parents (minimize).
NEAR_BEST_DOCK_DELTA = 1.0

NICHE_LOCAL_INSTRUCTION = (
    "Niche-local SAR on this distant elite: small linker/substituent/ring tweaks; "
    "preserve this chemotype; do not migrate toward the run-best core."
)

QED_NICHE_LOCAL_INSTRUCTION = (
    "High-QED niche-local SAR on this parent: KEEP QED ≥ 0.85 while deepening docking "
    "toward F2 ≈ −11…−12 (f = F2+10*(1-QED) ≈ −10). Prefer contact/H-bond / modest halogen "
    "edits that buy dock without greasing out; reject QED~0.3 / F2~−15 cliffs; "
    "preserve this chemotype."
)

ESCAPE_EXPLORE_INSTRUCTION = (
    "Escape explore: invent a NEW F2 chemotype (different Murcko from the run-best); "
    "prefer lower MW and heavy-atom count than current elites; larger scaffold jumps OK; "
    "do not migrate toward or decorate the run-best core; druglike; no verbatim drug copies."
)

BEAT_VINA_ESCAPE_EXPLORE_INSTRUCTION = (
    "Escape explore: invent a NEW F2 chemotype (different Murcko from the run-best); "
    "larger/greasier scaffolds OK within run MW/HA limits; potency over druglikeness; "
    "do not migrate toward or decorate the run-best core; no verbatim drug copies."
)

SHRINK_ESCAPE_EXPLORE_INSTRUCTION = (
    "Escape explore: invent a NEW F2 chemotype under MW≤500 / HA≤36; still push docking "
    "toward soft_threshold; do not grow size to chase score; no verbatim drug copies."
)

SHRINK_LOCAL_INSTRUCTION = (
    "Shrink oversize parent: strip F/CF₃/Me or shorten linkers so the child passes "
    "MW≤500 / HA≤36 while holding dock as close to the parent (ideally ≤ −14) as "
    "possible; preserve the productive core; do not grow size."
)

GROW_LOCAL_INSTRUCTION = (
    "Grow lean parent: add Me/F/small ring/short linker to improve docking toward "
    "soft_threshold while staying under MW≤500 / HA≤36 / rot≤8; keep QED high when "
    "possible; preserve the productive core; do not jump to greasy unrelated scaffolds."
)

LEAN_QED_ESCAPE_EXPLORE_INSTRUCTION = (
    "Escape explore: invent a NEW F2 chemotype under MW≤400 / HA≤30 / rot≤6; "
    "maximize QED while pushing docking toward soft_threshold; lean and druglike; "
    "no verbatim drug copies."
)

QED_PEN_ESCAPE_EXPLORE_INSTRUCTION = (
    "Escape explore: invent a NEW F2 Murcko scaffold (not a decorator of the run-best) "
    "aimed at competitive f = F2 + 10*(1-QED). Each explore worker must try a DIFFERENT "
    "ring system / topology (fused heteroaryl, spiro, macrocycle-like, distinct linkers). "
    "Keep QED≥0.65; reject adamantyl grease and the −10.45 lineage. Size similar to elites "
    "is OK — do NOT shrink to tiny mono-ring toy fragments. Goal is diverse scaffolds we "
    "can actually dock and score; no verbatim drug copies."
)

QED_PEN_LOCAL_INSTRUCTION = (
    "Local SAR to improve f = F2 + 10*(1-QED): if parent QED is high (≥0.85), deepen F2 "
    "toward −11…−12 while holding QED; if parent is greasy, raise QED / trim bulk rather than "
    "chasing more-negative F2. Prefer edits that help both (or trade little QED for a real "
    "dock gain); reject QED~0.3 F2-cliffs that raise f; preserve the productive core."
)

# Dedicated QED-lift caste: do NOT dual-optimize; raise QED while holding dock.
QED_LIFT_LOCAL_INSTRUCTION = (
    "QED-LIFT specialist (not dual-obj): parent already docks strongly. PRIMARY goal: raise "
    "QED toward ≥0.78–0.85 while HOLDING F2 within ~0.3 kcal of the parent. Edits: shrink/"
    "remove Me-cyclohexyl→cyclopentyl/cyclobutyl/iPr; strip one peripheral F; trim aromatic "
    "Me; keep amide + fused core / H-bond vector. Reject greasier analogs even if F2 improves. "
    "Optimize f = F2 + 10*(1-QED) via QED, not via deeper Vina."
)

QED_LIFT_LOCAL_SLOTS = 4
QED_LIFT_QED_CEILING = 0.75
# Only lift parents that already dock hard (implied F2 = f - 10*(1-QED)).
QED_LIFT_MAX_IMPLIED_F2 = -12.8
# High-QED parents get a complementary F2-deepen caste.
F2_DEEPEN_LOCAL_INSTRUCTION = (
    "F2-DEEPEN specialist: parent QED is already high (≥0.78). PRIMARY goal: deepen F2 "
    "toward −13…−14 while HOLDING QED ≥0.78. Prefer contact/H-bond / modest halogen / aza "
    "edits that buy dock without greasing out. Reject QED drops below 0.75. Optimize "
    "f = F2 + 10*(1-QED) via docking, not via lipophilic bulk."
)
F2_DEEPEN_LOCAL_SLOTS = 2
F2_DEEPEN_QED_FLOOR = 0.78

# How many local workers must stay on oversize (−14-class) parents during shrink phase.
SHRINK_LOCAL_SLOTS = 4
# How many local workers must stay on lean parents during grow phase.
GROW_LOCAL_SLOTS = 4
# Elites at or under this MW (within grow caps) are preferred grow parents.
GROW_LEAN_MW_MAX = 420.0
GROW_LEAN_HA_MAX = 32

_BEAT_VINA_OBJECTIVE_MARKERS = (
    "beat vina",
    "beat_vina",
    "potent first",
    "druglikeness later",
)

_SHRINK_OBJECTIVE_MARKERS = (
    "phase 2",
    "shrink phase",
    "raise-then-shrink",
    "shrink toward",
)

_GROW_OBJECTIVE_MARKERS = (
    "grow phase",
    "phase 2 / grow",
    "grow widen",
    "lean-then-grow (phase 2",
    "grow lean",
)

_LEAN_QED_OBJECTIVE_MARKERS = (
    "qed-lean",
    "lean+qed",
    "phase 1 / qed",
    "lean-then-grow (phase 1",
)

_QED_PEN_OBJECTIVE_MARKERS = (
    "qed-pen",
    "f2_qed_pen",
    "f2 + 10*(1-qed)",
    "f = f2 + 10*(1-qed)",
    "optimization_metric=f2_qed_pen",
    "10*(1-qed)",
)


def is_grow_objective(request: PlannerRequest) -> bool:
    text = f"{request.objective or ''} {request.objective_prompt or ''}".lower()
    return any(marker in text for marker in _GROW_OBJECTIVE_MARKERS)


def is_lean_qed_objective(request: PlannerRequest) -> bool:
    text = f"{request.objective or ''} {request.objective_prompt or ''}".lower()
    return any(marker in text for marker in _LEAN_QED_OBJECTIVE_MARKERS)


def is_qed_pen_objective(request: PlannerRequest) -> bool:
    text = f"{request.objective or ''} {request.objective_prompt or ''}".lower()
    return any(marker in text for marker in _QED_PEN_OBJECTIVE_MARKERS)


def is_shrink_objective(request: PlannerRequest) -> bool:
    """Raise-then-shrink phase 2. Grow curriculum must not match via bare 'phase 2'."""
    if is_grow_objective(request) or is_lean_qed_objective(request) or is_qed_pen_objective(
        request
    ):
        return False
    text = f"{request.objective or ''} {request.objective_prompt or ''}".lower()
    return any(marker in text for marker in _SHRINK_OBJECTIVE_MARKERS)


def size_caps(request: PlannerRequest) -> tuple[float, int]:
    """Max MW / heavy atoms for 'fits limits' (shrink parents are those that exceed)."""
    cons = request.human_objective.constraints or {}
    mw = cons.get("mw")
    if isinstance(mw, (list, tuple)) and len(mw) >= 2:
        max_mw = float(mw[1])
    else:
        max_mw = 500.0
    raw_ha = cons.get("max_heavy_atoms", cons.get("max_ha"))
    if raw_ha is not None:
        max_ha = int(raw_ha)
    elif is_shrink_objective(request) or is_grow_objective(request):
        max_ha = 36
    elif is_lean_qed_objective(request):
        max_ha = 30
    else:
        max_ha = 10**9
    return max_mw, max_ha


def elite_is_oversize(elite: EliteMolecule, request: PlannerRequest) -> bool:
    mol = Chem.MolFromSmiles(elite.smiles or "")
    if mol is None:
        return False
    max_mw, max_ha = size_caps(request)
    return Descriptors.MolWt(mol) > max_mw or mol.GetNumHeavyAtoms() > max_ha


def elite_is_lean_grow_parent(elite: EliteMolecule, request: PlannerRequest) -> bool:
    """True if elite fits grow caps and still has room to add mass."""
    mol = Chem.MolFromSmiles(elite.smiles or "")
    if mol is None:
        return False
    max_mw, max_ha = size_caps(request)
    mw = float(Descriptors.MolWt(mol))
    ha = int(mol.GetNumHeavyAtoms())
    if mw > max_mw or ha > max_ha:
        return False
    return mw <= GROW_LEAN_MW_MAX or ha <= GROW_LEAN_HA_MAX


def oversize_elites(request: PlannerRequest) -> list[EliteMolecule]:
    """Best-first elites that exceed run MW/HA caps (shrink parents)."""
    oversized = [e for e in request.elite_pool if elite_is_oversize(e, request)]
    return sorted(
        oversized,
        key=lambda e: (float("inf") if e.dock is None else float(e.dock), e.seed_id),
    )


def lean_grow_elites(request: PlannerRequest) -> list[EliteMolecule]:
    """Best-first lean elites preferred as grow parents."""
    lean = [e for e in request.elite_pool if elite_is_lean_grow_parent(e, request)]
    return sorted(
        lean,
        key=lambda e: (float("inf") if e.dock is None else float(e.dock), e.seed_id),
    )


def is_beat_vina_objective(request: PlannerRequest) -> bool:
    """Phase-1 raise: greasy OK. Shrink/grow/lean/qed-pen curricula win if markers collide."""
    if (
        is_shrink_objective(request)
        or is_grow_objective(request)
        or is_lean_qed_objective(request)
        or is_qed_pen_objective(request)
    ):
        return False
    text = f"{request.objective or ''} {request.objective_prompt or ''}".lower()
    return any(marker in text for marker in _BEAT_VINA_OBJECTIVE_MARKERS)


def deepen_dock_target(request: PlannerRequest) -> float:
    """Dock score to deepen toward (soft_threshold if set, else −13.5)."""
    threshold = request.human_objective.soft_threshold
    if type(threshold) in (int, float):
        return float(threshold)
    return -13.5


def explore_instruction_for(request: PlannerRequest, *, plateau: bool = True) -> str:
    """Explore designer contract; QED-pen / beat-Vina / shrink/grow/lean vs default."""
    if is_qed_pen_objective(request):
        if plateau:
            return QED_PEN_ESCAPE_EXPLORE_INSTRUCTION
        return (
            "Broader F2 chemotypes that improve f = F2 + 10*(1-QED); deepen docking and "
            "keep/raise QED; reject greasy F2-only wins that raise f; no verbatim drug copies."
        )
    if is_lean_qed_objective(request):
        if plateau:
            return LEAN_QED_ESCAPE_EXPLORE_INSTRUCTION
        return (
            "Broader F2 chemotypes within MW≤400 / HA≤30 / rot≤6; prefer high QED; "
            "push docking toward soft_threshold; do not copy known drugs verbatim."
        )
    if is_grow_objective(request):
        if plateau:
            return (
                "Escape explore: invent a NEW F2 chemotype under MW≤500 / HA≤36; "
                "grow from lean druglike cores; still value QED; push docking toward "
                "soft_threshold; no verbatim drug copies."
            )
        return (
            "Broader F2 chemotypes within MW≤500 / HA≤36; prefer growing lean parents "
            "over greasy leaps; hold QED when possible; do not copy known drugs verbatim."
        )
    if is_shrink_objective(request):
        if plateau:
            return SHRINK_ESCAPE_EXPLORE_INSTRUCTION
        return (
            "Broader F2 chemotypes within MW≤500 / HA≤36; prefer leaner than oversize "
            "parents; hold or improve docking toward soft_threshold; do not copy known "
            "drugs verbatim."
        )
    if is_beat_vina_objective(request):
        if plateau:
            return BEAT_VINA_ESCAPE_EXPLORE_INSTRUCTION
        return (
            "Broader F2 chemotypes; new scaffolds OK at larger MW/HA within limits; "
            "potency over druglikeness; do not copy known drugs verbatim."
        )
    if plateau:
        return ESCAPE_EXPLORE_INSTRUCTION
    return (
        "Broader F2 chemotypes; prefer new scaffolds and leaner MW/HA "
        "than the run-best; druglike; do not copy known drugs verbatim."
    )


def explore_instruction_matches(instruction: str | None, request: PlannerRequest) -> bool:
    text = (instruction or "").lower()
    if is_qed_pen_objective(request):
        return "f = f2 + 10*(1-qed)" in text or "1-qed" in text or "qed-pen" in text
    if is_lean_qed_objective(request):
        return "mw≤400" in text or "mw<=400" in text or "qed" in text
    if is_grow_objective(request):
        return "mw≤500" in text or "mw<=500" in text or "grow" in text
    if is_shrink_objective(request):
        return "mw≤500" in text or "mw<=500" in text or "leaner than oversize" in text
    if is_beat_vina_objective(request):
        return "potency over druglikeness" in text
    return "escape explore" in text


def is_plateau(request: PlannerRequest) -> bool:
    return request.digest.rounds_since_improvement >= PLATEAU_ROUNDS


def is_deep_plateau(request: PlannerRequest) -> bool:
    return request.digest.rounds_since_improvement >= DEEP_PLATEAU_ROUNDS


def _soft_relative_kwargs(request: PlannerRequest) -> dict:
    from strategy_planner.escape_budget import DEFAULT_FRONTIER_HORIZON

    relative = bool(getattr(request, "escape_soft_relative_to_frontier", False))
    try:
        horizon = float(
            getattr(request, "escape_frontier_horizon", None) or DEFAULT_FRONTIER_HORIZON
        )
    except (TypeError, ValueError):
        horizon = DEFAULT_FRONTIER_HORIZON
    return {
        "relative_to_frontier": relative,
        "frontier_horizon": horizon,
    }


def _qed_pen_phase_a(request: PlannerRequest) -> bool:
    """Few strong lineages or best still far above soft_threshold (+ margin)."""
    from strategy_planner.escape_budget import is_phase_a, soft_gate_active

    if getattr(request, "force_escape_budget", False):
        return True
    soft = request.human_objective.soft_threshold
    best = request.digest.best_dock_so_far
    rel = _soft_relative_kwargs(request)
    if type(soft) in (int, float) and type(best) in (int, float):
        if not soft_gate_active(
            best_score=float(best),
            soft_threshold=float(soft),
            **rel,
        ):
            return False
    summary = request.lineage_summary or {}
    n_le = summary.get("n_lineages_le_12_5")
    try:
        margin = float(getattr(request, "escape_phase_a_margin", 0.8) or 0.8)
    except (TypeError, ValueError):
        margin = 0.8
    return is_phase_a(
        best_score=float(best) if type(best) in (int, float) else None,
        soft_threshold=float(soft) if type(soft) in (int, float) else None,
        n_lineages_le_soft=n_le if isinstance(n_le, int) else None,
        phase_a_margin=margin,
        min_lineages=3,
        **rel,
    )


def _far_from_soft_for_mix(request: PlannerRequest) -> bool:
    """Best still above soft_threshold + margin → prefer escape seats."""
    from strategy_planner.escape_budget import soft_gate_active

    soft = request.human_objective.soft_threshold
    best = request.digest.best_dock_so_far
    if type(soft) not in (int, float) or type(best) not in (int, float):
        return False
    rel = _soft_relative_kwargs(request)
    if not soft_gate_active(
        best_score=float(best),
        soft_threshold=float(soft),
        **rel,
    ):
        return False
    try:
        margin = float(getattr(request, "escape_phase_a_margin", 0.8) or 0.8)
    except (TypeError, ValueError):
        margin = 0.8
    return float(best) > float(soft) + margin


def plateau_mix_for(request: PlannerRequest) -> ModeCounts:
    """Suggested plateau mix: escape-heavy early, exploit-heavy when stuck deep.

    QED-pen Phase A (or meta-forced escape) inverts deep plateau to explore-heavy
    so we hop chemotypes instead of grinding a dead island. Raw docking with best
    still far from soft_threshold does the same — deep local grind is wrong there.
    """
    if is_deep_plateau(request):
        if is_qed_pen_objective(request) and _qed_pen_phase_a(request):
            base = QED_PEN_ESCAPE_DEEP_MIX
        elif (not is_qed_pen_objective(request)) and _far_from_soft_for_mix(request):
            base = QED_PEN_ESCAPE_DEEP_MIX
        else:
            base = DEEP_PLATEAU_MIX
    else:
        base = PLATEAU_MIX
    return scale_mode_counts(base.local, base.explore, request.n_workers)


def explore_floor_for(request: PlannerRequest) -> int:
    """Minimum explore workers on plateau; scales with topology / grow widen."""
    floor = PLATEAU_EXPLORE_FLOOR
    if request.n_workers != N_WORKERS:
        floor = max(
            PLATEAU_EXPLORE_FLOOR,
            int(round(PLATEAU_EXPLORE_FLOOR * request.n_workers / N_WORKERS)),
        )
    if is_grow_objective(request):
        # Widen recipe: keep ~1/3 of designer slots on new chemotypes.
        floor = max(floor, request.n_workers // 3)
    if is_qed_pen_objective(request) and (
        getattr(request, "force_escape_budget", False) or _qed_pen_phase_a(request)
    ):
        floor = max(floor, request.n_workers // 2)
    return min(floor, request.n_workers)


def niche_local_count_for(request: PlannerRequest) -> int:
    """Sticky niche-local slots embedded in mix.local (former diverse counts)."""
    if is_deep_plateau(request):
        if is_qed_pen_objective(request) and _qed_pen_phase_a(request):
            n = QED_PEN_ESCAPE_DEEP_NICHE_LOCAL
        else:
            n = DEEP_PLATEAU_NICHE_LOCAL
    elif is_plateau(request):
        n = PLATEAU_NICHE_LOCAL
    else:
        n = schedule_niche_local_count(request.round_index)
    if request.n_workers != N_WORKERS:
        n = max(1, int(round(n * request.n_workers / N_WORKERS)))
    # Objective stub: when chasing diverse lineages and the leader eats dock budget,
    # prefer more niche/backtrack parents even before the full strategist path.
    from strategy_planner.strategist import is_diverse_lineages_objective

    if is_diverse_lineages_objective(request):
        summary = request.lineage_summary or {}
        leader_frac = float(summary.get("leader_dock_fraction") or 0.0)
        n_le = int(summary.get("n_lineages_le_12_5") or 0)
        cap = max(4, request.n_workers // 3)
        if leader_frac >= 0.55 or n_le < 3:
            n = max(n, min(cap, n + 1))
    return min(n, request.n_workers)


def near_best_elites(
    elite_pool: list[EliteMolecule],
    *,
    delta: float = NEAR_BEST_DOCK_DELTA,
) -> list[EliteMolecule]:
    """Elites within ``delta`` of the best dock score (minimize); else full pool."""
    scored = [e for e in elite_pool if e.dock is not None]
    if not scored:
        return list(elite_pool)
    best = min(e.dock for e in scored)  # type: ignore[type-var]
    near = [e for e in scored if float(e.dock) <= float(best) + delta]
    return near if near else list(elite_pool)


def apply_scorecard_overrides(
    base: ModeCounts,
    request: PlannerRequest,
) -> ModeCounts:
    """Adjust the explore-first schedule using compact scorecard signals.

    Shallow plateau (≥2 flat rounds): balanced escape mix with several locals.
    Deep plateau (≥5 flat rounds): local-heavy grind on top/near-best elites.
    ``diverse`` stays 0; novelty collapse raises explore (and keeps niche locals
    inside the local budget).
    """
    scorecard = request.last_scorecard

    n_workers = request.n_workers
    if is_plateau(request):
        mix = plateau_mix_for(request)
        if not request.elite_pool:
            return _clamp_counts(0, 0, mix.local + mix.explore, n_workers)
        return ModeCounts(local=mix.local, diverse=0, explore=mix.explore)

    local, diverse, explore = base.local, 0, base.explore

    if scorecard is not None:
        novelty = scorecard.novelty_rate
        if novelty is not None and novelty < 0.2:
            explore += 1
            local = max(1 if request.elite_pool else 0, local - 1)

        improvement = scorecard.mean_parent_relative_improvement
        if improvement is not None and improvement > 0.0 and (scorecard.success_rate or 0) > 0.3:
            local += 2
            explore = max(0, explore - 2)

        if request.last_critique and request.last_critique.mix_hint:
            hint = request.last_critique.mix_hint.lower()
            if "explore" in hint:
                explore += 1
                local = max(1 if request.elite_pool else 0, local - 1)
            elif "local" in hint or "exploit" in hint:
                local += 1
                explore = max(0, explore - 1)

    # Grow / widen: nudge one slot toward explore for chemotype width.
    if is_grow_objective(request) and local > 1 and explore < n_workers // 2:
        local -= 1
        explore += 1

    if request.elite_pool and local < 1:
        local = 1
        if explore > 0:
            explore -= 1

    if not request.elite_pool:
        # Cannot schedule local without parents.
        explore += local
        local = 0

    return _clamp_counts(local, diverse, explore, n_workers)


def rules_planner(request: PlannerRequest) -> PlannerResponse:
    """Build a valid plan without an LLM call."""
    n_workers = request.n_workers
    n_per = request.n_per_worker
    need = request.propose_total
    if (
        request.budgets.max_propose < need
        or request.budgets.rounds_remaining <= 0
    ):
        reason = (
            f"proposal budget below fixed {n_workers}x{n_per} topology"
            if request.budgets.max_propose < need
            else "no rounds remaining"
        )
        return PlannerResponse(
            round_id=request.round_id,
            stop=True,
            stop_reason=reason,
            round_spec=None,
            workers=[],
            rationale_short=f"Stop: {reason}.",
            meta={"source": "rules"},
        )

    mix = apply_scorecard_overrides(
        schedule_mode_counts(request.round_index, n_workers), request
    )
    dock_k = min(request.budgets.max_dock_k, max(1, request.budgets.max_dock_k))
    sim = (0.4, 0.7)
    avoid = list(request.digest.avoid_smarts)
    plateau = is_plateau(request)
    deep = is_deep_plateau(request)

    n_niche = min(niche_local_count_for(request), mix.local) if request.elite_pool else 0
    n_exploit = max(0, mix.local - n_niche)

    patience = int(getattr(request, "niche_local_patience", None) or DEFAULT_NICHE_PATIENCE)
    max_sim = float(
        getattr(request, "niche_max_similarity_to_leader", None)
        or DEFAULT_NICHE_MAX_SIM_TO_LEADER
    )
    from strategy_planner.chemotype import chemotype_preferred_elites
    from strategy_planner.strategist import is_diverse_lineages_objective

    # Sticky niches: Cl-pyridazine / oF / open-ring reps first, then backtrack / picks.
    preferred: list[EliteMolecule] = list(chemotype_preferred_elites(request.elite_pool))
    backtrack = list(request.backtrack_pool or [])
    if is_diverse_lineages_objective(request):
        summary = request.lineage_summary or {}
        if float(summary.get("leader_dock_fraction") or 0.0) >= 0.55:
            # Prefer backtrack parents ahead of remaining fill sources.
            preferred = preferred + backtrack
            backtrack = []
    preferred.extend(backtrack)
    if request.dockstring_seed_picks is not None:
        for pick in request.dockstring_seed_picks.all_picks():
            preferred.append(
                EliteMolecule(
                    seed_id=pick.seed_id,
                    smiles=pick.smiles,
                    dock=pick.dock,
                )
            )
    n_qed_slots = 0
    qed_floor = float(getattr(request, "qed_niche_floor", None) or 0.55)
    diversity_qed_floor = getattr(request, "diversity_niche_qed_floor", None)
    if is_qed_pen_objective(request):
        n_qed_slots = max(0, int(getattr(request, "qed_niche_slots", 0) or 0))
        n_qed_slots = min(n_qed_slots, n_niche)
        if diversity_qed_floor is None:
            # Default anti-grease for diversity seats on QED-pen campaigns.
            diversity_qed_floor = 0.55
        # Prefer high-QED backtrack/seed parents first so QED seats refill
        # before diversity consumes the pool.
        from strategy_planner.niche_slots import qed_of as _qed_of

        preferred = sorted(
            preferred,
            key=lambda e: (
                0 if (_qed_of(e.smiles) or 0.0) >= qed_floor else 1,
                float(e.dock) if e.dock is not None else 0.0,
            ),
        )
    niche_state = update_niche_slots(
        request.niche_slots,
        request.elite_pool,
        n_slots=n_niche,
        patience=patience,
        max_similarity_to_leader=max_sim,
        round_index=request.round_index,
        preferred_parents=preferred or None,
        n_qed_slots=n_qed_slots,
        qed_floor=qed_floor,
        diversity_qed_floor=(
            float(diversity_qed_floor) if diversity_qed_floor is not None else None
        ),
    )
    # If fewer niches than planned, convert unused niche slots to exploit locals.
    n_niche_filled = len(niche_state.slots)
    n_exploit += n_niche - n_niche_filled
    n_niche = n_niche_filled

    workers: list[WorkerPacket] = []
    shrink = is_shrink_objective(request)
    grow = is_grow_objective(request)
    shrink_parents = oversize_elites(request) if shrink else []
    grow_parents = lean_grow_elites(request) if grow else []
    if deep and request.elite_pool:
        elite_cycle = near_best_elites(request.elite_pool)
    else:
        elite_cycle = list(request.elite_pool) or []
    # During shrink, put oversize (−14-class) parents first so exploit locals hit them.
    if shrink and shrink_parents:
        seen = {e.seed_id for e in shrink_parents}
        elite_cycle = list(shrink_parents) + [e for e in elite_cycle if e.seed_id not in seen]
    # During grow, put lean parents first so exploit locals decorate them.
    if grow and grow_parents:
        seen = {e.seed_id for e in grow_parents}
        elite_cycle = list(grow_parents) + [e for e in elite_cycle if e.seed_id not in seen]
    elite_idx = 0
    worker_num = 1
    niche_seed_ids = {s.seed_id for s in niche_state.slots}
    n_shrink_slots = min(SHRINK_LOCAL_SLOTS, n_exploit, len(shrink_parents)) if shrink else 0
    n_grow_slots = min(GROW_LOCAL_SLOTS, n_exploit, len(grow_parents)) if grow else 0

    def next_worker_id() -> str:
        nonlocal worker_num
        wid = f"W{worker_num:02d}"
        worker_num += 1
        return wid

    def next_exploit_elite() -> EliteMolecule:
        nonlocal elite_idx
        # Prefer elites not already used as niche parents.
        for _ in range(max(1, len(elite_cycle))):
            elite = elite_cycle[elite_idx % len(elite_cycle)]
            elite_idx += 1
            if elite.seed_id not in niche_seed_ids or len(elite_cycle) <= len(niche_seed_ids):
                return elite
        return elite_cycle[0]

    qed_lift_parents: list[EliteMolecule] = []
    f2_deepen_parents: list[EliteMolecule] = []
    n_qed_lift_slots = 0
    n_f2_deepen_slots = 0
    if is_qed_pen_objective(request) and elite_cycle:
        from strategy_planner.niche_slots import qed_of as _qed_of

        ranked_by_f = sorted(
            elite_cycle,
            key=lambda e: float(e.dock) if e.dock is not None else 0.0,
        )
        for e in ranked_by_f:
            q = _qed_of(e.smiles)
            if q is None or e.dock is None:
                continue
            qf = float(q)
            # f = F2 + 10*(1-QED) ⇒ F2 = f - 10*(1-QED)
            implied_f2 = float(e.dock) - 10.0 * (1.0 - qf)
            if qf < float(QED_LIFT_QED_CEILING) and implied_f2 <= float(
                QED_LIFT_MAX_IMPLIED_F2
            ):
                qed_lift_parents.append(e)
            if qf >= float(F2_DEEPEN_QED_FLOOR):
                f2_deepen_parents.append(e)
        # Prefer F2-deepen on high-QED bridge parents (QED≥0.78). When those exist,
        # disable QED-lift on greasier Me-cyclohexyl champs — that caste burns local
        # seats without closing the f gap.
        if f2_deepen_parents:
            qed_lift_parents = []
            n_qed_lift_slots = 0
            n_f2_deepen_slots = min(
                max(F2_DEEPEN_LOCAL_SLOTS, QED_LIFT_LOCAL_SLOTS),
                n_exploit,
                len(f2_deepen_parents),
            )
        elif qed_lift_parents:
            qed_lift_parents = [qed_lift_parents[0]]
            n_qed_lift_slots = min(QED_LIFT_LOCAL_SLOTS, n_exploit)
            n_f2_deepen_slots = 0
        else:
            n_f2_deepen_slots = 0

    for local_slot in range(n_exploit):
        if not elite_cycle:
            break
        if shrink and local_slot < n_shrink_slots:
            elite = shrink_parents[local_slot % len(shrink_parents)]
            local_instruction = SHRINK_LOCAL_INSTRUCTION
        elif grow and local_slot < n_grow_slots:
            elite = grow_parents[local_slot % len(grow_parents)]
            local_instruction = GROW_LOCAL_INSTRUCTION
        elif (
            is_qed_pen_objective(request)
            and n_qed_lift_slots > 0
            and local_slot < n_qed_lift_slots
        ):
            elite = qed_lift_parents[0]
            local_instruction = QED_LIFT_LOCAL_INSTRUCTION
        elif (
            is_qed_pen_objective(request)
            and n_f2_deepen_slots > 0
            and local_slot < n_qed_lift_slots + n_f2_deepen_slots
        ):
            deepen_i = local_slot - n_qed_lift_slots
            elite = f2_deepen_parents[deepen_i % len(f2_deepen_parents)]
            local_instruction = F2_DEEPEN_LOCAL_INSTRUCTION
        elif deep and elite_cycle and local_slot < n_qed_lift_slots + n_f2_deepen_slots + 2:
            elite = elite_cycle[0]
            local_instruction = (
                QED_PEN_LOCAL_INSTRUCTION
                if is_qed_pen_objective(request)
                else (
                    "Deep plateau: grind this top/near-best elite with local SAR "
                    "(linker/substituent/ring tweaks); preserve the productive core."
                )
            )
        else:
            elite = next_exploit_elite()
            if is_qed_pen_objective(request):
                local_instruction = QED_PEN_LOCAL_INSTRUCTION
            elif deep:
                local_instruction = (
                    "Deep plateau: grind this top/near-best elite with local SAR "
                    "(linker/substituent/ring tweaks); preserve the productive core."
                )
            elif plateau:
                local_instruction = (
                    "Plateau: grind this top-series elite with local edits "
                    "(linker/substituent/ring tweaks); preserve the productive core."
                    if local_slot == 0
                    else (
                        "Plateau: local edits of this elite; prefer near-best parents; "
                        "vary linker/warhead attachment modestly."
                    )
                )
            else:
                local_instruction = (
                    "Small local edits of this elite; preserve the core; "
                    "vary linker/substituents modestly."
                )
            if shrink and elite_is_oversize(elite, request):
                local_instruction = SHRINK_LOCAL_INSTRUCTION
            elif grow and elite_is_lean_grow_parent(elite, request):
                local_instruction = GROW_LOCAL_INSTRUCTION
        workers.append(
            WorkerPacket(
                worker_id=next_worker_id(),
                seed_id=elite.seed_id,
                smiles=elite.smiles,
                mode="local",
                dock=elite.dock,
                chemprop=elite.chemprop,
                instruction=local_instruction,
                keep_smarts=[],
                avoid_smarts=list(avoid),
                n_propose=n_per,
                sim_to_parent=sim,
            )
        )

    for slot in niche_state.slots:
        elite = elite_for_slot(slot, request.elite_pool)
        if getattr(slot, "kind", "diversity") == "qed":
            niche_instruction = QED_NICHE_LOCAL_INSTRUCTION
        elif is_qed_pen_objective(request):
            niche_instruction = QED_PEN_LOCAL_INSTRUCTION
        else:
            niche_instruction = NICHE_LOCAL_INSTRUCTION
        workers.append(
            WorkerPacket(
                worker_id=next_worker_id(),
                seed_id=elite.seed_id,
                smiles=elite.smiles,
                mode="local",
                dock=elite.dock,
                chemprop=elite.chemprop,
                instruction=niche_instruction,
                keep_smarts=[],
                avoid_smarts=list(avoid),
                n_propose=n_per,
                sim_to_parent=sim,
            )
        )

    # If mix.local expected more workers than we could fill (no elites), spill to explore.
    while len(workers) < mix.local:
        # Should not happen when elite_pool is non-empty; safety for empty niches+elites.
        break

    actual_local = len(workers)
    explore_count = mix.explore + (mix.local - actual_local)
    # Rebuild mix to match emitted workers (diverse always 0).
    mix = ModeCounts(local=actual_local, diverse=0, explore=explore_count)

    for _ in range(mix.explore):
        workers.append(
            WorkerPacket(
                worker_id=next_worker_id(),
                seed_id=None,
                smiles=None,
                mode="explore",
                instruction=explore_instruction_for(request, plateau=plateau),
                keep_smarts=[],
                avoid_smarts=list(avoid),
                n_propose=n_per,
            )
        )

    # Pad/truncate to exactly n_workers (should already match).
    while len(workers) > n_workers:
        workers.pop()
    while len(workers) < n_workers:
        workers.append(
            WorkerPacket(
                worker_id=next_worker_id(),
                seed_id=None,
                smiles=None,
                mode="explore",
                instruction=explore_instruction_for(request, plateau=True),
                keep_smarts=[],
                avoid_smarts=list(avoid),
                n_propose=n_per,
            )
        )
        mix = ModeCounts(
            local=sum(1 for w in workers if w.mode == "local"),
            diverse=0,
            explore=sum(1 for w in workers if w.mode == "explore"),
        )

    response = PlannerResponse(
        round_id=request.round_id,
        stop=False,
        stop_reason=None,
        round_spec=RoundSpec(
            n_propose=need,
            mix=mix,
            dock_k=dock_k,
            novelty=NoveltyPolicy(),
            local_sim_to_parent=sim,
            global_avoid_smarts=list(avoid),
        ),
        workers=workers,
        rationale_short=(
            f"Rules plan for round_index={request.round_index}: "
            f"local={mix.local} (niche={n_niche}), diverse=0, explore={mix.explore}"
            + (" (deep plateau exploit)." if deep else ".")
        ),
        meta={
            "source": "rules",
            "niche_slots": niche_state.model_dump(mode="json"),
            "n_niche_local": n_niche,
            "n_qed_niche_local": sum(
                1 for s in niche_state.slots if getattr(s, "kind", "diversity") == "qed"
            ),
            "n_exploit_local": n_exploit,
        },
    )
    if request.dockstring_seed_picks is not None:
        response = assign_reseed_parents(response, request.dockstring_seed_picks)
        if plateau:
            n_shortlist = len(request.dockstring_seed_picks.all_picks())
            response = response.model_copy(
                update={
                    "rationale_short": (
                        response.rationale_short
                        + f" Filled null explore parents from "
                        f"pick_dockstring_seeds shortlist ({n_shortlist})."
                    )
                }
            )
    return response
