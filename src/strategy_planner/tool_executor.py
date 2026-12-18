"""Execute planner tool_budgets → artifacts for controller merge.

Independent generators run in parallel; pose_filter is recorded post-merge.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable

from strategy_planner.tool_plan import ToolBudget, budgets_by_name, planned_n

# Stable merge order for parallel generator results.
_GENERATOR_ORDER = [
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
]


@dataclass
class ToolExecutionResult:
    artifacts: dict[str, dict] = field(default_factory=dict)
    # Ordered generator children for merge: (tool_name, child_dict)
    children: list[tuple[str, dict]] = field(default_factory=list)
    pose_filter: dict | None = None
    tool_calls: list[dict] = field(default_factory=list)


@dataclass
class _ToolJobResult:
    name: str
    artifact: dict
    children: list[tuple[str, dict]] = field(default_factory=list)
    tool_call: dict = field(default_factory=dict)


def _child_dict(tool: str, child: Any) -> dict:
    if hasattr(child, "model_dump"):
        data = child.model_dump(mode="json")
    elif isinstance(child, dict):
        data = dict(child)
    else:
        data = {"smiles": str(child)}
    data.setdefault("source", tool)
    return data


def _failed(name: str, exc: BaseException) -> _ToolJobResult:
    art = {
        "tool": name,
        "status": "failed",
        "error_type": type(exc).__name__,
        "arguments": {},
        "children": [],
    }
    return _ToolJobResult(
        name=name,
        artifact=art,
        children=[],
        tool_call={
            "name": name,
            "status": "failed",
            "error_type": type(exc).__name__,
            "n": 0,
            "arguments": {},
        },
    )


def _ok_from_picks(name: str, art: dict, n_cap: int) -> _ToolJobResult:
    children: list[tuple[str, dict]] = []
    for c in (art.get("children") or [])[:n_cap]:
        if isinstance(c, dict):
            children.append((name, c))
    return _ToolJobResult(
        name=name,
        artifact=art,
        children=children,
        tool_call={
            "name": name,
            "status": art.get("status"),
            "n": len(art.get("children") or []),
            "arguments": art.get("arguments"),
        },
    )


def _qed_of_smiles(smiles: str) -> float | None:
    try:
        from rdkit import Chem
        from rdkit.Chem import QED
    except Exception:
        return None
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    try:
        return float(QED.qed(mol))
    except Exception:
        return None


def _filter_parents_by_qed(
    parent_smiles: list[str],
    *,
    floor: float | None,
    ceil: float | None,
) -> list[str]:
    kept: list[str] = []
    for smi in parent_smiles:
        if not isinstance(smi, str) or not smi.strip():
            continue
        qed = _qed_of_smiles(smi)
        if qed is None:
            continue
        if floor is not None and qed < floor:
            continue
        if ceil is not None and qed > ceil:
            continue
        kept.append(smi)
    return kept


def _parents_in_qed_band(
    parent_smiles: list[str],
    settings: dict[str, Any],
) -> list[str]:
    """Optionally restrict local-tool parents to a QED band (high-QED bridge).

    When ``tool_parent_qed_floor`` / ``tool_parent_qed_ceil`` are unset, return
    parents unchanged. If the configured band is empty, deliberately broaden
    (widen by 0.05 up to three times, then drop the ceiling, then the floor)
    and report the empty band — never silently revert to every parent.
    """
    floor_raw = settings.get("tool_parent_qed_floor")
    ceil_raw = settings.get("tool_parent_qed_ceil")
    if floor_raw is None and ceil_raw is None:
        return list(parent_smiles)
    try:
        floor = float(floor_raw) if floor_raw is not None else None
    except (TypeError, ValueError):
        floor = None
    try:
        ceil = float(ceil_raw) if ceil_raw is not None else None
    except (TypeError, ValueError):
        ceil = None

    kept = _filter_parents_by_qed(parent_smiles, floor=floor, ceil=ceil)
    if kept:
        return kept

    def _status(used_floor, used_ceil, action, n_parents):
        settings["_tool_parent_qed_band_status"] = {
            "empty_configured_band": True,
            "configured_floor": floor,
            "configured_ceil": ceil,
            "used_floor": used_floor,
            "used_ceil": used_ceil,
            "n_parents": n_parents,
            "action": action,
        }

    # Empty band: broaden deliberately instead of fail-open bypass.
    for step in range(1, 4):
        trial_floor = (
            max(0.0, floor - 0.05 * step) if floor is not None else None
        )
        trial_ceil = (
            min(1.0, ceil + 0.05 * step) if ceil is not None else None
        )
        kept = _filter_parents_by_qed(
            parent_smiles, floor=trial_floor, ceil=trial_ceil
        )
        if kept:
            _status(trial_floor, trial_ceil, "broadened", len(kept))
            return kept

    # Drop ceiling, then floor. Only as a last resort return unfiltered parents
    # (and still report that the configured band was empty).
    for trial_floor, trial_ceil, action in (
        (floor, None, "drop_ceil"),
        (None, ceil, "drop_floor"),
        (None, None, "unbanded_after_empty"),
    ):
        kept = _filter_parents_by_qed(
            parent_smiles, floor=trial_floor, ceil=trial_ceil
        )
        if kept:
            _status(trial_floor, trial_ceil, action, len(kept))
            return kept
        if action == "unbanded_after_empty":
            _status(None, None, action, len(parent_smiles))
            return list(parent_smiles)
    _status(None, None, "unbanded_after_empty", len(parent_smiles))
    return list(parent_smiles)


def _murcko_of(smiles: str) -> str:
    try:
        from docking_selection.fingerprints import Fingerprinter

        return Fingerprinter().scaffold(smiles, generic=True) or smiles
    except Exception:
        return smiles


def _decayed_minimize_score(
    objective: float,
    rsi_weight: float,
    *,
    stale_penalty: float,
) -> float:
    """Raise (worsen) minimize-score for stale lineages; weight=1 → unchanged.

    Newer lineages (high ``rsi_weight``) keep their raw objective; stagnant
    ones need a substantially better dock/f to stay on the Pareto front.
    """
    w = max(0.0, min(1.0, float(rsi_weight)))
    return float(objective) + float(stale_penalty) * (1.0 - w)


def _parents_pareto_rsi_gate(
    parent_smiles: list[str],
    settings: dict[str, Any],
    *,
    scores: dict[str, float] | None = None,
    murcko_rsi: dict[str, int] | None = None,
    murcko_stats: dict[str, dict[str, int]] | None = None,
    sticky: list[str] | None = None,
) -> list[str]:
    """Pareto front on (decayed f/raw, QED); sticky near-hits always kept.

    Decayed objective = objective + stale_penalty*(1 - decay_weight), where
    decay_weight = RSI_weight × effort_weight (docks/uniques). Fresher and
    under-sampled Murckos dominate. Sticky parents are force-kept.
    """
    from strategy_planner.incubate_parents import (
        DEFAULT_DOCK_HALF_LIFE,
        DEFAULT_DOCK_HARD_CAP,
        DEFAULT_QED_PEN_WEIGHT,
        DEFAULT_RSI_HALF_LIFE,
        DEFAULT_RSI_HARD_PATIENCE,
        lineage_decay_weight,
    )
    from strategy_planner.pareto_parents import _pareto_front, _raw_from_objective

    score_map = dict(scores or {})
    stats_map: dict[str, dict[str, int]] = {
        k: dict(v) for k, v in (murcko_stats or {}).items()
    }
    # Backward compat: plain RSI map → stats with zero effort.
    for murcko, rsi in (murcko_rsi or {}).items():
        if murcko not in stats_map:
            stats_map[murcko] = {"rsi": int(rsi), "n_effort": 0}
    sticky_list = [s for s in (sticky or []) if isinstance(s, str) and s.strip()]
    sticky_set = set(sticky_list)

    try:
        half_life = float(
            settings.get("lineage_rsi_half_life") or DEFAULT_RSI_HALF_LIFE
        )
    except (TypeError, ValueError):
        half_life = DEFAULT_RSI_HALF_LIFE
    try:
        hard_patience = int(
            settings.get("lineage_rsi_hard_patience") or DEFAULT_RSI_HARD_PATIENCE
        )
    except (TypeError, ValueError):
        hard_patience = DEFAULT_RSI_HARD_PATIENCE
    dock_hl_raw = settings.get("lineage_dock_half_life", DEFAULT_DOCK_HALF_LIFE)
    try:
        dock_half_life = (
            float(dock_hl_raw) if dock_hl_raw is not None else None
        )
    except (TypeError, ValueError):
        dock_half_life = DEFAULT_DOCK_HALF_LIFE
    try:
        dock_hard_cap = int(
            settings.get("lineage_dock_hard_cap") or DEFAULT_DOCK_HARD_CAP
        )
    except (TypeError, ValueError):
        dock_hard_cap = DEFAULT_DOCK_HARD_CAP
    try:
        stale_penalty = float(settings.get("tool_parent_stale_penalty", 2.0))
    except (TypeError, ValueError):
        stale_penalty = 2.0
    try:
        max_parents = int(settings.get("tool_parent_pareto_max", 12))
    except (TypeError, ValueError):
        max_parents = 12
    max_parents = max(1, max_parents)
    try:
        weight = float(settings.get("qed_pen_weight", DEFAULT_QED_PEN_WEIGHT))
    except (TypeError, ValueError):
        weight = DEFAULT_QED_PEN_WEIGHT
    # Soft anti-grease floor only (no hard QED ceiling in this gate).
    qed_floor_raw = settings.get("tool_parent_qed_floor")
    try:
        qed_floor = float(qed_floor_raw) if qed_floor_raw is not None else None
    except (TypeError, ValueError):
        qed_floor = None

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for smi in parent_smiles:
        if not isinstance(smi, str) or not smi.strip() or smi in seen:
            continue
        seen.add(smi)
        obj = score_map.get(smi)
        if obj is None:
            continue
        try:
            objective = float(obj)
        except (TypeError, ValueError):
            continue
        qed = _qed_of_smiles(smi)
        if qed is None:
            continue
        if qed_floor is not None and qed < qed_floor and smi not in sticky_set:
            continue
        murcko = _murcko_of(smi)
        stats = stats_map.get(murcko) or {}
        rsi = int(stats.get("rsi") or 0)
        n_effort = int(stats.get("n_effort") or 0)
        # Sticky → full weight (prioritize near-hits regardless of spray count).
        if smi in sticky_set:
            w = 1.0
        else:
            w = lineage_decay_weight(
                rsi,
                n_effort,
                rsi_half_life=half_life,
                rsi_hard_patience=hard_patience,
                dock_half_life=dock_half_life,
                dock_hard_cap=dock_hard_cap,
            )
        if w <= 0.0 and smi not in sticky_set:
            continue
        raw = _raw_from_objective(objective, qed, weight=weight)
        decayed_obj = _decayed_minimize_score(
            objective, w, stale_penalty=stale_penalty
        )
        decayed_raw = _decayed_minimize_score(raw, w, stale_penalty=stale_penalty)
        rows.append(
            {
                "smiles": smi,
                "objective": objective,
                "raw_f2": decayed_raw,  # _pareto_front minimizes raw_f2
                "qed": float(qed),
                "decayed_obj": decayed_obj,
                "rsi_weight": w,
                "rsi": rsi,
                "n_effort": n_effort,
                "seed_id": smi,
            }
        )

    front = _pareto_front(rows) if rows else []
    # Prefer higher decay weight (fresher / under-sampled), then stronger f.
    front.sort(
        key=lambda r: (
            -float(r["rsi_weight"]),
            float(r["decayed_obj"]),
            float(r["raw_f2"]),
            -float(r["qed"]),
            str(r["smiles"]),
        )
    )
    chosen: list[str] = []
    used: set[str] = set()
    parent_set = {s for s in parent_smiles if isinstance(s, str)}
    for smi in sticky_list:
        if smi in used:
            continue
        # Sticky near-hits always kept (even if off Pareto / missing score).
        if smi in parent_set or smi in score_map:
            chosen.append(smi)
            used.add(smi)
    for row in front:
        if len(chosen) >= max_parents:
            break
        smi = row["smiles"]
        if smi in used:
            continue
        chosen.append(smi)
        used.add(smi)

    settings["_tool_parent_pareto_rsi_status"] = {
        "n_candidates": len(rows),
        "n_front": len(front),
        "n_chosen": len(chosen),
        "n_sticky": len([s for s in sticky_list if s in used]),
        "half_life": half_life,
        "dock_half_life": dock_half_life,
        "dock_hard_cap": dock_hard_cap,
        "stale_penalty": stale_penalty,
        "max_parents": max_parents,
    }
    if chosen:
        return chosen
    # Fail soft: return sticky then original parents (capped).
    fallback = list(dict.fromkeys(sticky_list + list(parent_smiles)))[:max_parents]
    settings["_tool_parent_pareto_rsi_status"]["action"] = "fallback_ungated"
    return fallback


def _select_tool_parents(
    parent_smiles: list[str],
    settings: dict[str, Any],
    *,
    scores: dict[str, float] | None = None,
    murcko_rsi: dict[str, int] | None = None,
    murcko_stats: dict[str, dict[str, int]] | None = None,
    sticky: list[str] | None = None,
) -> list[str]:
    """Dispatch parent gate: ``pareto_rsi`` (default when configured) or QED band."""
    gate = str(settings.get("tool_parent_gate") or "").strip().lower()
    if not gate:
        # Auto: RSI half-life configured → Pareto+decay; else legacy QED band.
        if settings.get("lineage_rsi_half_life") is not None:
            gate = "pareto_rsi"
        elif (
            settings.get("tool_parent_qed_floor") is not None
            or settings.get("tool_parent_qed_ceil") is not None
        ):
            gate = "qed_band"
        else:
            return list(parent_smiles)
    if gate in {"pareto", "pareto_rsi", "pareto_decay"}:
        return _parents_pareto_rsi_gate(
            parent_smiles,
            settings,
            scores=scores,
            murcko_rsi=murcko_rsi,
            murcko_stats=murcko_stats,
            sticky=sticky,
        )
    if gate in {"qed_band", "qed"}:
        return _parents_in_qed_band(parent_smiles, settings)
    if gate in {"off", "none", "all"}:
        return list(parent_smiles)
    return _parents_in_qed_band(parent_smiles, settings)


def _run_enum_edits(ctx: dict) -> _ToolJobResult:
    name = "enum_edits"
    n = ctx["n_enum"]
    try:
        from strategy_planner.diverse_parents import (
            diverse_enum_parents,
            leader_smiles_from_elites,
        )
        from strategy_planner.enum_edits import enum_edits

        by = ctx["by"]
        args = dict((by.get(name).args if by.get(name) else {}) or {})
        measured_focus = [
            p for p in (args.get("underlimit_measured_focus") or args.get("qed_plateau_measured_focus") or [])
            if isinstance(p, str) and p.strip()
        ][:3]
        # Merge MCTS/tool-budget prefer_parents (previously ignored at runtime).
        focus_parents = [
            p for p in (args.get("focus_parents") or []) if isinstance(p, str) and p.strip()
        ][:2]
        budget_prefer = [
            p
            for p in list(args.get("prefer_parents") or [])
            if isinstance(p, str) and p.strip()
        ]
        prefer = list(
            dict.fromkeys(
                budget_prefer + list(ctx["prefer_parents"] or []) + ctx["chain"]
            )
        )
        elites = ctx["elites"]
        scores = ctx["scores"]
        # Prefer explicit live-dock archive champion; never let ChemProp chain
        # scores (~−10) steal the quota from a docked run-best (~−9.x).
        # High-RSI ban: skip champion forcing so hops/escape parents win.
        ban_champ = bool(ctx.get("ban_champion_parents"))
        champion = ctx.get("champion_smiles")
        if not ban_champ and (
            not isinstance(champion, str) or not champion.strip()
        ):
            champion = leader_smiles_from_elites(elites, scores)
        if ban_champ:
            champion = None
        family = [
            s
            for s in list(ctx.get("champion_family_smiles") or [])
            if isinstance(s, str) and s.strip() and s != champion
        ]
        if ban_champ:
            family = []
        champ_parents = list(
            dict.fromkeys(([champion] if champion else []) + family)
        )
        if args.get("prefer_diverse_parents"):
            # Diverse parents still exclude the live leader Murcko.
            leader = champion or leader_smiles_from_elites(elites, scores)
            diverse = diverse_enum_parents(
                elite_smiles=elites,
                elite_scores=scores,
                leader_smiles=leader,
            )
            prefer = list(dict.fromkeys(diverse + prefer))
        # Run-best + peak-family first in prefer + sticky so peak SAR cannot starve.
        if champ_parents:
            prefer = list(dict.fromkeys(champ_parents + prefer))
        settings = ctx["settings"]
        sticky = list(
            dict.fromkeys(
                list(champ_parents)
                + list(ctx.get("sticky_parents") or [])
                + list(prefer)
            )
        )
        enum_parents = _select_tool_parents(
            list(dict.fromkeys(champ_parents + elites + ctx["seeds"])),
            settings,
            scores=scores,
            murcko_stats=ctx.get("murcko_stats"),
            sticky=sticky,
        )
        for smi in reversed(champ_parents):
            if smi not in enum_parents:
                enum_parents = [smi] + list(enum_parents)
        if ban_champ:
            leader_ban = leader_smiles_from_elites(elites, scores)
            enum_parents = _drop_banned_champ_parents(
                enum_parents, champ=leader_ban, champ_family=None
            )
            prefer = _drop_banned_champ_parents(
                prefer, champ=leader_ban, champ_family=None
            )
            sticky = _drop_banned_champ_parents(
                sticky, champ=leader_ban, champ_family=None
            )
            focus_parents = _drop_banned_champ_parents(
                focus_parents, champ=leader_ban, champ_family=None
            )
        if measured_focus:
            focus_parents = measured_focus
        prefer_banded = (
            _select_tool_parents(
                list(prefer),
                settings,
                scores=scores,
                murcko_stats=ctx.get("murcko_stats"),
                sticky=prefer,
            )
            if prefer
            else []
        )
        for smi in reversed(champ_parents):
            if smi not in prefer_banded:
                prefer_banded = [smi] + list(prefer_banded)
        try:
            champ_slots = int(
                settings.get("enum_champion_grow_slots", max(4, n // 4))
            )
        except (TypeError, ValueError):
            champ_slots = max(4, n // 4)
        champ_slots = max(0, champ_slots)
        if ban_champ:
            champ_slots = 0
            champ_parents = []
        enum_result = enum_edits(
            elite_smiles=enum_parents,
            niche_smiles=ctx["niche"],
            elite_scores=scores or None,
            n_children=n,
            max_mw=ctx["max_mw"],
            max_ha=ctx["max_ha"],
            max_rot=ctx["max_rot"],
            max_depth=int(settings.get("enum_edits_max_depth", 3)),
            shrink_enabled=bool(
                args.get("shrink_enabled", settings.get("enum_shrink_enabled", True))
            ),
            grow_enabled=bool(
                args.get("grow_enabled", settings.get("enum_grow_enabled", True))
            ),
            prefer_parents=prefer_banded or None,
            focus_parents=focus_parents,
            focus_distinct_edits=2 if measured_focus else 1,
            exclude_smiles=ctx["exclude"] or None,
            champion_parents=champ_parents or None,
            champion_grow_slots=champ_slots if champ_parents else 0,
        )
        return _ok_from_picks(name, enum_result.model_dump(mode="json"), n)
    except Exception as exc:
        return _failed(name, exc)


def _run_brics_crossover(ctx: dict) -> _ToolJobResult:
    name = "brics_crossover"
    n = ctx["n_brics"]
    try:
        from strategy_planner.crossover import brics_crossover

        settings = ctx.get("settings") or {}
        bridge = bool(settings.get("crossover_qed_bridge", False))
        if not bridge and str(settings.get("display_score") or "") == "f2_qed_pen":
            bridge = True
        crossover = brics_crossover(
            elite_smiles=list(ctx.get("gated_elites") or ctx["elites"]),
            niche_smiles=ctx["niche"],
            shortlist_smiles=list(ctx["shortlist_smiles"] or []),
            cluster_by_smiles=ctx["cluster_by_smiles"] or None,
            n_children=n,
            mw_band=ctx["mw_band"],
            prefer_qed_f2_bridge=bridge,
            qed_bridge_floor=float(
                settings.get("qed_niche_floor", settings.get("qed_bridge_floor", 0.70))
            ),
            qed_partner_floor=float(settings.get("qed_partner_floor", 0.35)),
        )
        return _ok_from_picks(name, crossover.model_dump(mode="json"), n)
    except Exception as exc:
        return _failed(name, exc)


def _run_brics_replace(ctx: dict) -> _ToolJobResult:
    name = "brics_replace"
    n = ctx["n_rep"]
    try:
        from strategy_planner.brics_replace import brics_replace

        parents = list(ctx.get("gated_elites") or ctx["elites"])
        picks = brics_replace(
            parent_smiles=parents,
            fragment_donors=list(parents) + ctx["niche"],
            n_children=n,
            mw_band=ctx["mw_band"],
        )
        return _ok_from_picks(name, picks.model_dump(mode="json"), n)
    except Exception as exc:
        return _failed(name, exc)


def _run_mmp_edits(ctx: dict) -> _ToolJobResult:
    name = "mmp_edits"
    n = ctx["n_mmp"]
    try:
        from strategy_planner.mmp_edits import mmp_edits

        parents = _champion_first_parents(
            ctx, list(ctx.get("gated_elites") or ctx["elites"])
        )
        picks = mmp_edits(
            parent_smiles=parents,
            n_children=n,
            max_mw=ctx["max_mw"],
            max_ha=ctx["max_ha"],
            max_rot=ctx["max_rot"],
            exclude_smiles=ctx["exclude"],
        )
        return _ok_from_picks(name, picks.model_dump(mode="json"), n)
    except Exception as exc:
        return _failed(name, exc)


def _run_scaffold_hop(ctx: dict) -> _ToolJobResult:
    name = "scaffold_hop_retrieve"
    n = ctx["n_hop"]
    try:
        from strategy_planner.scaffold_hop import scaffold_hop_retrieve

        by = ctx["by"]
        settings = ctx["settings"]
        args = dict((by.get(name).args if by.get(name) else {}) or {})
        leaders = list(ctx.get("gated_elites") or ctx["elites"])
        picks = scaffold_hop_retrieve(
            run_dir=ctx["run_dir"],
            dataset_path=settings.get("dockstring_dataset_path"),
            target=ctx["target"],
            leader_smiles=leaders[:3],
            exclude_smiles=list(ctx["exclude"]) + list(ctx["elites"]),
            n_children=n,
            max_similarity=float(args.get("max_similarity_to_leader", 0.30)),
            round_index=ctx["round_index"],
            basin_index_path=settings.get("basin_index_path"),
            cluster_split_path=settings.get("cluster_split_path"),
            rejection_reason=ctx["scaffold_hop_rejection_reason"],
        )
        return _ok_from_picks(name, picks.model_dump(mode="json"), n)
    except Exception as exc:
        return _failed(name, exc)


def _run_rxn_explore(ctx: dict) -> _ToolJobResult:
    name = "rxn_explore"
    n = ctx["n_rxn"]
    try:
        from strategy_planner.rxn_explore import rxn_explore

        parents = list(ctx.get("gated_elites") or ctx["elites"])
        if ctx.get("ban_champion_parents"):
            from strategy_planner.diverse_parents import leader_smiles_from_elites

            leader = ctx.get("champion_smiles") or leader_smiles_from_elites(
                ctx.get("elites") or [], ctx.get("scores") or {}
            )
            parents = _drop_banned_champ_parents(
                parents,
                champ=leader if isinstance(leader, str) else None,
                champ_family=list(ctx.get("champion_family_smiles") or []),
            )
            if not parents:
                parents = list(ctx.get("gated_elites") or ctx["elites"])
                parents = _drop_banned_champ_parents(
                    parents,
                    champ=leader if isinstance(leader, str) else None,
                    champ_family=None,
                )
        picks = rxn_explore(
            parent_smiles=parents,
            n_children=n,
            max_mw=ctx["max_mw"],
            max_ha=ctx["max_ha"],
            exclude_smiles=ctx["exclude"],
        )
        return _ok_from_picks(name, picks.model_dump(mode="json"), n)
    except Exception as exc:
        return _failed(name, exc)


def _run_ga_mutate(ctx: dict) -> _ToolJobResult:
    name = "ga_mutate"
    n = ctx["n_ga"]
    try:
        from strategy_planner.ga_mutate import ga_mutate

        parents = list(ctx.get("gated_elites") or ctx["elites"])
        picks = ga_mutate(
            parent_smiles=parents,
            n_children=n,
            max_mw=ctx["max_mw"],
            max_ha=ctx["max_ha"],
            max_rot=ctx["max_rot"],
            exclude_smiles=ctx["exclude"],
        )
        return _ok_from_picks(name, picks.model_dump(mode="json"), n)
    except Exception as exc:
        return _failed(name, exc)


def _run_selfies_mutate(ctx: dict) -> _ToolJobResult:
    name = "selfies_mutate"
    n = ctx["n_selfies"]
    try:
        from strategy_planner.selfies_mutate import selfies_mutate

        by = ctx["by"]
        args = dict((by.get(name).args if by.get(name) else {}) or {})
        parents = list(ctx.get("gated_elites") or ctx["elites"])
        picks = selfies_mutate(
            parent_smiles=parents,
            n_children=n,
            max_mw=ctx["max_mw"],
            max_ha=ctx["max_ha"],
            max_rot=ctx["max_rot"],
            max_edits=int(args.get("max_edits", 2)),
            require_charge0=bool(args.get("require_charge0", True)),
            exclude_smiles=ctx["exclude"],
            seed=int(args["seed"]) if args.get("seed") is not None else None,
        )
        return _ok_from_picks(name, picks.model_dump(mode="json"), n)
    except Exception as exc:
        return _failed(name, exc)


def _champion_first_parents(ctx: dict, parents: list[str]) -> list[str]:
    """Put archive champion (+ family) first so aza/halo/MMP deepen peak SAR."""
    if ctx.get("ban_champion_parents"):
        return list(dict.fromkeys(list(parents or [])))
    head: list[str] = []
    champ = ctx.get("champion_smiles")
    if isinstance(champ, str) and champ.strip():
        head.append(champ.strip())
    for smi in list(ctx.get("champion_family_smiles") or []):
        if isinstance(smi, str) and smi.strip() and smi.strip() not in head:
            head.append(smi.strip())
    return list(dict.fromkeys(head + list(parents or [])))


def _drop_banned_champ_parents(
    parents: list[str] | None,
    *,
    champ: str | None,
    champ_family: list[str] | None = None,
) -> list[str]:
    """Remove champion / family SMILES and same Bemis–Murcko parents."""
    try:
        from strategy_planner.parent_board import strip_banned_scaffold_parents

        ban_keys: set[str] = set()
        for smi in list(champ_family or []):
            if isinstance(smi, str) and smi.strip():
                ban_keys.add(smi.strip())
        kept, _ = strip_banned_scaffold_parents(
            parents,
            ban_keys=ban_keys or None,
            champ_smiles=champ if isinstance(champ, str) else None,
        )
        return kept
    except Exception:
        banned = set()
        if isinstance(champ, str) and champ.strip():
            banned.add(champ.strip())
        for smi in champ_family or []:
            if isinstance(smi, str) and smi.strip():
                banned.add(smi.strip())
        return [
            p.strip()
            for p in (parents or [])
            if isinstance(p, str) and p.strip() and p.strip() not in banned
        ]


def _run_aza_scan(ctx: dict) -> _ToolJobResult:
    name = "aza_scan"
    n = ctx["n_aza"]
    try:
        from strategy_planner.aza_scan import aza_scan

        parents = _champion_first_parents(
            ctx, list(ctx.get("gated_elites") or ctx["elites"])
        )
        picks = aza_scan(
            parent_smiles=parents,
            n_children=n,
            max_mw=ctx["max_mw"],
            max_ha=ctx["max_ha"],
            max_rot=ctx["max_rot"],
            exclude_smiles=ctx["exclude"],
        )
        return _ok_from_picks(name, picks.model_dump(mode="json"), n)
    except Exception as exc:
        return _failed(name, exc)


def _run_halo_migrate(ctx: dict) -> _ToolJobResult:
    name = "halo_migrate"
    n = ctx["n_halo"]
    try:
        from strategy_planner.halo_migrate import halo_migrate

        by = ctx["by"]
        args = dict((by.get(name).args if by.get(name) else {}) or {})
        parents = _champion_first_parents(
            ctx, list(ctx.get("gated_elites") or ctx["elites"])
        )
        picks = halo_migrate(
            parent_smiles=parents,
            n_children=n,
            max_mw=ctx["max_mw"],
            max_ha=ctx["max_ha"],
            max_rot=ctx["max_rot"],
            migrate_f=bool(args.get("migrate_f", True)),
            migrate_cl=bool(args.get("migrate_cl", True)),
            exclude_smiles=ctx["exclude"],
        )
        return _ok_from_picks(name, picks.model_dump(mode="json"), n)
    except Exception as exc:
        return _failed(name, exc)


def _run_ring_contract(ctx: dict) -> _ToolJobResult:
    name = "ring_contract"
    n = ctx["n_ring"]
    try:
        from strategy_planner.ring_contract import ring_contract

        by = ctx["by"]
        args = dict((by.get(name).args if by.get(name) else {}) or {})
        picks = ring_contract(
            parent_smiles=_champion_first_parents(ctx, list(ctx["elites"])),
            n_children=n,
            max_mw=ctx["max_mw"],
            max_ha=ctx["max_ha"],
            max_rot=ctx["max_rot"],
            paired_swap=bool(args.get("paired_swap", True)),
            exclude_smiles=ctx["exclude"],
        )
        return _ok_from_picks(name, picks.model_dump(mode="json"), n)
    except Exception as exc:
        return _failed(name, exc)


def execute_tool_budgets(
    budgets: list[ToolBudget] | None,
    *,
    elite_smiles: list[str],
    elite_scores: dict[str, float] | None = None,
    niche_smiles: list[str] | None = None,
    seed_smiles: list[str] | None = None,
    prefer_parents: list[str] | None = None,
    chain_parents: list[str] | None = None,
    chain_scores: dict[str, float] | None = None,
    sticky_parents: list[str] | None = None,
    murcko_rsi: dict[str, int] | None = None,
    murcko_stats: dict[str, dict[str, int]] | None = None,
    exclude_smiles: list[str] | set[str] | None = None,
    shortlist_smiles: list[str] | None = None,
    cluster_by_smiles: dict | None = None,
    chemistry_limits: dict | None = None,
    planner_settings: dict | None = None,
    run_dir=None,
    target: str = "F2",
    round_index: int = 0,
    max_workers: int | None = None,
    champion_smiles: str | None = None,
    champion_family_smiles: list[str] | None = None,
    ban_champion_parents: bool = False,
    scaffold_hop_rejection_reason: Callable[[str], str | None] | None = None,
) -> ToolExecutionResult:
    """Run enabled generator tools in parallel; pose_filter recorded for post-merge.

    ``chain_parents`` are prior-round tool winners prepended so enum/ga/mmp/rxn
    iterate off tool productions, not only static elites. Parent gate
    (``tool_parent_gate=pareto_rsi``) keeps a Pareto front validated on
    RSI-decayed scores while sticky near-hits stay forced in.

    ``ban_champion_parents`` (high-RSI pivot): do not force archive champion /
    peak-family into sticky, enum, or rxn parent lists.
    """
    result = ToolExecutionResult()
    by = budgets_by_name(budgets)
    settings = planner_settings or {}
    limits = chemistry_limits or {}
    max_mw = float(limits.get("max_mw", 500.0))
    max_ha = int(limits.get("max_heavy_atoms", 36))
    max_rot = int(limits.get("max_rotatable_bonds", 8))
    mw_band = (float(limits.get("min_mw", 0.0)), max_mw)
    niche = list(niche_smiles or [])
    seeds = list(seed_smiles or [])
    chain = list(chain_parents or [])
    prefer = list(prefer_parents or [])
    champ = (
        champion_smiles.strip()
        if isinstance(champion_smiles, str) and champion_smiles.strip()
        else None
    )
    champ_family = [
        s.strip()
        for s in (champion_family_smiles or [])
        if isinstance(s, str) and s.strip() and s.strip() != champ
    ]
    if ban_champion_parents:
        prefer = _drop_banned_champ_parents(
            prefer, champ=champ, champ_family=champ_family
        )
        chain = _drop_banned_champ_parents(
            chain, champ=champ, champ_family=champ_family
        )
        # Keep identities for filtering tools, but do not sticky-force them.
        sticky = list(
            dict.fromkeys(
                list(sticky_parents or []) + list(chain) + list(prefer)
            )
        )
        sticky = _drop_banned_champ_parents(
            sticky, champ=champ, champ_family=champ_family
        )
    else:
        # Live docked run-best first in sticky so Pareto/max-parents cannot drop it
        # behind a long ChemProp chain.
        sticky = list(
            dict.fromkeys(
                ([champ] if champ else [])
                + list(champ_family)
                + list(sticky_parents or [])
                + list(chain)
                + list(prefer)
            )
        )
    # Live dock / incubate scores only. ChemProp chain predictions (~−10/−11)
    # must NOT enter this map — they were stealing champion identity and
    # crowding the parent gate ahead of real docks (~−9.x).
    scores = dict(elite_scores or {})
    _ = chain_scores  # kept on signature for callers / lineage audit only
    # Chain winners first so local tools still iterate tool productions.
    elites = list(dict.fromkeys(chain + list(elite_smiles or [])))
    exclude = set(exclude_smiles or [])
    stats_map: dict[str, dict[str, int]] = {
        k: dict(v) for k, v in (murcko_stats or {}).items()
    }
    for murcko, rsi in (murcko_rsi or {}).items():
        if murcko not in stats_map:
            stats_map[murcko] = {"rsi": int(rsi), "n_effort": 0}
    gated_elites = _select_tool_parents(
        elites,
        settings,
        scores=scores,
        murcko_stats=stats_map,
        sticky=sticky,
    )
    # Keep champ in elites/gated for scaffold_hop "away-from" leaders; enum/rxn
    # strip via ban_champion_parents inside their runners.

    n_enum = planned_n(budgets, "enum_edits")
    n_brics = planned_n(budgets, "brics_crossover")
    n_rep = planned_n(budgets, "brics_replace")
    n_mmp = planned_n(budgets, "mmp_edits")
    n_hop = planned_n(budgets, "scaffold_hop_retrieve")
    n_rxn = planned_n(budgets, "rxn_explore")
    n_ga = planned_n(budgets, "ga_mutate")
    n_selfies = planned_n(budgets, "selfies_mutate")
    n_aza = planned_n(budgets, "aza_scan")
    n_halo = planned_n(budgets, "halo_migrate")
    n_ring = planned_n(budgets, "ring_contract")

    ctx: dict[str, Any] = {
        "by": by,
        "settings": settings,
        "elites": elites,
        "gated_elites": gated_elites,
        "scores": scores,
        "champion_smiles": champ,
        "champion_family_smiles": champ_family,
        "ban_champion_parents": bool(ban_champion_parents),
        "scaffold_hop_rejection_reason": scaffold_hop_rejection_reason,
        "niche": niche,
        "seeds": seeds,
        "chain": chain,
        "prefer_parents": prefer,
        "sticky_parents": sticky,
        "murcko_stats": stats_map,
        "exclude": exclude,
        "shortlist_smiles": shortlist_smiles,
        "cluster_by_smiles": cluster_by_smiles,
        "max_mw": max_mw,
        "max_ha": max_ha,
        "max_rot": max_rot,
        "mw_band": mw_band,
        "run_dir": run_dir,
        "target": target,
        "round_index": round_index,
        "n_enum": n_enum,
        "n_brics": n_brics,
        "n_rep": n_rep,
        "n_mmp": n_mmp,
        "n_hop": n_hop,
        "n_rxn": n_rxn,
        "n_ga": n_ga,
        "n_selfies": n_selfies,
        "n_aza": n_aza,
        "n_halo": n_halo,
        "n_ring": n_ring,
    }

    jobs: list[tuple[str, Callable[[dict], _ToolJobResult]]] = []
    if n_enum > 0:
        jobs.append(("enum_edits", _run_enum_edits))
    if n_brics > 0 and len(elites) >= 2:
        jobs.append(("brics_crossover", _run_brics_crossover))
    if n_rep > 0 and elites:
        jobs.append(("brics_replace", _run_brics_replace))
    if n_mmp > 0 and elites:
        jobs.append(("mmp_edits", _run_mmp_edits))
    if n_hop > 0 and run_dir is not None:
        jobs.append(("scaffold_hop_retrieve", _run_scaffold_hop))
    if n_rxn > 0 and elites:
        jobs.append(("rxn_explore", _run_rxn_explore))
    if n_ga > 0 and elites:
        jobs.append(("ga_mutate", _run_ga_mutate))
    if n_selfies > 0 and elites:
        jobs.append(("selfies_mutate", _run_selfies_mutate))
    if n_aza > 0 and elites:
        jobs.append(("aza_scan", _run_aza_scan))
    if n_halo > 0 and elites:
        jobs.append(("halo_migrate", _run_halo_migrate))
    if n_ring > 0 and elites:
        jobs.append(("ring_contract", _run_ring_contract))

    job_results: dict[str, _ToolJobResult] = {}
    if jobs:
        workers = max_workers if max_workers is not None else min(8, len(jobs))
        workers = max(1, min(workers, len(jobs)))
        if workers == 1 or len(jobs) == 1:
            for name, fn in jobs:
                job_results[name] = fn(ctx)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futs = {pool.submit(fn, ctx): name for name, fn in jobs}
                for fut in as_completed(futs):
                    name = futs[fut]
                    try:
                        job_results[name] = fut.result()
                    except Exception as exc:
                        job_results[name] = _failed(name, exc)

    for name in _GENERATOR_ORDER:
        jr = job_results.get(name)
        if jr is None:
            continue
        result.artifacts[name] = jr.artifact
        result.children.extend(jr.children)
        if jr.tool_call:
            result.tool_calls.append(jr.tool_call)

    # --- pose_filter (gate; applied after merge by controller) ---
    n_pose = planned_n(budgets, "pose_filter")
    if n_pose > 0:
        args = dict((by.get("pose_filter").args if by.get("pose_filter") else {}) or {})
        result.pose_filter = {
            "enabled": True,
            "min_ifp_similarity": float(args.get("min_ifp_similarity", 0.35)),
            "apply_to_sources": list(
                args.get("apply_to_sources")
                or [
                    "enum_edits",
                    "brics_crossover",
                    "brics_replace",
                    "mmp_edits",
                    "ga_mutate",
                    "rxn_explore",
                    "selfies_mutate",
                    "aza_scan",
                    "halo_migrate",
                    "ring_contract",
                ]
            ),
        }
        result.tool_calls.append({
            "name": "pose_filter",
            "status": "ok",
            "n": 1,
            "arguments": result.pose_filter,
        })

    return result


def hypothesis_for(tool: str, child: dict) -> str:
    if tool == "graphga_escape":
        return f"graphga_escape|generation={child['generation']}"
    if tool == "enum_edits":
        edit = child.get("edit") or "enum"
        parent = child.get("parent") or ""
        depth = child.get("depth", "")
        return f"enum_edits|edit={edit}|parent={parent}|depth={depth}"
    if tool == "brics_crossover":
        return (
            f"brics_crossover|parent_a={child.get('parent_a') or ''}|"
            f"parent_b={child.get('parent_b') or ''}"
        )
    if tool == "brics_replace":
        return f"brics_replace|parent={child.get('parent') or ''}"
    if tool == "mmp_edits":
        return f"mmp_edits|edit={child.get('edit') or ''}|parent={child.get('parent') or ''}"
    if tool == "scaffold_hop_retrieve":
        return f"scaffold_hop_retrieve|seed_id={child.get('seed_id') or ''}"
    if tool == "rxn_explore":
        return (
            f"rxn_explore|reaction={child.get('reaction') or ''}|"
            f"parent={child.get('parent') or ''}"
        )
    if tool == "ga_mutate":
        return (
            f"ga_mutate|mutation={child.get('mutation') or ''}|"
            f"parent={child.get('parent') or ''}"
        )
    if tool == "selfies_mutate":
        return (
            f"selfies_mutate|mutation={child.get('mutation') or ''}|"
            f"parent={child.get('parent') or ''}"
        )
    if tool == "aza_scan":
        return (
            f"aza_scan|edit={child.get('edit') or ''}|"
            f"parent={child.get('parent') or ''}"
        )
    if tool == "halo_migrate":
        return (
            f"halo_migrate|edit={child.get('edit') or ''}|"
            f"parent={child.get('parent') or ''}"
        )
    if tool == "ring_contract":
        return (
            f"ring_contract|edit={child.get('edit') or ''}|"
            f"parent={child.get('parent') or ''}"
        )
    if tool == "tool_carryover":
        src = child.get("tool") or "prior"
        return f"tool_carryover|from={src}|predicted={child.get('predicted') or ''}"
    return f"{tool}|parent={child.get('parent') or ''}"
