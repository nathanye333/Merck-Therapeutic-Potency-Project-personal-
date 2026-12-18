"""Objective-conditioned strategist living inside the Strategy Planner loop."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from strategy_planner.rules import (
    PLATEAU_ROUNDS,
    deepen_dock_target,
    explore_instruction_for,
    explore_instruction_matches,
    is_plateau,
    is_qed_pen_objective,
)
from strategy_planner.schemas import EliteMolecule, PlannerRequest, PlannerResponse, WorkerPacket
from strategy_planner.tool_plan import ToolBudget, ToolCaps, default_tool_budgets, merge_tool_budget_overlay

Stance = Literal["diversify", "exploit_lineage", "balanced"]

# Clamped adaptive knobs (runtime only; excluded from locked signature).
KNOB_BOUNDS: dict[str, tuple[float, float]] = {
    "niche_max_similarity_to_leader": (0.35, 0.75),
    "backtrack_max_fraction": (0.25, 0.85),
    "max_locals_on_leader_scaffold": (0, 4),
}

ADAPTIVE_SIGNATURE_KEYS = frozenset(KNOB_BOUNDS) | {"objective_prompt", "policy_epoch"}

DEFAULT_MIN_LINEAGES_LE_12_5 = 3
DEFAULT_LEADER_FRAC_DIVERSIFY = 0.70
DEFAULT_PATIENCE = 3
# Once we have enough strong lineages, long run-best plateaus deepen (not diversify).
DEFAULT_DEEP_EXPLOIT_RSI = 10
STRONG_LINEAGE_DOCK = -12.5
# Near soft_threshold campaign: best in (thr, thr+offset] on plateau → grind ≤ focus dock.
DEFAULT_CAMPAIGN_BEST_OFFSET = 0.5  # −14 → band (−14, −13.5]
DEFAULT_CAMPAIGN_FOCUS_DOCK = -13.7
DEFAULT_CAMPAIGN_ENUM_GROW_ME_SLOTS = 24


class KnobDeltas(BaseModel):
    model_config = ConfigDict(extra="forbid")

    niche_max_similarity_to_leader: float | None = None
    backtrack_max_fraction: float | None = None
    max_locals_on_leader_scaffold: int | None = None


class InstructionClauses(BaseModel):
    """Optional soft-LLM per-mode Designer instruction text (local/explore/diverse)."""

    model_config = ConfigDict(extra="forbid")

    local: str | None = None
    explore: str | None = None
    diverse: str | None = None


class StrategyDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stance: Stance = "balanced"
    focus_lineage_ids: list[str] = Field(default_factory=list)
    avoid_lineage_ids: list[str] = Field(default_factory=list)
    # Plateau parent-board picks (SMILES must be on the board when validated).
    focus_parents: list[str] = Field(default_factory=list)
    niche_keep: list[str] = Field(default_factory=list)
    explore_parents: list[str] = Field(default_factory=list)
    tool_prefer_parents: dict[str, list[str]] = Field(default_factory=dict)
    potency_focus_parent_ids: list[str] = Field(default_factory=list)
    potency_action: dict | None = None
    knob_deltas: KnobDeltas | None = None
    # Planner-allocatable molecular tool budgets (clamped; executed by controller).
    tool_budgets: list[ToolBudget] = Field(default_factory=list)
    # Full per-worker instructions keyed by worker_id (preferred).
    worker_instructions: dict[str, str] | None = None
    # Full per-mode instructions: fallback when a worker_id entry is missing/invalid.
    designer_instructions: InstructionClauses | None = None
    # Legacy short clauses: append onto templates when full instructions absent.
    instruction_clauses: InstructionClauses | None = None
    rationale: str = ""
    source: str = "rules"


def is_diverse_lineages_objective(request: PlannerRequest) -> bool:
    obj = (request.objective or "").strip().lower()
    prompt = (request.objective_prompt or "").strip().lower()
    token = f"{obj} {prompt}"
    return "diverse" in token or "multi" in token or "lineage" in token


def _lineages(request: PlannerRequest) -> list[dict[str, Any]]:
    summary = request.lineage_summary or {}
    rows = summary.get("lineages") or []
    return [r for r in rows if isinstance(r, dict)]


def _slice_stats(trends: dict[str, Any] | None, key: str) -> dict[str, Any]:
    slices = (trends or {}).get("slices") or {}
    row = slices.get(key) or {}
    return row if isinstance(row, dict) else {}


def _win_rate(stats: dict[str, Any]) -> float | None:
    wr = stats.get("win_rate")
    return float(wr) if type(wr) in (int, float) else None


def _trend_focus_murckos(trends: dict[str, Any] | None, *, limit: int = 2) -> list[str]:
    rows = (trends or {}).get("by_murcko") or []
    out: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        n = int(row.get("n") or 0)
        wr = _win_rate(row)
        murcko = row.get("murcko")
        if isinstance(murcko, str) and n >= 4 and wr is not None and wr >= 0.25:
            out.append(murcko)
        if len(out) >= limit:
            break
    return out


def _rsi(request: PlannerRequest) -> int:
    try:
        return int(request.digest.rounds_since_improvement or 0)
    except (TypeError, ValueError):
        return 0


def _best_dock(request: PlannerRequest) -> float | None:
    best = request.digest.best_dock_so_far
    if type(best) in (int, float):
        return float(best)
    docks = [
        float(e.dock)
        for e in (request.elite_pool or [])
        if e.dock is not None
    ]
    return min(docks) if docks else None


def is_near_threshold_campaign(
    *,
    best_dock: float | None,
    soft_threshold: float | None,
    rounds_since_improvement: int,
    min_rsi: int = PLATEAU_ROUNDS,
    best_offset: float = DEFAULT_CAMPAIGN_BEST_OFFSET,
) -> bool:
    """True when plateaued with best in (soft_threshold, soft_threshold+offset].

    Example: soft_threshold=-14, offset=0.5 → active for −13.9…−13.5 (not yet ≤−14).
    """
    if best_dock is None or soft_threshold is None:
        return False
    if int(rounds_since_improvement) < int(min_rsi):
        return False
    lo = float(soft_threshold)
    hi = float(soft_threshold) + float(best_offset)
    return lo < float(best_dock) <= hi


def near_threshold_campaign_from_request(
    request: PlannerRequest,
    *,
    min_rsi: int = PLATEAU_ROUNDS,
    best_offset: float = DEFAULT_CAMPAIGN_BEST_OFFSET,
) -> bool:
    human = request.human_objective
    thr = getattr(human, "soft_threshold", None) if human is not None else None
    return is_near_threshold_campaign(
        best_dock=_best_dock(request),
        soft_threshold=thr if type(thr) in (int, float) else None,
        rounds_since_improvement=_rsi(request),
        min_rsi=min_rsi,
        best_offset=best_offset,
    )


def _campaign_focus_murckos(
    request: PlannerRequest,
    *,
    focus_dock: float = DEFAULT_CAMPAIGN_FOCUS_DOCK,
    limit: int = 2,
) -> list[str]:
    """Murckos of lineages at/under focus_dock (minimize), strongest first."""
    strong = [
        row
        for row in _lineages(request)
        if _lineage_best(row) is not None
        and float(_lineage_best(row)) <= float(focus_dock)
        and row.get("murcko")
    ]
    strong.sort(
        key=lambda r: (float(_lineage_best(r) or 0), str(r.get("murcko") or ""))
    )
    out: list[str] = []
    for row in strong:
        m = str(row["murcko"])
        if m not in out:
            out.append(m)
        if len(out) >= limit:
            break
    if out:
        return out
    # Fallback: elite scaffold ids for near-miss docks.
    elites = [
        e
        for e in (request.elite_pool or [])
        if e.dock is not None and float(e.dock) <= float(focus_dock) and e.scaffold_id
    ]
    elites.sort(key=lambda e: (float(e.dock), e.scaffold_id or ""))
    for e in elites:
        sid = str(e.scaffold_id)
        if sid not in out:
            out.append(sid)
        if len(out) >= limit:
            break
    return out


def _strong_lineage_threshold(request: PlannerRequest) -> float:
    """≤ threshold defines a 'strong' lineage on the campaign objective.

    Docking campaigns keep the classic −12.5 bar. f2_qed_pen uses soft_threshold
    (f-units) so Phase B does not fire on raw-dock ghosts.
    """
    if is_qed_pen_objective(request):
        thr = getattr(request.human_objective, "soft_threshold", None)
        if type(thr) in (int, float):
            return float(thr)
    return float(STRONG_LINEAGE_DOCK)


def _qed_polish_rounds(request: PlannerRequest) -> int:
    try:
        return max(0, int(getattr(request, "qed_polish_rounds", 6) or 6))
    except (TypeError, ValueError):
        return 6


def _best_f_pin_rsi(request: PlannerRequest) -> int:
    try:
        return max(0, int(getattr(request, "best_f_pin_rsi", 12) or 12))
    except (TypeError, ValueError):
        return 12


def _best_f_murcko(request: PlannerRequest) -> str | None:
    from strategy_planner.qed_pen_escape import _murcko, best_f_elite

    elite = best_f_elite(request.elite_pool)
    if elite is None or not elite.smiles:
        return None
    try:
        from docking_selection.fingerprints import Fingerprinter

        scaf = Fingerprinter().scaffold(elite.smiles, generic=True)
        if scaf:
            return str(scaf)
    except Exception:
        pass
    mk = _murcko(elite.smiles)
    if mk:
        return mk
    summary = request.lineage_summary or {}
    leader = summary.get("leader_murcko")
    return str(leader) if isinstance(leader, str) and leader else None


def _escape_far_margin(request: PlannerRequest) -> float:
    """How far above soft_threshold counts as 'still need new scaffolds'.

    Floor at 1.0 so near-soft Phase B deepen (e.g. best −13.0 vs soft −14)
    is not accidentally treated as far-from-soft.
    """
    try:
        raw = float(
            getattr(request, "escape_phase_a_margin", None)
            or getattr(request, "plateau_escape_far_margin", 1.0)
            or 1.0
        )
    except (TypeError, ValueError):
        raw = 1.0
    return max(1.0, raw)


def far_from_soft_threshold(request: PlannerRequest) -> bool:
    """True when best is still meaningfully worse than soft_threshold.

    When ``escape_soft_relative_to_frontier`` is set, absolute soft only gates
    once the frontier is within ``escape_frontier_horizon`` of soft — early
    climbs are not treated as permanently "far".
    """
    from strategy_planner.escape_budget import (
        DEFAULT_FRONTIER_HORIZON,
        soft_gate_active,
    )

    thr = getattr(request.human_objective, "soft_threshold", None)
    best = _best_dock(request)
    if type(thr) not in (int, float) or best is None:
        return False
    relative = bool(getattr(request, "escape_soft_relative_to_frontier", False))
    try:
        horizon = float(
            getattr(request, "escape_frontier_horizon", None)
            or DEFAULT_FRONTIER_HORIZON
        )
    except (TypeError, ValueError):
        horizon = DEFAULT_FRONTIER_HORIZON
    if not soft_gate_active(
        best_score=float(best),
        soft_threshold=float(thr),
        relative_to_frontier=relative,
        frontier_horizon=horizon,
    ):
        return False
    return float(best) > float(thr) + _escape_far_margin(request)


def _plateau_deepen_max_rsi(request: PlannerRequest) -> int:
    try:
        deepen_max = int(
            getattr(request, "plateau_deepen_max_rsi", None)
            or getattr(request, "champion_stall_escape_rsi", 8)
            or 8
        )
    except (TypeError, ValueError):
        deepen_max = 8
    if is_qed_pen_objective(request):
        return max(_qed_polish_rounds(request) + 1, deepen_max)
    return max(2, deepen_max)


def should_deep_exploit(
    request: PlannerRequest,
    *,
    min_lineages_le_12_5: int = DEFAULT_MIN_LINEAGES_LE_12_5,
    leader_frac_diversify: float = DEFAULT_LEADER_FRAC_DIVERSIFY,
    deep_exploit_rsi: int = DEFAULT_DEEP_EXPLOIT_RSI,
) -> bool:
    """Phase B: enough ≤−12.5 lineages + long run-best plateau → deepen.

    Skipped when best is still far above soft_threshold — those plateaus need
    diversify/escape for new Murckos, not deeper grind on a −13 wall.
    """
    if not is_diverse_lineages_objective(request):
        return False
    if far_from_soft_threshold(request):
        return False
    summary = request.lineage_summary or {}
    n_le = int(summary.get("n_lineages_le_12_5") or 0)
    leader_frac = float(summary.get("leader_dock_fraction") or 0.0)
    return (
        n_le >= min_lineages_le_12_5
        and _rsi(request) >= deep_exploit_rsi
        and leader_frac <= leader_frac_diversify
    )


def _lineage_best(row: dict[str, Any]) -> float | None:
    """Campaign objective for a lineage row (best_score/f when present)."""
    for key in ("best_score", "best_f", "best_dock"):
        val = row.get(key)
        if type(val) in (int, float):
            return float(val)
    return None


def _strong_lineages(
    lineages: list[dict[str, Any]],
    *,
    threshold: float = STRONG_LINEAGE_DOCK,
) -> list[dict[str, Any]]:
    strong = [
        row
        for row in lineages
        if _lineage_best(row) is not None
        and float(_lineage_best(row)) <= float(threshold)
        and row.get("murcko")
    ]
    # Prefer still-improving champs, then best objective (minimize).
    strong.sort(
        key=lambda r: (
            0 if r.get("trend") == "improving" else 1,
            float(_lineage_best(r) or 0),
            str(r.get("murcko") or ""),
        )
    )
    return strong


def _exploit_decision(
    *,
    focus: list[str],
    avoid: list[str],
    rationale: str,
    source: str = "rules",
) -> StrategyDecision:
    deltas = KnobDeltas(
        max_locals_on_leader_scaffold=3,
        backtrack_max_fraction=0.45,
    )
    return StrategyDecision(
        stance="exploit_lineage",
        focus_lineage_ids=focus[:2],
        avoid_lineage_ids=avoid[:3],
        knob_deltas=deltas,
        rationale=rationale,
        source=source,
    )


def _diversify_escape_decision(
    request: PlannerRequest,
    *,
    lineages: list[dict[str, Any]],
    rsi: int,
    patience: int,
    rationale: str,
) -> StrategyDecision:
    """Leave saturated near-miss Murckos; explore / backtrack elsewhere."""
    saturated = _campaign_focus_murckos(request, limit=4)
    avoid: list[str] = list(saturated)
    # Always ban the live best-f Murcko on diversify/escape (high-RSI pivot).
    champ_mk = _best_f_murcko(request)
    if champ_mk and champ_mk not in avoid:
        avoid.insert(0, champ_mk)
    # Also record Bemis–Murcko so focus sanitize does not rely on generic ids.
    try:
        from strategy_planner.parent_board import scaffold_ban_keys
        from strategy_planner.qed_pen_escape import best_f_elite

        elite = best_f_elite(request.elite_pool)
        if elite is not None and elite.smiles:
            for mk in scaffold_ban_keys(elite.smiles):
                if mk not in avoid:
                    avoid.insert(0, mk)
    except Exception:
        pass
    for row in lineages:
        murcko = row.get("murcko")
        if not murcko:
            continue
        frac = float(row.get("fraction_of_all_docks") or 0)
        stalled = int(row.get("rounds_since_lineage_improve") or 0) >= patience
        if frac > 0.25 or stalled:
            sid = str(murcko)
            if sid not in avoid:
                avoid.append(sid)
    focus: list[str] = []
    for row in lineages:
        murcko = row.get("murcko")
        if not murcko:
            continue
        sid = str(murcko)
        if sid in avoid:
            continue
        if row.get("trend") == "stalled":
            continue
        focus.append(sid)
        if len(focus) >= 3:
            break
    focus.extend(_trend_focus_murckos(getattr(request, "edit_trends", None) or {}))
    # Dedupe focus while dropping anything we are escaping.
    seen: set[str] = set()
    clean_focus: list[str] = []
    for sid in focus:
        if sid in avoid or sid in seen:
            continue
        seen.add(sid)
        clean_focus.append(sid)
        if len(clean_focus) >= 3:
            break
    best = _best_dock(request)
    thr = getattr(request.human_objective, "soft_threshold", None)
    return StrategyDecision(
        stance="diversify",
        focus_lineage_ids=clean_focus,
        avoid_lineage_ids=avoid[:6],
        knob_deltas=KnobDeltas(
            niche_max_similarity_to_leader=0.35,
            backtrack_max_fraction=0.80,
            max_locals_on_leader_scaffold=0,
        ),
        rationale=(
            f"{rationale} best_dock={best} soft_threshold={thr} RSI={rsi}; "
            f"avoid {len(avoid[:6])} saturated Murcko(s)."
        ),
        source="rules",
    )


def campaign_stance_enabled(request: PlannerRequest) -> bool:
    """Near-threshold grind only when the run opts in (default True)."""
    return bool(getattr(request, "campaign_mode_enabled", True))


def decide_strategy(
    request: PlannerRequest,
    *,
    min_lineages_le_12_5: int = DEFAULT_MIN_LINEAGES_LE_12_5,
    leader_frac_diversify: float = DEFAULT_LEADER_FRAC_DIVERSIFY,
    patience: int = DEFAULT_PATIENCE,
    deep_exploit_rsi: int = DEFAULT_DEEP_EXPLOIT_RSI,
) -> StrategyDecision:
    """Deterministic governor: stance from objective + lineage + edit trends.

    Phase A (few strong lineages): diversify.
    Phase B (n_le ≥ min and RSI ≥ deep_exploit_rsi): exploit best ≤−12.5
    Murckos even if stalled — long plateaus deepen, they do not wander.
    """
    if not is_diverse_lineages_objective(request):
        return StrategyDecision(
            stance="balanced",
            rationale="Objective is not multi-lineage; keep balanced plan.",
            source="rules",
        )

    summary = request.lineage_summary or {}
    n_le = int(summary.get("n_lineages_le_12_5") or 0)
    leader_frac = float(summary.get("leader_dock_fraction") or 0.0)
    lineages = _lineages(request)
    rsi = _rsi(request)
    strong_thr = _strong_lineage_threshold(request)
    phase_b = should_deep_exploit(
        request,
        min_lineages_le_12_5=min_lineages_le_12_5,
        leader_frac_diversify=leader_frac_diversify,
        deep_exploit_rsi=deep_exploit_rsi,
    )
    trends = getattr(request, "edit_trends", None) or {}
    high = _slice_stats(trends, "local_same_murcko_high_sim")
    mid = _slice_stats(trends, "local_same_murcko_mid_sim")
    high_wr = _win_rate(high)
    mid_wr = _win_rate(mid)
    high_n = int(high.get("n") or 0)
    mid_n = int(mid.get("n") or 0)

    focus: list[str] = []
    avoid: list[str] = []
    deltas = KnobDeltas()

    # f2_qed_pen: after a competitive new best-f, polish that Murcko before
    # Phase-A diversify. Skip early weak climbs (best still far above soft).
    if is_qed_pen_objective(request) and rsi < _qed_polish_rounds(request):
        thr = getattr(request.human_objective, "soft_threshold", None)
        best = _best_dock(request)
        try:
            start_margin = float(
                getattr(request, "qed_polish_start_margin", 2.5) or 2.5
            )
        except (TypeError, ValueError):
            start_margin = 2.5
        near_soft = (
            type(thr) in (int, float)
            and best is not None
            and float(best) <= float(thr) + float(start_margin)
        )
        champ = _best_f_murcko(request) if near_soft else None
        if champ:
            return _exploit_decision(
                focus=[champ],
                avoid=[],
                rationale=(
                    f"QED-pen polish window: RSI={rsi} < "
                    f"{_qed_polish_rounds(request)}, best_f={best} within "
                    f"{start_margin} of soft_threshold={thr}; grind best-f "
                    f"Murcko with enum/aza/halo (raise QED, hold dock)."
                ),
            )

    # High-RSI / far-from-soft plateau: leave the fortress for new scaffolds.
    # QED-pen always pivots past deepen_max; raw docking pivots when still far
    # from soft_threshold (near-soft Phase B deepen remains available).
    deepen_max = _plateau_deepen_max_rsi(request)
    if rsi >= deepen_max and (
        is_qed_pen_objective(request) or far_from_soft_threshold(request)
    ):
        kind = "QED-pen" if is_qed_pen_objective(request) else "Docking"
        return _diversify_escape_decision(
            request,
            lineages=lineages,
            rsi=rsi,
            patience=patience,
            rationale=(
                f"{kind} high-RSI pivot: RSI={rsi} ≥ {deepen_max}; "
                "abandon stalled local optimum / deepen grind;"
            ),
        )

    # Plateau entry while far from soft: trigger diversify/escape immediately
    # (do not wait for deepen_max) so new Murckos get seats early.
    if (
        not is_qed_pen_objective(request)
        and rsi >= 2
        and far_from_soft_threshold(request)
    ):
        return _diversify_escape_decision(
            request,
            lineages=lineages,
            rsi=rsi,
            patience=patience,
            rationale=(
                f"Docking plateau escape: RSI={rsi} and best still far from "
                f"soft_threshold; diversify for new scaffolds;"
            ),
        )

    # Near soft_threshold plateau: grind ≤−13.7 only if campaign_mode_enabled.
    # Otherwise escape saturated leaders (diversify / avoid) so explore+reseed
    # can surface new Murckos instead of Me-variants of the −13.9 wall.
    if near_threshold_campaign_from_request(request):
        if campaign_stance_enabled(request):
            thr = getattr(request.human_objective, "soft_threshold", None)
            best = _best_dock(request)
            # f2_qed_pen soft targets (~−9.5) must not use the LE −13.7 focus dock.
            focus_dock = DEFAULT_CAMPAIGN_FOCUS_DOCK
            if is_qed_pen_objective(request) and type(thr) in (int, float):
                focus_dock = float(thr) + float(DEFAULT_CAMPAIGN_BEST_OFFSET)
            elif is_qed_pen_objective(request) and best is not None:
                focus_dock = float(best) + 0.25
            focus = _campaign_focus_murckos(request, focus_dock=focus_dock)
            for row in lineages:
                murcko = row.get("murcko")
                if (
                    murcko
                    and murcko not in focus
                    and int(row.get("rounds_since_lineage_improve") or 0) >= patience
                ):
                    avoid.append(str(murcko))
            return _exploit_decision(
                focus=focus or _trend_focus_murckos(trends),
                avoid=avoid,
                rationale=(
                    f"Near-threshold campaign: best_dock={best} soft_threshold={thr} "
                    f"RSI={rsi}; exploit ≤{focus_dock} Murckos "
                    f"(enum grow_me dock reserve should intensify)."
                ),
            )
        return _diversify_escape_decision(
            request,
            lineages=lineages,
            rsi=rsi,
            patience=patience,
            rationale="Near-threshold escape (campaign_mode_enabled=false):",
        )

    # Edit-trend override: high-sim local SAR failing → diversify / widen.
    # Skip when Phase B: deepen on strong champs (Designer templates still widen).
    if (
        not phase_b
        and high_n >= 8
        and high_wr is not None
        and high_wr < 0.12
    ):
        for row in lineages:
            if float(row.get("fraction_of_all_docks") or 0) > 0.40:
                murcko = row.get("murcko")
                if murcko:
                    avoid.append(str(murcko))
        focus.extend(_trend_focus_murckos(trends))
        for row in lineages:
            murcko = row.get("murcko")
            if murcko and murcko not in avoid and murcko not in focus:
                focus.append(str(murcko))
                if len(focus) >= 3:
                    break
        deltas.niche_max_similarity_to_leader = 0.45
        deltas.backtrack_max_fraction = 0.75
        deltas.max_locals_on_leader_scaffold = 1
        return StrategyDecision(
            stance="diversify",
            focus_lineage_ids=focus[:3],
            avoid_lineage_ids=avoid[:4],
            knob_deltas=deltas,
            rationale=(
                f"Diversify: high-sim local win_rate={high_wr:.2f} (n={high_n}); "
                f"n_lineages_le_12_5={n_le}."
            ),
            source="rules",
        )

    # Mid-sim winning → exploit hot Murckos from trends.
    if (
        mid_n >= 6
        and mid_wr is not None
        and (high_wr is None or mid_wr >= high_wr + 0.05)
        and mid_wr >= 0.20
        and n_le >= 1
    ):
        focus = _trend_focus_murckos(trends) or focus
        if not focus:
            for row in lineages:
                if row.get("trend") == "improving":
                    murcko = row.get("murcko")
                    if murcko:
                        focus.append(str(murcko))
                        break
        if focus:
            return _exploit_decision(
                focus=focus,
                avoid=[],
                rationale=(
                    f"Exploit: mid-sim local win_rate={mid_wr:.2f} (n={mid_n}) "
                    f"leads high-sim SAR."
                ),
            )

    # Phase A: too few strong lineages or leader monopoly → diversify.
    if n_le < min_lineages_le_12_5 or leader_frac > leader_frac_diversify:
        for row in lineages:
            if row.get("trend") == "stalled" or (
                float(row.get("fraction_of_all_docks") or 0) > 0.45
            ):
                murcko = row.get("murcko")
                if murcko:
                    avoid.append(str(murcko))
        for row in lineages:
            murcko = row.get("murcko")
            if murcko and murcko not in avoid and row.get("trend") != "stalled":
                focus.append(str(murcko))
                if len(focus) >= 3:
                    break
        deltas.niche_max_similarity_to_leader = 0.45
        deltas.backtrack_max_fraction = 0.75
        deltas.max_locals_on_leader_scaffold = 1
        return StrategyDecision(
            stance="diversify",
            focus_lineage_ids=focus,
            avoid_lineage_ids=avoid[:4],
            knob_deltas=deltas,
            rationale=(
                f"Diversify: n_lineages_le_12_5={n_le} "
                f"leader_dock_fraction={leader_frac:.2f}."
            ),
            source="rules",
        )

    # Phase B: enough strong lineages + long run-best plateau → deepen stalled champs.
    if phase_b:
        strong = _strong_lineages(lineages, threshold=strong_thr)
        if strong:
            champ = strong[0]
            murcko = str(champ.get("murcko") or "")
            focus = [murcko] if murcko else []
            if len(strong) > 1:
                second = str(strong[1].get("murcko") or "")
                if second and second not in focus:
                    focus.append(second)
            for row in lineages:
                other = row.get("murcko")
                if (
                    other
                    and other not in focus
                    and int(row.get("rounds_since_lineage_improve") or 0) >= patience
                ):
                    avoid.append(str(other))
            target = deepen_dock_target(request)
            score = _lineage_best(champ)
            return _exploit_decision(
                focus=focus,
                avoid=avoid,
                rationale=(
                    f"Deep exploit: RSI={rsi} with n_lineages_le_12_5={n_le}; "
                    f"grind best_score={score} "
                    f"(trend={champ.get('trend')}) toward {target}."
                ),
            )

    # Several strong lineages: exploit the hottest recent improver; keep niche elsewhere.
    improving = [
        row
        for row in lineages
        if row.get("trend") == "improving"
        and _lineage_best(row) is not None
        and float(_lineage_best(row)) <= float(strong_thr)
    ]
    if improving:
        champ = improving[0]
        murcko = str(champ.get("murcko") or "")
        if murcko:
            focus = [murcko]
        for row in lineages:
            other = row.get("murcko")
            if other and other != murcko and int(row.get("rounds_since_lineage_improve") or 0) >= patience:
                avoid.append(str(other))
        return _exploit_decision(
            focus=focus,
            avoid=avoid,
            rationale=(
                f"Exploit improving lineage best_score={_lineage_best(champ)}."
            ),
        )

    # Flat / rotate: diversify lightly toward archive/elite Murckos not over-allocated.
    leader = summary.get("leader_murcko")
    if leader:
        avoid.append(str(leader))
    for row in lineages:
        murcko = row.get("murcko")
        if murcko and murcko not in avoid:
            focus.append(str(murcko))
            if len(focus) >= 2:
                break
    deltas.max_locals_on_leader_scaffold = 2
    return StrategyDecision(
        stance="balanced",
        focus_lineage_ids=focus,
        avoid_lineage_ids=avoid[:2],
        knob_deltas=deltas,
        rationale="Balanced multi-lineage stance; rotate off flat leader pressure.",
        source="rules",
    )


def clamp_knob_deltas(deltas: KnobDeltas | None) -> KnobDeltas | None:
    if deltas is None:
        return None
    data: dict[str, Any] = {}
    for key, (lo, hi) in KNOB_BOUNDS.items():
        raw = getattr(deltas, key, None)
        if raw is None:
            continue
        if key == "max_locals_on_leader_scaffold":
            data[key] = int(max(lo, min(hi, int(raw))))
        else:
            data[key] = float(max(lo, min(hi, float(raw))))
    return KnobDeltas(**data) if data else None


def apply_knob_deltas_to_request(
    request: PlannerRequest,
    decision: StrategyDecision,
) -> PlannerRequest:
    """Copy request with clamped strategist knobs applied for this round only."""
    deltas = clamp_knob_deltas(decision.knob_deltas)
    if deltas is None:
        return request
    updates: dict[str, Any] = {}
    if deltas.niche_max_similarity_to_leader is not None:
        updates["niche_max_similarity_to_leader"] = float(
            deltas.niche_max_similarity_to_leader
        )
    if deltas.max_locals_on_leader_scaffold is not None:
        updates["max_locals_on_leader_scaffold"] = int(
            deltas.max_locals_on_leader_scaffold
        )
    # backtrack_max_fraction is consumed by plateau_reseed, not PlannerRequest;
    # stash on lineage_summary meta via request.meta is unavailable — use digest note.
    if not updates and deltas.backtrack_max_fraction is None:
        return request
    # Persist deltas for audit consumers on the decision; request fields that exist.
    if not updates:
        return request
    return request.model_copy(update=updates)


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


def _elite_by_murcko(
    elites: list[EliteMolecule],
    murckos: list[str],
    fingerprinter,
) -> list[EliteMolecule]:
    wanted = set(murckos)
    if not wanted:
        return []
    matched: list[EliteMolecule] = []
    for elite in elites:
        scaf = _scaffold(elite.smiles, fingerprinter)
        if scaf in wanted:
            matched.append(elite)
    return matched


def apply_parent_board_picks(
    request: PlannerRequest,
    response: PlannerResponse,
    decision: StrategyDecision,
) -> PlannerResponse:
    """Assign local/explore parents and tool prefer_parents from board picks."""
    if response.stop:
        return response
    focus = [s for s in (decision.focus_parents or []) if isinstance(s, str) and s]
    explore = [s for s in (decision.explore_parents or []) if isinstance(s, str) and s]
    niche_keep = set(
        s for s in (decision.niche_keep or []) if isinstance(s, str) and s
    )

    from strategy_planner.chemotype import instruction_for_chemotype, tag_chemotype
    from strategy_planner.parent_board import (
        coerce_parent_board,
        is_stale_focus_row,
        lookup_board_row,
        sanitize_focus_parent_picks,
        scaffold_ban_keys,
        strip_banned_scaffold_parents,
    )

    raw_board = getattr(request, "parent_board", None)
    board = coerce_parent_board(raw_board if isinstance(raw_board, dict) else None)
    focus_k = int(getattr(request, "parent_board_focus_k", 4) or 4)
    dropped_stale: list[str] = []
    dropped_banned: list[str] = []

    # High-RSI / avoid-lineage: hard-strip leader Murcko from focus + tool prefer.
    ban_keys = {
        str(k) for k in (decision.avoid_lineage_ids or []) if isinstance(k, str) and k
    }
    champ_smiles: str | None = None
    ban_leader = False
    if is_qed_pen_objective(request):
        try:
            deepen_max = int(
                getattr(request, "plateau_deepen_max_rsi", None)
                or getattr(request, "champion_stall_escape_rsi", 8)
                or 8
            )
        except (TypeError, ValueError):
            deepen_max = 8
        deepen_max = max(_qed_polish_rounds(request) + 1, deepen_max)
        from strategy_planner.qed_pen_escape import best_f_elite

        champ_elite = best_f_elite(request.elite_pool)
        if champ_elite is not None and champ_elite.smiles:
            champ_smiles = champ_elite.smiles
        mk = _best_f_murcko(request)
        # Strip when high-RSI pivot, or when avoid already names the leader.
        leader_in_avoid = bool(
            mk and mk in ban_keys
        ) or bool(
            champ_smiles and (scaffold_ban_keys(champ_smiles) & ban_keys)
        )
        ban_leader = _rsi(request) >= deepen_max or leader_in_avoid
        if ban_leader and champ_smiles:
            ban_keys |= scaffold_ban_keys(champ_smiles)
            if mk:
                ban_keys.add(mk)

    # f2_qed_pen rails: pin current best-f + sticky QED-recovery parents into focus.
    pinned: list[str] = []
    recovery: list[str] = []
    if is_qed_pen_objective(request):
        from strategy_planner.qed_pen_escape import (
            POLISH_INSTRUCTION,
            RECOVERY_INSTRUCTION,
            load_qed_recovery,
        )

        run_dir = None
        if isinstance(raw_board, dict):
            run_dir = raw_board.get("_run_dir")
        if (not ban_leader) and _rsi(request) < _best_f_pin_rsi(request):
            if champ_smiles:
                pinned.append(champ_smiles)
        for row in (load_qed_recovery(run_dir).get("parents") or []):
            smi = row.get("smiles") if isinstance(row, dict) else None
            if isinstance(smi, str) and smi and smi not in recovery:
                recovery.append(smi)
        if ban_leader and ban_keys:
            recovery, _ = strip_banned_scaffold_parents(
                recovery, ban_keys=ban_keys, champ_smiles=champ_smiles
            )
        # Prepend pins so sanitize keeps them when possible.
        focus = list(dict.fromkeys([*pinned, *recovery, *focus]))
        prefer = dict(decision.tool_prefer_parents or {})
        polish_tools = ("enum_edits", "aza_scan", "halo_migrate", "brics_replace")
        for tool in polish_tools:
            cur = [s for s in (prefer.get(tool) or []) if isinstance(s, str)]
            prefer[tool] = list(dict.fromkeys([*pinned, *recovery, *cur]))[:4]
        decision = decision.model_copy(
            update={
                "focus_parents": list(focus),
                "tool_prefer_parents": prefer,
            }
        )

    # On diversify, drop far-from-best board seats (δF gate) so we don't grind
    # weak sulfonamide niches while the run-best sits untouched.
    max_delta_f = None
    if decision.stance == "diversify" and is_qed_pen_objective(request):
        try:
            max_delta_f = float(
                getattr(request, "diversify_focus_max_delta_f", 1.25) or 1.25
            )
        except (TypeError, ValueError):
            max_delta_f = 1.25

    # Safety net: drop STALE flat focus even if soft overlay was skipped/bypassed.
    # Never treat pinned best-f / recovery parents as stale-droppable in the same pass:
    # sanitize may backfill, then we re-prepend pins below.
    if board is not None and (
        focus or explore or decision.tool_prefer_parents
        or getattr(request, "parent_board_enabled", False)
    ):
        focus, dropped_stale = sanitize_focus_parent_picks(
            board, focus, focus_k=focus_k, max_delta_f=max_delta_f
        )
        if pinned or recovery:
            focus = list(dict.fromkeys([*pinned, *recovery, *focus]))[: max(focus_k, len(pinned) + len(recovery))]
        if niche_keep:
            niche_list, _ = sanitize_focus_parent_picks(
                board,
                list(niche_keep),
                focus_k=6,
                backfill=False,
                max_delta_f=max_delta_f,
            )
            niche_keep = set(niche_list)
        prefer = dict(decision.tool_prefer_parents or {})
        if prefer.get("enum_edits"):
            cleaned_enum: list[str] = []
            for s in prefer["enum_edits"]:
                row = lookup_board_row(board, s)
                if row is not None and is_stale_focus_row(row):
                    continue
                cleaned_enum.append(s)
            if cleaned_enum:
                prefer["enum_edits"] = cleaned_enum
            else:
                prefer.pop("enum_edits", None)
        decision = decision.model_copy(
            update={
                "focus_parents": list(focus),
                "niche_keep": list(niche_keep),
                "tool_prefer_parents": prefer,
            }
        )

    # Hard leader ban after stale sanitize (and even when board is absent).
    if ban_leader and (ban_keys or champ_smiles):
        focus, drop_f = strip_banned_scaffold_parents(
            focus, ban_keys=ban_keys, champ_smiles=champ_smiles
        )
        explore, drop_e = strip_banned_scaffold_parents(
            explore, ban_keys=ban_keys, champ_smiles=champ_smiles
        )
        dropped_banned.extend(drop_f)
        dropped_banned.extend(drop_e)
        if niche_keep:
            niche_list, drop_n = strip_banned_scaffold_parents(
                list(niche_keep), ban_keys=ban_keys, champ_smiles=champ_smiles
            )
            niche_keep = set(niche_list)
            dropped_banned.extend(drop_n)
        prefer = dict(decision.tool_prefer_parents or {})
        for tool, parents in list(prefer.items()):
            cleaned, drop_t = strip_banned_scaffold_parents(
                parents, ban_keys=ban_keys, champ_smiles=champ_smiles
            )
            dropped_banned.extend(drop_t)
            if cleaned:
                prefer[tool] = cleaned
            else:
                prefer.pop(tool, None)
        decision = decision.model_copy(
            update={
                "focus_parents": list(focus),
                "explore_parents": list(explore),
                "niche_keep": list(niche_keep),
                "tool_prefer_parents": prefer,
            }
        )

    if not focus and not explore and not decision.tool_prefer_parents:
        return response

    # Index elites / backtrack for seed_id + dock.
    by_smi: dict[str, EliteMolecule] = {}
    for elite in list(request.elite_pool or []) + list(request.backtrack_pool or []):
        if elite.smiles and elite.smiles not in by_smi:
            by_smi[elite.smiles] = elite

    recovery_set = set(recovery)
    pinned_set = set(pinned)

    def _packet_for(smiles: str, *, mode: str) -> dict[str, Any]:
        elite = by_smi.get(smiles)
        row = lookup_board_row(board, smiles)
        seed_id = (
            elite.seed_id
            if elite is not None
            else (row.seed_id if row is not None and row.seed_id else f"board_{abs(hash(smiles)) % 10**8}")
        )
        dock = elite.dock if elite is not None else (row.f if row is not None else None)
        chemprop = elite.chemprop if elite is not None else None
        tag = tag_chemotype(smiles)
        instr = instruction_for_chemotype(tag)
        if mode == "explore":
            instr = explore_instruction_for(request)
        elif smiles in recovery_set:
            instr = RECOVERY_INSTRUCTION
        elif smiles in pinned_set and is_qed_pen_objective(request):
            instr = POLISH_INSTRUCTION
        return {
            "seed_id": seed_id,
            "smiles": smiles,
            "dock": dock,
            "chemprop": chemprop,
            "keep_smarts": [],
            "instruction": instr,
        }

    workers: list = []
    focus_idx = 0
    explore_idx = 0
    n_local_assigned = 0
    n_explore_assigned = 0
    for worker in response.workers:
        instr_l = (worker.instruction or "").lower()
        # Preserve niche / curriculum seats unless niche_keep explicitly lists replacements.
        if worker.mode == "local" and "niche" in instr_l and worker.smiles:
            if niche_keep and worker.smiles not in niche_keep and focus:
                # Optionally rotate niche onto niche_keep list.
                smi = list(niche_keep)[n_local_assigned % max(1, len(niche_keep))]
                workers.append(worker.model_copy(update=_packet_for(smi, mode="local")))
                n_local_assigned += 1
                continue
            workers.append(worker)
            continue
        if worker.mode == "local" and (
            "shrink oversize" in instr_l or "grow lean parent" in instr_l
        ):
            workers.append(worker)
            continue
        if worker.mode == "local" and focus:
            smi = focus[focus_idx % len(focus)]
            focus_idx += 1
            workers.append(worker.model_copy(update=_packet_for(smi, mode="local")))
            n_local_assigned += 1
            continue
        if worker.mode == "explore" and explore:
            smi = explore[explore_idx % len(explore)]
            explore_idx += 1
            workers.append(worker.model_copy(update=_packet_for(smi, mode="explore")))
            n_explore_assigned += 1
            continue
        workers.append(worker)

    # Patch tool prefer_parents on strategy budgets.
    meta = dict(response.meta or {})
    decision_dump = decision.model_dump(mode="json")
    prefer = decision.tool_prefer_parents or {}
    action_parents = focus[:2] if is_qed_pen_objective(request) and is_plateau(request) else []
    if prefer or action_parents:
        budgets = list(decision_dump.get("tool_budgets") or [])
        patched = []
        for b in budgets:
            if not isinstance(b, dict):
                continue
            name = b.get("name")
            parents = prefer.get(str(name)) if name else None
            args = dict(b.get("args") or {})
            if parents:
                args["prefer_parents"] = list(parents)[:8]
            if name == "enum_edits" and action_parents:
                args["focus_parents"] = action_parents
            patched.append({**b, "args": args})
        decision_dump["tool_budgets"] = patched
        # Also mirror onto strategy_decision in meta after attach.
    meta["strategy_decision"] = decision_dump
    meta["parent_board_applied"] = {
        "n_local_assigned": n_local_assigned,
        "n_explore_assigned": n_explore_assigned,
        "n_focus": len(focus),
        "n_explore_parents": len(explore),
        "n_stale_focus_dropped": len(dropped_stale),
        "stale_focus_dropped": list(dropped_stale)[:8],
        "n_banned_scaffold_dropped": len(dropped_banned),
        "banned_scaffold_dropped": list(dict.fromkeys(dropped_banned))[:8],
        "ban_leader": ban_leader,
    }
    if action_parents:
        meta["focus_parent_actions"] = action_parents

    return response.model_copy(update={"workers": workers, "meta": meta})


def apply_stance_to_workers(
    request: PlannerRequest,
    response: PlannerResponse,
    decision: StrategyDecision,
    *,
    fingerprinter=None,
) -> PlannerResponse:
    """Reassign local parents toward focus lineages / away from avoid Murckos."""
    if response.stop or decision.stance == "balanced" and not decision.focus_lineage_ids:
        meta = dict(response.meta or {})
        meta["strategy_decision"] = decision.model_dump(mode="json")
        return response.model_copy(update={"meta": meta})

    fp = fingerprinter or _fingerprinter()
    avoid = set(decision.avoid_lineage_ids)
    focus_elites = _elite_by_murcko(
        request.elite_pool, decision.focus_lineage_ids, fp
    )
    # Fall back to backtrack pool for diversify focus when elites lack those Murckos.
    if not focus_elites and request.backtrack_pool:
        focus_elites = _elite_by_murcko(
            list(request.backtrack_pool), decision.focus_lineage_ids, fp
        )
    if not focus_elites and decision.stance == "diversify" and request.backtrack_pool:
        focus_elites = [
            e
            for e in request.backtrack_pool
            if _scaffold(e.smiles, fp) not in avoid
        ]

    if not focus_elites:
        meta = dict(response.meta or {})
        meta["strategy_decision"] = decision.model_dump(mode="json")
        return response.model_copy(update={"meta": meta})

    from strategy_planner.chemotype import instruction_for_chemotype, tag_chemotype

    # Soft per-SMILES reuse when cycling focus parents (matches enforce default).
    usage: dict[str, int] = {}
    for worker in response.workers:
        if worker.mode == "local" and worker.smiles:
            usage[worker.smiles] = usage.get(worker.smiles, 0) + 1

    workers: list[WorkerPacket] = []
    focus_idx = 0
    reassigned = 0
    max_per = 2
    for worker in response.workers:
        if worker.mode != "local":
            workers.append(worker)
            continue
        scaf = _scaffold(worker.smiles, fp)
        should_move = False
        if decision.stance == "diversify" and scaf in avoid:
            should_move = True
        elif decision.stance == "exploit_lineage" and decision.focus_lineage_ids:
            # Keep at most half of locals on non-focus; move extras onto champ.
            # Simpler: if avoid or not focus when we have focus elites, reassign some.
            instr_l = (worker.instruction or "").lower()
            # Shrink/grow curriculum parents must stay put (do not steal onto focus).
            if "shrink oversize" in instr_l or "grow lean parent" in instr_l:
                should_move = False
            elif scaf in avoid:
                should_move = True
            elif scaf not in set(decision.focus_lineage_ids) and reassigned < 2:
                # Leave niche slots alone if instruction mentions niche.
                if "niche" not in instr_l:
                    should_move = True
        if not should_move:
            workers.append(worker)
            continue
        # Prefer focus elites under soft SMILES cap.
        alt = None
        n_focus = len(focus_elites)
        for offset in range(n_focus):
            cand = focus_elites[(focus_idx + offset) % n_focus]
            # Subtract current worker if moving off that SMILES.
            projected = usage.get(cand.smiles, 0)
            if worker.smiles == cand.smiles:
                projected = max(0, projected - 1)
            if projected < max_per:
                alt = cand
                focus_idx = focus_idx + offset + 1
                break
        if alt is None:
            alt = focus_elites[focus_idx % n_focus]
            focus_idx += 1
        if worker.smiles:
            usage[worker.smiles] = max(0, usage.get(worker.smiles, 0) - 1)
        usage[alt.smiles] = usage.get(alt.smiles, 0) + 1
        reassigned += 1
        tag = tag_chemotype(alt.smiles)
        workers.append(
            worker.model_copy(
                update={
                    "seed_id": alt.seed_id,
                    "smiles": alt.smiles,
                    "dock": alt.dock,
                    "chemprop": alt.chemprop,
                    "keep_smarts": [],
                    "instruction": instruction_for_chemotype(tag),
                }
            )
        )

    meta = dict(response.meta or {})
    meta["strategy_decision"] = decision.model_dump(mode="json")
    meta["strategy_reassigned"] = reassigned
    return response.model_copy(update={"workers": workers, "meta": meta})


_CRITIC_CLAUSE_CAP = 120
_SOFT_LLM_CLAUSE_CAP = 160
_SOFT_LLM_INSTRUCTION_MIN = 24
_INSTRUCTION_CAP = 480

MID_SIM_BAND = (0.4, 0.6)
WIDEN_SIM_BAND = (0.35, 0.55)


def _reject_smiles_or_override(cleaned: str) -> bool:
    """True if text looks like SMILES / parent overrides (should be dropped)."""
    import re

    low = cleaned.lower()
    banned = (
        "parent_smiles",
        "seed_id",
        "smiles:",
        "smiles =",
        "worker_id",
        "n_propose",
        "mode=",
    )
    if any(tok in low for tok in banned):
        return True
    compact = cleaned.replace(" ", "")
    if len(compact) >= 24 and " " not in cleaned:
        if re.search(r"[cnopsf]|[=#]|c1|C1|\\\\", compact, flags=re.I):
            return True
    if re.search(r"(?:^|\s)(?:Cc?\d|O=C|c1ccc)[A-Za-z0-9@+\-\[\]\(\)=#\\/]{12,}", cleaned):
        return True
    return False


def sanitize_instruction_clause(text: str | None, *, cap: int = _SOFT_LLM_CLAUSE_CAP) -> str | None:
    """Keep short English chemistry guidance; drop SMILES / parent overrides."""
    if not isinstance(text, str):
        return None
    cleaned = " ".join(text.split()).strip()
    if not cleaned:
        return None
    cleaned = cleaned[:cap]
    if _reject_smiles_or_override(cleaned):
        return None
    return cleaned


def sanitize_designer_instruction(
    text: str | None,
    *,
    mode: str | None = None,
    cap: int = _INSTRUCTION_CAP,
    min_len: int = _SOFT_LLM_INSTRUCTION_MIN,
) -> str | None:
    """Validate a full per-mode Designer instruction; None → keep rules template."""
    if not isinstance(text, str):
        return None
    cleaned = " ".join(text.split()).strip()
    if len(cleaned) < min_len:
        return None
    cleaned = cleaned[:cap]
    if _reject_smiles_or_override(cleaned):
        return None
    # Must look like English guidance (at least one space).
    if " " not in cleaned:
        return None
    low = cleaned.lower()
    if mode == "local":
        # Soft check: locals should edit the given parent, not invent a new series.
        if any(tok in low for tok in ("new scaffold", "unrelated core", "scaffold hop")):
            if not any(tok in low for tok in ("preserve", "parent", "this elite", "this chemotype", "local")):
                return None
    elif mode == "explore":
        if any(tok in low for tok in ("preserve this chemotype", "niche-local only")):
            return None
    return cleaned


def _append_clause(instruction: str, clause: str, *, cap: int = _INSTRUCTION_CAP) -> str:
    clause = " ".join(clause.split())
    if not clause:
        return instruction[:cap]
    base = (instruction or "").rstrip()
    if clause.lower() in base.lower():
        return base[:cap]
    joined = f"{base} {clause}" if base else clause
    return joined[:cap]


def _critic_clause(request: PlannerRequest) -> str | None:
    critique = request.last_critique
    if critique is None:
        return None
    bits: list[str] = []
    if critique.mix_hint:
        bits.append(str(critique.mix_hint).strip())
    notes = critique.notes or ""
    # Prefer an explicit next_steps / goal_alignment scrap from sticky notes JSON.
    if "next_steps" in notes.lower() or "goal_alignment" in notes.lower():
        bits.append(notes.strip()[:_CRITIC_CLAUSE_CAP])
    elif notes.strip():
        bits.append(notes.strip()[:_CRITIC_CLAUSE_CAP])
    if not bits:
        return None
    return ("Critic: " + " ".join(bits))[:_CRITIC_CLAUSE_CAP]


def apply_designer_prompt_templates(
    request: PlannerRequest,
    response: PlannerResponse,
    decision: StrategyDecision,
    *,
    pose_report_ctx: dict[str, Any] | None = None,
    worker_instruction_ids: set[str] | None = None,
) -> PlannerResponse:
    """Deterministic instruction + sim_to_parent bands from edit_trends + sticky Critic.

    Optional ``pose_report_ctx`` (run_dir, chemistry_signature, docking_signature,
    settings) appends ProLIF Pose IFP text to local workers after trend/critic clauses.
    """
    if response.stop or not response.workers:
        return response

    trends = getattr(request, "edit_trends", None) or {}
    high = _slice_stats(trends, "local_same_murcko_high_sim")
    mid = _slice_stats(trends, "local_same_murcko_mid_sim")
    explore = _slice_stats(trends, "explore_or_reseed")
    high_wr = _win_rate(high)
    mid_wr = _win_rate(mid)
    high_n = int(high.get("n") or 0)
    mid_n = int(mid.get("n") or 0)
    explore_n = int(explore.get("n") or 0)
    explore_hits = int(explore.get("n_explore_hit") or 0)
    explore_hit_rate = (explore_hits / explore_n) if explore_n else None

    hot_murckos = set(_trend_focus_murckos(trends, limit=3))
    widen_local = high_n >= 8 and high_wr is not None and high_wr < 0.12
    prefer_mid = (
        mid_n >= 4
        and mid_wr is not None
        and (high_wr is None or mid_wr >= (high_wr or 0) )
        and mid_wr >= 0.15
    )
    explore_widen = (
        explore_n >= 6
        and explore_hit_rate is not None
        and explore_hit_rate < 0.10
    )
    critic_clause = _critic_clause(request)
    soft_by_worker: dict[str, str] = {}
    if decision.worker_instructions:
        for wid, text in decision.worker_instructions.items():
            # Mode unknown until we see the worker; sanitize loosely here and
            # re-check with mode when applying.
            cleaned = sanitize_designer_instruction(text, mode=None)
            if cleaned:
                soft_by_worker[str(wid)] = cleaned
    # Mode-wide designer_instructions often carry QED-polish language from the
    # soft-knob LLM. On raw-docking / non-qed_pen objectives that overwrite
    # worker-specific rules SAR (and truncates productive cores). Keep the
    # mode-wide full replace for f2_qed_pen only; per-worker instructions and
    # append-only clauses still apply on every objective.
    soft_mode_replace_enabled = is_qed_pen_objective(request)
    soft_by_mode: dict[str, str] = {}
    if soft_mode_replace_enabled and decision.designer_instructions is not None:
        for mode in ("local", "explore", "diverse"):
            full = sanitize_designer_instruction(
                getattr(decision.designer_instructions, mode, None),
                mode=mode,
            )
            if full:
                soft_by_mode[mode] = full
    soft_clauses: dict[str, str] = {}
    if decision.instruction_clauses is not None:
        for mode in ("local", "explore", "diverse"):
            clause = sanitize_instruction_clause(
                getattr(decision.instruction_clauses, mode, None)
            )
            if clause:
                soft_clauses[mode] = clause
    fp = _fingerprinter() if hot_murckos else None

    workers: list[WorkerPacket] = []
    rewrites = 0
    soft_replaced = 0
    soft_appended = 0
    soft_fallback = 0
    soft_worker_hits = 0
    soft_mode_hits = 0
    for worker in response.workers:
        updates: dict[str, Any] = {}
        rules_instruction = worker.instruction or ""
        instruction = rules_instruction
        used_llm_full = False
        llm_full = None
        raw_worker = None
        if worker_instruction_ids is None or worker.worker_id in worker_instruction_ids:
            raw_worker = (decision.worker_instructions or {}).get(worker.worker_id)
        if raw_worker is not None:
            llm_full = sanitize_designer_instruction(raw_worker, mode=worker.mode)
            if llm_full:
                soft_worker_hits += 1
        if llm_full is None and soft_mode_replace_enabled:
            llm_full = soft_by_mode.get(worker.mode)
            if llm_full:
                soft_mode_hits += 1
        if llm_full:
            instruction = llm_full
            used_llm_full = True
            soft_replaced += 1
            rewrites += 1
        if worker.mode == "local":
            scaf = _scaffold(worker.smiles, fp) if fp is not None else ""
            if widen_local:
                if not used_llm_full:
                    instruction = _append_clause(
                        instruction,
                        "Widen edits; avoid near-clone tweaks; favor mid-sim linker/substituent SAR.",
                    )
                    rewrites += 1
                updates["sim_to_parent"] = WIDEN_SIM_BAND
            elif prefer_mid:
                if not used_llm_full:
                    instruction = _append_clause(
                        instruction,
                        "Prefer mid-band SAR (linker/substituent); keep productive core.",
                    )
                    rewrites += 1
                updates["sim_to_parent"] = MID_SIM_BAND
            if not used_llm_full and scaf and scaf in hot_murckos:
                instruction = _append_clause(
                    instruction,
                    "Grind this chemotype; linker/substituent SAR that worked mid-sim.",
                )
                rewrites += 1
            if (
                not used_llm_full
                and decision.stance == "exploit_lineage"
                and decision.focus_lineage_ids
                and scaf in set(decision.focus_lineage_ids)
            ):
                if should_deep_exploit(request):
                    target = deepen_dock_target(request)
                    instruction = _append_clause(
                        instruction,
                        f"Deep plateau: grind this ≤−12.5 Murcko toward {target}; "
                        "productive mid-sim SAR, not scaffold hopping.",
                    )
                else:
                    instruction = _append_clause(
                        instruction,
                        "Exploit focus lineage; stay on this productive Murcko.",
                    )
            if critic_clause and "niche" not in instruction.lower():
                instruction = _append_clause(instruction, critic_clause)
        elif worker.mode == "explore":
            if not used_llm_full and is_plateau(request):
                # Escape contract distinct from niche-local SAR.
                if not explore_instruction_matches(instruction, request):
                    instruction = explore_instruction_for(request, plateau=True)
                    rewrites += 1
            if not used_llm_full and (explore_widen or decision.stance == "diversify"):
                instruction = _append_clause(
                    instruction,
                    "Larger scaffold jump; do not echo failed local motifs.",
                )
                rewrites += 1
            if critic_clause:
                instruction = _append_clause(instruction, critic_clause)
        if not used_llm_full:
            soft_clause = soft_clauses.get(worker.mode)
            if soft_clause:
                before = instruction
                instruction = _append_clause(instruction, soft_clause)
                if instruction != before:
                    soft_appended += 1
                    rewrites += 1
            elif decision.worker_instructions is not None or (
                soft_mode_replace_enabled and decision.designer_instructions is not None
            ):
                # LLM was asked for full instructions but this worker kept rules text.
                soft_fallback += 1
        if instruction != rules_instruction:
            updates["instruction"] = instruction[:_INSTRUCTION_CAP]
        workers.append(worker.model_copy(update=updates) if updates else worker)

    # Keep round_spec local_sim band aligned when we widened locals.
    round_spec = response.round_spec
    if round_spec is not None and widen_local:
        round_spec = round_spec.model_copy(update={"local_sim_to_parent": WIDEN_SIM_BAND})
    elif round_spec is not None and prefer_mid:
        round_spec = round_spec.model_copy(update={"local_sim_to_parent": MID_SIM_BAND})

    meta = dict(response.meta or {})
    meta["designer_prompt_rewrites"] = rewrites
    meta["designer_prompt_flags"] = {
        "widen_local": widen_local,
        "prefer_mid": prefer_mid,
        "explore_widen": explore_widen,
        "hot_murckos": sorted(hot_murckos),
        "soft_mode_replace_enabled": soft_mode_replace_enabled,
        "soft_worker_instructions": soft_by_worker or None,
        "soft_worker_instructions_hits": soft_worker_hits,
        "soft_designer_instructions": soft_by_mode or None,
        "soft_designer_instructions_mode_hits": soft_mode_hits,
        "soft_designer_instructions_replaced": soft_replaced,
        "soft_instruction_clauses": soft_clauses or None,
        "soft_instruction_clauses_applied": soft_appended,
        "soft_instruction_rules_fallback": soft_fallback,
    }
    if pose_report_ctx and (pose_report_ctx.get("settings") or {}).get("enabled"):
        try:
            from docking_selection.pose_report import inject_pose_reports_into_workers

            workers = inject_pose_reports_into_workers(
                workers,
                run_dir=pose_report_ctx["run_dir"],
                chemistry_signature=pose_report_ctx["chemistry_signature"],
                docking_signature=pose_report_ctx["docking_signature"],
                settings=pose_report_ctx.get("settings") or {},
            )
            meta["pose_reports_injected"] = True
        except Exception:
            meta["pose_reports_injected"] = False
    return response.model_copy(
        update={"workers": workers, "round_spec": round_spec, "meta": meta}
    )


def _phase_b_knob_deltas(deltas: KnobDeltas | None) -> KnobDeltas:
    """During deep exploit: grind locals, do not wander via backtrack."""
    base = deltas.model_dump(exclude_none=True) if deltas is not None else {}
    locals_cap = base.get("max_locals_on_leader_scaffold")
    if locals_cap is None or int(locals_cap) < 3:
        base["max_locals_on_leader_scaffold"] = 3
    backtrack = base.get("backtrack_max_fraction")
    if backtrack is None or float(backtrack) > 0.45:
        base["backtrack_max_fraction"] = 0.45
    return clamp_knob_deltas(KnobDeltas(**base)) or KnobDeltas(
        max_locals_on_leader_scaffold=3,
        backtrack_max_fraction=0.45,
    )


def _focus_from_strong_lineages(request: PlannerRequest) -> list[str]:
    strong = _strong_lineages(_lineages(request))
    out: list[str] = []
    for row in strong:
        murcko = row.get("murcko")
        if murcko and str(murcko) not in out:
            out.append(str(murcko))
        if len(out) >= 2:
            break
    return out


def _preserve_soft_instructions(
    soft: StrategyDecision,
    overridden: StrategyDecision,
) -> StrategyDecision:
    """Keep soft Designer instruction text when stance/knobs are rules-overridden.

    Stance/focus/avoid/knobs come from ``overridden``; worker/mode instruction
    payloads from ``soft`` still apply so LLM chemistry advice is not discarded.
    """
    updates: dict[str, Any] = {}
    if soft.worker_instructions and not overridden.worker_instructions:
        updates["worker_instructions"] = dict(soft.worker_instructions)
    if soft.designer_instructions is not None and overridden.designer_instructions is None:
        updates["designer_instructions"] = soft.designer_instructions
    if soft.instruction_clauses is not None and overridden.instruction_clauses is None:
        updates["instruction_clauses"] = soft.instruction_clauses
    # Keep plateau board seat picks even when stance is rules-overridden.
    if soft.focus_parents and not overridden.focus_parents:
        updates["focus_parents"] = list(soft.focus_parents)
    if soft.niche_keep and not overridden.niche_keep:
        updates["niche_keep"] = list(soft.niche_keep)
    if soft.explore_parents and not overridden.explore_parents:
        updates["explore_parents"] = list(soft.explore_parents)
    if soft.tool_prefer_parents and not overridden.tool_prefer_parents:
        updates["tool_prefer_parents"] = dict(soft.tool_prefer_parents)
    if not updates:
        return overridden
    return overridden.model_copy(update=updates)


def reinforce_exploit_decision(
    request: PlannerRequest,
    decision: StrategyDecision,
    rules_decision: StrategyDecision,
) -> StrategyDecision:
    """Fill empty exploit focus; Phase B clamps knobs toward deepen."""
    updates: dict[str, Any] = {}
    notes: list[str] = []

    if decision.stance == "exploit_lineage" and not decision.focus_lineage_ids:
        focus = list(rules_decision.focus_lineage_ids) or _focus_from_strong_lineages(
            request
        )
        if focus:
            updates["focus_lineage_ids"] = focus[:2]
            if rules_decision.avoid_lineage_ids and not decision.avoid_lineage_ids:
                updates["avoid_lineage_ids"] = list(rules_decision.avoid_lineage_ids)[:3]
            notes.append("filled empty exploit focus from rules/strong lineages")

    if should_deep_exploit(request) and decision.stance == "exploit_lineage":
        clamped = _phase_b_knob_deltas(decision.knob_deltas)
        prev = decision.knob_deltas
        if prev is None or clamped.model_dump() != (prev.model_dump() if prev else {}):
            updates["knob_deltas"] = clamped
            notes.append("clamped Phase B knobs (locals≥3, backtrack≤0.45)")

    if not updates:
        return decision
    rationale = decision.rationale or ""
    if notes:
        suffix = "; ".join(notes)
        rationale = f"{rationale} ({suffix})." if rationale else suffix
    updates["rationale"] = rationale
    return decision.model_copy(update=updates)


def _attach_tool_budgets(
    request: PlannerRequest,
    decision: StrategyDecision,
    *,
    tool_caps: ToolCaps | None,
    soft_overlay: list | None = None,
) -> StrategyDecision:
    """Fill/clamp tool_budgets from rules (+ optional soft overlay)."""
    caps = tool_caps or ToolCaps()
    # If caps left enum disabled (no settings), still allocate from per_tool_max
    # when caller already set enabled flags via tool_caps_from_settings.
    base = default_tool_budgets(request, caps, stance=decision.stance)
    # Soft proposal may carry tool_budgets on the soft decision or overlay list.
    overlay = soft_overlay
    if overlay is None and decision.tool_budgets:
        overlay = decision.tool_budgets
    merged = merge_tool_budget_overlay(base, overlay if overlay is not base else None, caps)
    # If soft only patched knobs/stance and left tool_budgets empty, keep rules base.
    if not overlay:
        merged = base
    return decision.model_copy(update={"tool_budgets": merged})


def run_strategist(
    request: PlannerRequest,
    response: PlannerResponse,
    *,
    campaign_inbox=None,
    tool_caps: ToolCaps | None = None,
) -> tuple[PlannerRequest, PlannerResponse, StrategyDecision]:
    """Decide stance, optionally tweak request knobs, apply to workers.

    Prefer a clamped soft-knob LLM proposal on ``meta.soft_knob_proposal`` when
    present; otherwise use the deterministic governor.
    Phase B (deep exploit) overrides a soft ``diversify`` stance so long
    plateaus with enough strong lineages deepen instead of wandering.
    Soft exploit with empty focus is filled from rules; Phase B knobs are
    clamped toward grind (not wander).
    When stance is rules-overridden, soft ``worker_instructions`` /
    ``designer_instructions`` are preserved so LLM chemistry advice still
    reaches Designers. Edit-trend/critic clauses may still append afterward.
    Optional ``campaign_inbox`` (async side-car) merges allowlisted patches last.
    Attaches clamped ``tool_budgets`` for controller tool execution.
    """
    if campaign_inbox is not None:
        from strategy_planner.campaign_inbox import apply_inbox_to_request

        request = apply_inbox_to_request(request, campaign_inbox)

    rules_decision = decide_strategy(request)
    rules_decision = rules_decision.model_copy(
        update={"knob_deltas": clamp_knob_deltas(rules_decision.knob_deltas)}
    )

    soft_decision: StrategyDecision | None = None
    decision: StrategyDecision | None = None
    soft_tool_overlay: list | None = None
    proposal = (response.meta or {}).get("soft_knob_proposal")
    if isinstance(proposal, dict):
        try:
            soft_decision = StrategyDecision.model_validate(proposal)
            soft_tool_overlay = list(soft_decision.tool_budgets or []) or None
            soft_decision = soft_decision.model_copy(
                update={
                    "knob_deltas": clamp_knob_deltas(soft_decision.knob_deltas),
                    "source": soft_decision.source or "llm_soft_knob",
                    # Budgets attached after stance resolve.
                    "tool_budgets": [],
                }
            )
            decision = soft_decision
        except Exception:
            soft_decision = None
            decision = None
            soft_tool_overlay = None

    if decision is None:
        decision = rules_decision
    elif (
        should_deep_exploit(request)
        and decision.stance == "diversify"
        and rules_decision.stance == "exploit_lineage"
        # Do not undo scaffold-escape diversify when campaign grind is off.
        and not (
            near_threshold_campaign_from_request(request)
            and not campaign_stance_enabled(request)
        )
    ):
        # Soft-knob must not undo Phase B deep grind.
        decision = rules_decision.model_copy(
            update={
                "rationale": (
                    f"{rules_decision.rationale} "
                    "(overrode soft diversify during deep exploit)."
                ),
                "source": "rules",
            }
        )
        if soft_decision is not None:
            decision = _preserve_soft_instructions(soft_decision, decision)
    elif (
        near_threshold_campaign_from_request(request)
        and not campaign_stance_enabled(request)
        and rules_decision.stance == "diversify"
        and decision.stance == "exploit_lineage"
    ):
        # Soft exploit must not undo escape diversify.
        decision = rules_decision.model_copy(
            update={
                "rationale": (
                    f"{rules_decision.rationale} "
                    "(overrode soft exploit during near-threshold escape)."
                ),
                "source": "rules",
            }
        )
        if soft_decision is not None:
            decision = _preserve_soft_instructions(soft_decision, decision)

    decision = reinforce_exploit_decision(request, decision, rules_decision)

    if campaign_inbox is not None:
        from strategy_planner.campaign_inbox import merge_inbox_into_decision

        decision = merge_inbox_into_decision(decision, campaign_inbox)
        decision = decision.model_copy(
            update={"knob_deltas": clamp_knob_deltas(decision.knob_deltas)}
        )

    decision = _attach_tool_budgets(
        request,
        decision,
        tool_caps=tool_caps,
        soft_overlay=soft_tool_overlay,
    )

    tuned_request = apply_knob_deltas_to_request(request, decision)
    tuned_response = apply_stance_to_workers(tuned_request, response, decision)
    if (
        decision.focus_parents
        or decision.explore_parents
        or decision.tool_prefer_parents
        or getattr(tuned_request, "parent_board", None)
    ):
        tuned_response = apply_parent_board_picks(
            tuned_request, tuned_response, decision
        )
        # Keep the entire finalized decision, including patched tool arguments.
        applied = (tuned_response.meta or {}).get("strategy_decision")
        if isinstance(applied, dict):
            decision = StrategyDecision.model_validate(applied)

    # The LLM wrote each worker's instruction for the parent in its draft.
    # Reassigned workers can still use the mode-wide fallback.
    draft_bindings = {w.worker_id: (w.mode, w.seed_id, w.smiles) for w in response.workers}
    worker_instruction_ids = {
        w.worker_id for w in tuned_response.workers
        if draft_bindings.get(w.worker_id) == (w.mode, w.seed_id, w.smiles)
    }
    tuned_response = apply_designer_prompt_templates(
        tuned_request, tuned_response, decision, worker_instruction_ids=worker_instruction_ids
    )
    # Ensure final meta carries budgets (apply_stance already dumps decision).
    meta = dict(tuned_response.meta or {})
    meta["strategy_decision"] = decision.model_dump(mode="json")
    if getattr(tuned_request, "parent_board", None):
        meta["parent_board"] = tuned_request.parent_board
    tuned_response = tuned_response.model_copy(update={"meta": meta})
    return tuned_request, tuned_response, decision
