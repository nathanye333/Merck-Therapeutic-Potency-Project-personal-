"""Planner-allocatable molecular tool budgets.

Config supplies enable flags + hard caps. Rules/strategist choose per-round
``n`` / args; soft LLM may only tweak within clamps.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from strategy_planner.rules import PLATEAU_ROUNDS, is_plateau
from strategy_planner.schemas import PlannerRequest

ToolName = Literal[
    "enum_edits",
    "brics_crossover",
    "pick_dockstring_seeds",
    "brics_replace",
    "mmp_edits",
    "scaffold_hop_retrieve",
    "pose_filter",
    "rxn_explore",
    "ga_mutate",
    "selfies_mutate",
    "aza_scan",
    "halo_migrate",
    "ring_contract",
]

PHASE1_TOOLS: frozenset[str] = frozenset(
    {"enum_edits", "brics_crossover", "pick_dockstring_seeds"}
)

ALL_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "enum_edits",
        "brics_crossover",
        "pick_dockstring_seeds",
        "brics_replace",
        "mmp_edits",
        "scaffold_hop_retrieve",
        "pose_filter",
        "rxn_explore",
        "ga_mutate",
        "selfies_mutate",
        "aza_scan",
        "halo_migrate",
        "ring_contract",
    }
)

# Generator tools that consume propose slots (pose_filter is a gate, not a gen).
GENERATOR_TOOLS: frozenset[str] = frozenset(
    {
        "enum_edits",
        "brics_crossover",
        "brics_replace",
        "mmp_edits",
        "scaffold_hop_retrieve",
        "rxn_explore",
        "ga_mutate",
        "selfies_mutate",
        "aza_scan",
        "halo_migrate",
        "ring_contract",
    }
)

DEFAULT_MAX_TOOL_FRACTION = 0.70
DEFAULT_MAX_PROPOSALS = 50

# Per-tool default caps when config omits them.
DEFAULT_TOOL_CAPS: dict[str, int] = {
    "enum_edits": 40,
    "brics_crossover": 10,
    "pick_dockstring_seeds": 8,
    "brics_replace": 12,
    "mmp_edits": 20,
    "scaffold_hop_retrieve": 8,
    "pose_filter": 1,  # enabled flag via n>0
    "rxn_explore": 10,
    "ga_mutate": 12,
    "selfies_mutate": 12,
    "aza_scan": 16,
    "halo_migrate": 16,
    "ring_contract": 16,
}


class ToolBudget(BaseModel):
    """One tool allocation for the next round."""

    model_config = ConfigDict(extra="forbid")

    name: ToolName
    n: int = Field(ge=0, default=0)
    enabled: bool = True
    args: dict[str, Any] = Field(default_factory=dict)

    @field_validator("n")
    @classmethod
    def non_neg(cls, value: int) -> int:
        return max(0, int(value))


class ToolCaps(BaseModel):
    """Hard caps from config (not the per-round schedule)."""

    model_config = ConfigDict(extra="forbid")

    max_proposals: int = DEFAULT_MAX_PROPOSALS
    max_tool_fraction: float = DEFAULT_MAX_TOOL_FRACTION
    per_tool_max: dict[str, int] = Field(default_factory=dict)
    enabled: dict[str, bool] = Field(default_factory=dict)
    # Legacy plateau-only overrides: if True, force n=0 when not plateau.
    plateau_only: dict[str, bool] = Field(default_factory=dict)
    on_plateau: bool = False

    def max_for(self, name: str) -> int:
        if self.enabled.get(name) is False:
            return 0
        raw = self.per_tool_max.get(name, DEFAULT_TOOL_CAPS.get(name, 0))
        return max(0, int(raw))


def tool_caps_from_settings(
    settings: dict[str, Any] | None,
    *,
    max_proposals: int | None = None,
    on_plateau: bool = False,
) -> ToolCaps:
    """Build caps from planner_settings / generator planner block."""
    s = settings or {}
    max_prop = int(
        max_proposals
        if max_proposals is not None
        else s.get("max_proposals", DEFAULT_MAX_PROPOSALS)
    )
    frac = float(s.get("max_tool_fraction", DEFAULT_MAX_TOOL_FRACTION))
    frac = max(0.0, min(1.0, frac))

    per: dict[str, int] = {}
    # Treat existing *_n keys as max (and default seed).
    key_map = {
        "enum_edits": ("enum_edits_n", "enum_edits_max"),
        "brics_crossover": ("crossover_n", "crossover_max"),
        "pick_dockstring_seeds": ("plateau_reseed_n", "reseed_max"),
        "brics_replace": ("brics_replace_n", "brics_replace_max"),
        "mmp_edits": ("mmp_edits_n", "mmp_edits_max"),
        "scaffold_hop_retrieve": ("scaffold_hop_n", "scaffold_hop_max"),
        "pose_filter": ("pose_filter_n", "pose_filter_max"),
        "rxn_explore": ("rxn_explore_n", "rxn_explore_max"),
        "ga_mutate": ("ga_mutate_n", "ga_mutate_max"),
        "selfies_mutate": ("selfies_mutate_n", "selfies_mutate_max"),
        "aza_scan": ("aza_scan_n", "aza_scan_max"),
        "halo_migrate": ("halo_migrate_n", "halo_migrate_max"),
        "ring_contract": ("ring_contract_n", "ring_contract_max"),
    }
    for name, keys in key_map.items():
        val = None
        for k in reversed(keys):  # prefer *_max over *_n
            if k in s and s[k] is not None:
                val = s[k]
                break
        if val is None:
            val = DEFAULT_TOOL_CAPS.get(name, 0)
        per[name] = max(0, int(val))

    enabled = {
        "enum_edits": bool(s.get("enum_edits_enabled", False)),
        "brics_crossover": bool(s.get("crossover_enabled", True)),
        "pick_dockstring_seeds": bool(s.get("plateau_reseed", True)),
        "brics_replace": bool(s.get("brics_replace_enabled", False)),
        "mmp_edits": bool(s.get("mmp_edits_enabled", False)),
        "scaffold_hop_retrieve": bool(s.get("scaffold_hop_enabled", False)),
        "pose_filter": bool(s.get("pose_filter_enabled", False)),
        "rxn_explore": bool(s.get("rxn_explore_enabled", False)),
        "ga_mutate": bool(s.get("ga_mutate_enabled", False)),
        "selfies_mutate": bool(s.get("selfies_mutate_enabled", False)),
        "aza_scan": bool(s.get("aza_scan_enabled", False)),
        "halo_migrate": bool(s.get("halo_migrate_enabled", False)),
        "ring_contract": bool(s.get("ring_contract_enabled", False)),
    }
    plateau_only = {
        "enum_edits": bool(s.get("enum_edits_on_plateau_only", False)),
        "brics_crossover": bool(s.get("crossover_on_plateau_only", True)),
        "pick_dockstring_seeds": True,  # reseed is plateau-gated historically
        "brics_replace": bool(s.get("brics_replace_on_plateau_only", False)),
        "mmp_edits": bool(s.get("mmp_edits_on_plateau_only", False)),
        "scaffold_hop_retrieve": bool(s.get("scaffold_hop_on_plateau_only", True)),
        "pose_filter": False,
        "rxn_explore": False,
        "ga_mutate": bool(s.get("ga_mutate_on_plateau_only", False)),
        # Default plateau-only: diversify/escape channel, not polish.
        "selfies_mutate": bool(s.get("selfies_mutate_on_plateau_only", True)),
        # Near-threshold polish tools: available every round when enabled.
        "aza_scan": bool(s.get("aza_scan_on_plateau_only", False)),
        "halo_migrate": bool(s.get("halo_migrate_on_plateau_only", False)),
        "ring_contract": bool(s.get("ring_contract_on_plateau_only", False)),
    }
    return ToolCaps(
        max_proposals=max_prop,
        max_tool_fraction=frac,
        per_tool_max=per,
        enabled=enabled,
        plateau_only=plateau_only,
        on_plateau=bool(on_plateau),
    )


def clamp_tool_budgets(
    budgets: list[ToolBudget] | None,
    caps: ToolCaps,
) -> list[ToolBudget]:
    """Clamp per-tool n, drop disabled, reserve designer fraction of max_proposals."""
    if not budgets:
        return []

    # Dedupe by name (last wins).
    by_name: dict[str, ToolBudget] = {}
    for b in budgets:
        if b.name not in ALL_TOOL_NAMES:
            continue
        by_name[b.name] = b

    clamped: list[ToolBudget] = []
    for name, b in by_name.items():
        if not b.enabled or caps.enabled.get(name) is False:
            clamped.append(
                ToolBudget(name=b.name, n=0, enabled=False, args=dict(b.args or {}))
            )
            continue
        n = int(b.n)
        if caps.plateau_only.get(name) and not caps.on_plateau:
            n = 0
        n = min(n, caps.max_for(name))
        n = max(0, n)
        clamped.append(
            ToolBudget(name=b.name, n=n, enabled=n > 0 or b.enabled, args=dict(b.args or {}))
        )

    # Generator reservation: sum(gen n) <= max_tool_fraction * max_proposals.
    max_gen = int(caps.max_proposals * caps.max_tool_fraction)
    gen_total = sum(b.n for b in clamped if b.name in GENERATOR_TOOLS)
    if gen_total > max_gen and gen_total > 0:
        # Scale down generators proportionally (pose_filter / reseed untouched).
        scale = max_gen / float(gen_total)
        scaled: list[ToolBudget] = []
        used = 0
        gens = [b for b in clamped if b.name in GENERATOR_TOOLS and b.n > 0]
        others = [b for b in clamped if b.name not in GENERATOR_TOOLS or b.n == 0]
        # Largest remainder so we hit max_gen exactly when possible.
        fracs: list[tuple[float, ToolBudget]] = []
        for b in gens:
            raw = b.n * scale
            base = int(raw)
            fracs.append((raw - base, b.model_copy(update={"n": base})))
        fracs.sort(key=lambda t: t[0], reverse=True)
        rem = max_gen - sum(b.n for _, b in fracs)
        out_gens: list[ToolBudget] = []
        for i, (_, b) in enumerate(fracs):
            add = 1 if i < rem else 0
            out_gens.append(b.model_copy(update={"n": b.n + add}))
            used += b.n + add
        clamped = others + out_gens

    # Stable order for merge/execution.
    order = [
        "enum_edits",
        "brics_crossover",
        "brics_replace",
        "mmp_edits",
        "scaffold_hop_retrieve",
        "rxn_explore",
        "ga_mutate",
        "selfies_mutate",
        "aza_scan",
        "halo_migrate",
        "ring_contract",
        "pick_dockstring_seeds",
        "pose_filter",
    ]
    rank = {n: i for i, n in enumerate(order)}
    clamped.sort(key=lambda b: rank.get(b.name, 99))
    return clamped


def _rsi(request: PlannerRequest) -> int:
    return int(getattr(request.digest, "rounds_since_improvement", 0) or 0)


def _stance_from_request_context(request: PlannerRequest) -> str:
    """Lightweight stance hint without full decide_strategy (avoids cycles)."""
    try:
        from strategy_planner.strategist import (
            near_threshold_campaign_from_request,
            campaign_stance_enabled,
            is_diverse_lineages_objective,
        )
    except Exception:
        return "balanced"

    if near_threshold_campaign_from_request(request):
        if campaign_stance_enabled(request):
            return "exploit_lineage"
        return "diversify"
    if not is_diverse_lineages_objective(request):
        return "balanced"
    summary = request.lineage_summary or {}
    n_le = int(summary.get("n_lineages_le_12_5") or 0)
    leader_frac = float(summary.get("leader_dock_fraction") or 0.0)
    if n_le < 3 or leader_frac >= 0.70:
        return "diversify"
    if _rsi(request) >= 10 and n_le >= 3:
        return "exploit_lineage"
    return "balanced"


def default_tool_budgets(
    request: PlannerRequest,
    caps: ToolCaps,
    *,
    stance: str | None = None,
) -> list[ToolBudget]:
    """Rules allocation seeded from config caps."""
    stance = stance or _stance_from_request_context(request)
    plateau = caps.on_plateau or is_plateau(request)
    # Refresh on_plateau for clamp.
    caps = caps.model_copy(update={"on_plateau": plateau})

    enum_max = caps.max_for("enum_edits")
    brics_max = caps.max_for("brics_crossover")
    reseed_max = caps.max_for("pick_dockstring_seeds")
    replace_max = caps.max_for("brics_replace")
    mmp_max = caps.max_for("mmp_edits")
    hop_max = caps.max_for("scaffold_hop_retrieve")
    pose_max = caps.max_for("pose_filter")
    rxn_max = caps.max_for("rxn_explore")
    ga_max = caps.max_for("ga_mutate")
    selfies_max = caps.max_for("selfies_mutate")
    aza_max = caps.max_for("aza_scan")
    halo_max = caps.max_for("halo_migrate")
    ring_max = caps.max_for("ring_contract")

    # Base seeds: use configured max as "full" allocation, scale by regime.
    if stance == "exploit_lineage":
        enum_n = enum_max
        brics_n = max(0, brics_max // 4) if plateau else 0
        reseed_n = 0
        # Keep a local fragment/rxn spray even while exploiting the cliff.
        replace_n = max(0, replace_max // 2) if replace_max else 0
        mmp_n = mmp_max if caps.enabled.get("mmp_edits") is not False and mmp_max else 0
        hop_n = 0
        rxn_n = max(0, rxn_max // 2) if rxn_max else 0
        ga_n = ga_max if ga_max else 0
        selfies_n = max(0, selfies_max // 3) if plateau and selfies_max else 0
        # Near-threshold polish: full aza/halo/ring spray while exploiting.
        aza_n = aza_max if aza_max else 0
        halo_n = halo_max if halo_max else 0
        ring_n = ring_max if ring_max else 0
        prefer_diverse = False
    elif stance == "diversify":
        enum_n = max(0, enum_max // 3)
        brics_n = brics_max if plateau or not caps.plateau_only.get("brics_crossover") else 0
        reseed_n = reseed_max if plateau else 0
        replace_n = replace_max if caps.enabled.get("brics_replace") is not False and replace_max else 0
        mmp_n = (mmp_max // 2) if caps.enabled.get("mmp_edits") is not False and mmp_max else 0
        hop_n = hop_max if caps.enabled.get("scaffold_hop_retrieve") is not False and hop_max else 0
        rxn_n = rxn_max if caps.enabled.get("rxn_explore") is not False and rxn_max else 0
        ga_n = 0
        selfies_n = selfies_max if selfies_max else 0
        aza_n = max(0, aza_max // 2) if aza_max else 0
        halo_n = max(0, halo_max // 2) if halo_max else 0
        ring_n = max(0, ring_max // 2) if ring_max else 0
        prefer_diverse = True
    else:
        # balanced / early / improving
        early = int(getattr(request, "round_index", 0) or 0) <= 3
        if plateau:
            enum_n = max(enum_max // 2, min(enum_max, 20)) if enum_max else 0
            brics_n = brics_max
            reseed_n = reseed_max
        elif early:
            enum_n = max(0, enum_max // 2)
            brics_n = 0 if caps.plateau_only.get("brics_crossover") else max(0, brics_max // 2)
            reseed_n = 0
        else:
            enum_n = max(0, (enum_max * 2) // 3)
            brics_n = 0 if caps.plateau_only.get("brics_crossover") else max(0, brics_max // 3)
            reseed_n = 0
        replace_n = (
            (replace_max // 2)
            if caps.enabled.get("brics_replace") is not False and replace_max and plateau
            else 0
        )
        mmp_n = (mmp_max // 2) if caps.enabled.get("mmp_edits") is not False and mmp_max else 0
        hop_n = (
            hop_max
            if caps.enabled.get("scaffold_hop_retrieve") is not False and hop_max and plateau
            else 0
        )
        rxn_n = (rxn_max // 2) if caps.enabled.get("rxn_explore") is not False and rxn_max else 0
        ga_n = (ga_max // 3) if caps.enabled.get("ga_mutate") is not False and ga_max else 0
        selfies_n = (
            selfies_max
            if caps.enabled.get("selfies_mutate") is not False and selfies_max and plateau
            else 0
        )
        aza_n = (aza_max // 2) if aza_max else 0
        halo_n = (halo_max // 2) if halo_max else 0
        ring_n = (ring_max // 2) if ring_max else 0
        prefer_diverse = False

    # f2_qed_pen: on high RSI, spend the full crossover budget so high-QED×OK-QED
    # bridges keep exploring while the leader is stuck.
    try:
        from strategy_planner.rules import is_qed_pen_objective

        rsi = _rsi(request)
        if (
            is_qed_pen_objective(request)
            and rsi >= 8
            and caps.enabled.get("brics_crossover") is not False
            and brics_max > 0
        ):
            brics_n = max(brics_n, brics_max)
    except Exception:
        pass

    # Optional tools stay off unless explicitly enabled in settings.
    if caps.enabled.get("brics_replace") is not True:
        replace_n = 0
    if caps.enabled.get("mmp_edits") is not True:
        mmp_n = 0
    if caps.enabled.get("scaffold_hop_retrieve") is not True:
        hop_n = 0
    if caps.enabled.get("rxn_explore") is not True:
        rxn_n = 0
    if caps.enabled.get("ga_mutate") is not True:
        ga_n = 0
    if caps.enabled.get("selfies_mutate") is not True:
        selfies_n = 0
    if caps.enabled.get("aza_scan") is not True:
        aza_n = 0
    if caps.enabled.get("halo_migrate") is not True:
        halo_n = 0
    if caps.enabled.get("ring_contract") is not True:
        ring_n = 0
    pose_n = 1 if caps.enabled.get("pose_filter") is True and pose_max > 0 else 0

    budgets = [
        ToolBudget(
            name="enum_edits",
            n=enum_n,
            enabled=enum_n > 0,
            args={
                "prefer_diverse_parents": prefer_diverse,
                "shrink_enabled": True,
                "grow_enabled": True,
            },
        ),
        ToolBudget(
            name="brics_crossover",
            n=brics_n,
            enabled=brics_n > 0,
            args={"parent_pool": "elites+niches"},
        ),
        ToolBudget(
            name="pick_dockstring_seeds",
            n=reseed_n,
            enabled=reseed_n > 0,
            args={},
        ),
        ToolBudget(
            name="brics_replace",
            n=replace_n,
            enabled=replace_n > 0,
            args={},
        ),
        ToolBudget(
            name="mmp_edits",
            n=mmp_n,
            enabled=mmp_n > 0,
            args={},
        ),
        ToolBudget(
            name="scaffold_hop_retrieve",
            n=hop_n,
            enabled=hop_n > 0,
            args={"max_similarity_to_leader": 0.30},
        ),
        ToolBudget(
            name="rxn_explore",
            n=rxn_n,
            enabled=rxn_n > 0,
            args={},
        ),
        ToolBudget(
            name="ga_mutate",
            n=ga_n,
            enabled=ga_n > 0,
            args={},
        ),
        ToolBudget(
            name="selfies_mutate",
            n=selfies_n,
            enabled=selfies_n > 0,
            args={"max_edits": 2, "require_charge0": True},
        ),
        ToolBudget(
            name="aza_scan",
            n=aza_n,
            enabled=aza_n > 0,
            args={},
        ),
        ToolBudget(
            name="halo_migrate",
            n=halo_n,
            enabled=halo_n > 0,
            args={"migrate_f": True, "migrate_cl": True},
        ),
        ToolBudget(
            name="ring_contract",
            n=ring_n,
            enabled=ring_n > 0,
            args={"paired_swap": True},
        ),
        ToolBudget(
            name="pose_filter",
            n=pose_n,
            enabled=pose_n > 0,
            args={"min_ifp_similarity": 0.35},
        ),
    ]
    return clamp_tool_budgets(budgets, caps)


def merge_tool_budget_overlay(
    base: list[ToolBudget],
    overlay: list[ToolBudget] | list[dict[str, Any]] | None,
    caps: ToolCaps,
) -> list[ToolBudget]:
    """Soft-LLM / inbox overlay: patch by name, then clamp."""
    if not overlay:
        return clamp_tool_budgets(base, caps)
    by_name = {b.name: b for b in base}
    for raw in overlay:
        try:
            b = raw if isinstance(raw, ToolBudget) else ToolBudget.model_validate(raw)
        except Exception:
            continue
        if b.name not in ALL_TOOL_NAMES:
            continue
        prev = by_name.get(b.name)
        args = dict(prev.args if prev else {})
        args.update(b.args or {})
        by_name[b.name] = ToolBudget(
            name=b.name,
            n=b.n if b.n is not None else (prev.n if prev else 0),
            enabled=b.enabled,
            args=args,
        )
    return clamp_tool_budgets(list(by_name.values()), caps)


def budgets_by_name(budgets: list[ToolBudget] | None) -> dict[str, ToolBudget]:
    return {b.name: b for b in (budgets or [])}


def planned_n(budgets: list[ToolBudget] | None, name: str) -> int:
    b = budgets_by_name(budgets).get(name)
    if b is None or not b.enabled:
        return 0
    return int(b.n)
