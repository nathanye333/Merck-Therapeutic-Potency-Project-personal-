"""Whitelist auto-patches vs human-review suggestions for team configs."""

from __future__ import annotations

import copy
import json
import re
from typing import Any, Mapping

AUTO_SELECTION_KEYS = frozenset({
    "weights",
    "max_similarity",
    "max_per_scaffold",
    "mode_allocation",
    "scaffold_cap_modes",
})

AUTO_WEIGHT_KEYS = frozenset({"potency", "diversity", "novelty"})

AUTO_MODE_ALLOCATION_KEYS = frozenset({"local", "diverse", "explore"})

AUTO_PLANNER_KEYS = frozenset({
    "enum_edits_n",
    "enum_edits_max",
    "enum_edits_max_depth",
    "enum_grow_me_dock_slots",
    "crossover_n",
    "crossover_max",
    "brics_replace_n",
    "brics_replace_max",
    "mmp_edits_n",
    "mmp_edits_max",
    "scaffold_hop_n",
    "scaffold_hop_max",
    "rxn_explore_n",
    "rxn_explore_max",
    "ga_mutate_n",
    "ga_mutate_max",
    "selfies_mutate_n",
    "selfies_mutate_max",
    "aza_scan_n",
    "aza_scan_max",
    "halo_migrate_n",
    "halo_migrate_max",
    "pose_filter_n",
    "pose_filter_max",
    "max_tool_fraction",
    "reseed_max",
    "plateau_reseed_n",
    "plateau_reseed_max_similarity",
    "niche_local_patience",
    "niche_max_similarity_to_leader",
    "qed_niche_slots",
    "qed_niche_floor",
    "diversity_niche_qed_floor",
    "qed_partner_floor",
    "anti_grease_qed_floor",
    "tool_parent_qed_floor",
    "tool_parent_qed_ceil",
    "high_qed_leader_dock_slots",
    "high_qed_brics_dock_slots",
    "high_qed_min_parent_similarity",
    "max_locals_on_leader_scaffold",
    "backtrack_max_fraction",
    "backtrack_max_size",
    "backtrack_max_per_scaffold",
    "backtrack_score_threshold",
    "backtrack_max_similarity",
    "campaign_best_offset",
    "campaign_min_rsi",
    "campaign_enum_grow_me_dock_slots",
    "soft_threshold",
    "n_workers",
    "n_per_worker",
    "tool_lineage_dock_ceiling",
    "tool_lineage_max_parents",
    "tool_lineage_max_carryover",
    "escape_budget_enabled",
    "force_escape_rounds",
    "escape_force_default_rounds",
    "escape_min_explore_slots",
    "escape_phase_a_margin",
    "escape_min_lineages",
})

# Budget knobs that are no-ops unless the matching *_enabled flag is true.
PLANNER_N_REQUIRES_ENABLED: dict[str, str] = {
    "ga_mutate_n": "ga_mutate_enabled",
    "ga_mutate_max": "ga_mutate_enabled",
    "selfies_mutate_n": "selfies_mutate_enabled",
    "selfies_mutate_max": "selfies_mutate_enabled",
    "brics_replace_n": "brics_replace_enabled",
    "brics_replace_max": "brics_replace_enabled",
    "mmp_edits_n": "mmp_edits_enabled",
    "mmp_edits_max": "mmp_edits_enabled",
    "scaffold_hop_n": "scaffold_hop_enabled",
    "scaffold_hop_max": "scaffold_hop_enabled",
    "rxn_explore_n": "rxn_explore_enabled",
    "rxn_explore_max": "rxn_explore_enabled",
    "aza_scan_n": "aza_scan_enabled",
    "aza_scan_max": "aza_scan_enabled",
    "halo_migrate_n": "halo_migrate_enabled",
    "halo_migrate_max": "halo_migrate_enabled",
    "crossover_n": "crossover_enabled",
    "crossover_max": "crossover_enabled",
    "enum_edits_n": "enum_edits_enabled",
    "enum_edits_max": "enum_edits_enabled",
    "enum_edits_max_depth": "enum_edits_enabled",
    "enum_grow_me_dock_slots": "enum_edits_enabled",
}

AUTO_ANALYSIS_KEYS = frozenset({
    "success_score_threshold",
    "elite_score_threshold",
    "elite_size",
    "niche_similarity",
    "elite_max_per_scaffold",
    "improvement_epsilon",
})

SUGGESTION_PATHS = frozenset({
    "planner.objective_prompt",
    "planner.objective",
})

META_DECISIONS = frozenset({"resume", "restart", "stop", "offline_wave", "escape"})

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)


def _planner_knob_active(planner: Mapping[str, Any], key: str) -> bool:
    """False when a budget key requires an enable flag that is not true."""
    flag = PLANNER_N_REQUIRES_ENABLED.get(key)
    if flag is None:
        return True
    return planner.get(flag) is True


def active_auto_planner_keys(planner: Mapping[str, Any] | None) -> frozenset[str]:
    """Whitelist planner keys that can actually affect the current config."""
    block = planner if isinstance(planner, Mapping) else {}
    return frozenset(k for k in AUTO_PLANNER_KEYS if _planner_knob_active(block, k))


def extract_whitelisted_excerpt(config: Mapping[str, Any]) -> dict[str, Any]:
    """Subset of config the meta LLM is allowed to reason about / patch."""
    selection = config.get("selection") if isinstance(config.get("selection"), dict) else {}
    planner = config.get("planner") if isinstance(config.get("planner"), dict) else {}
    analysis = config.get("analysis") if isinstance(config.get("analysis"), dict) else {}
    round_block = config.get("round") if isinstance(config.get("round"), dict) else {}
    metric = config.get("optimization_metric")
    metric_block = metric if isinstance(metric, dict) else None
    planner_keys = active_auto_planner_keys(planner)
    return {
        "selection": {k: selection[k] for k in AUTO_SELECTION_KEYS if k in selection},
        "planner": {k: planner[k] for k in planner_keys if k in planner},
        "analysis": {k: analysis[k] for k in AUTO_ANALYSIS_KEYS if k in analysis},
        "round_constraints": {
            "max_proposals": round_block.get("max_proposals"),
            "n_workers_times_n_per_worker_must_be_le_max_proposals": True,
        },
        "optimization_metric": metric_block,
        "planner_soft_threshold": planner.get("soft_threshold"),
        "planner_display_score": planner.get("display_score"),
        "planner_objective": planner.get("objective"),
        "planner_objective_prompt": planner.get("objective_prompt"),
        "analysis_thresholds": {
            "elite_score_threshold": analysis.get("elite_score_threshold"),
            "success_score_threshold": analysis.get("success_score_threshold"),
        },
        "inactive_planner_knobs": sorted(
            k for k in AUTO_PLANNER_KEYS if k not in planner_keys
        ),
    }


def _require_number(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{path} must be a number")
    return float(value)


def _require_int(value: Any, path: str, *, min_value: int | None = None) -> int:
    # LLMs often emit 24.0; accept integral floats.
    if isinstance(value, bool):
        raise ValueError(f"{path} must be an integer")
    if isinstance(value, int):
        ivalue = value
    elif isinstance(value, float) and value.is_integer():
        ivalue = int(value)
    else:
        raise ValueError(f"{path} must be an integer")
    if min_value is not None and ivalue < min_value:
        raise ValueError(f"{path} must be >= {min_value}")
    return ivalue


def validate_auto_patch(patch: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize an auto_patch object; raise ValueError on bad keys/types."""
    if not isinstance(patch, Mapping):
        raise ValueError("auto_patch must be an object")
    unknown_top = set(patch) - {"selection", "planner", "analysis"}
    if unknown_top:
        raise ValueError(f"Unknown auto_patch sections: {sorted(unknown_top)}")

    out: dict[str, Any] = {}

    if "selection" in patch:
        selection = patch["selection"]
        if not isinstance(selection, Mapping):
            raise ValueError("auto_patch.selection must be an object")
        unknown = set(selection) - AUTO_SELECTION_KEYS
        if unknown:
            raise ValueError(f"Unknown selection auto_patch keys: {sorted(unknown)}")
        sel_out: dict[str, Any] = {}
        if "weights" in selection:
            weights = selection["weights"]
            if not isinstance(weights, Mapping):
                raise ValueError("selection.weights must be an object")
            unknown_w = set(weights) - AUTO_WEIGHT_KEYS
            if unknown_w:
                raise ValueError(f"Unknown weight keys: {sorted(unknown_w)}")
            if not weights:
                raise ValueError("selection.weights must not be empty")
            normalized: dict[str, float] = {}
            total = 0.0
            for key, value in weights.items():
                num = _require_number(value, f"selection.weights.{key}")
                if num < 0:
                    raise ValueError(f"selection.weights.{key} must be >= 0")
                normalized[key] = num
                total += num
            if total <= 0:
                raise ValueError("selection.weights must sum to a positive value")
            sel_out["weights"] = {k: v / total for k, v in normalized.items()}
        if "max_similarity" in selection:
            sim = _require_number(selection["max_similarity"], "selection.max_similarity")
            if not 0 < sim <= 1:
                raise ValueError("selection.max_similarity must be in (0, 1]")
            sel_out["max_similarity"] = sim
        if "max_per_scaffold" in selection:
            sel_out["max_per_scaffold"] = _require_int(
                selection["max_per_scaffold"], "selection.max_per_scaffold", min_value=1
            )
        if "mode_allocation" in selection:
            alloc = selection["mode_allocation"]
            if not isinstance(alloc, Mapping):
                raise ValueError("selection.mode_allocation must be an object")
            unknown_a = set(alloc) - AUTO_MODE_ALLOCATION_KEYS
            if unknown_a:
                raise ValueError(f"Unknown mode_allocation keys: {sorted(unknown_a)}")
            alloc_out: dict[str, float] = {}
            total_a = 0.0
            for key, value in alloc.items():
                num = _require_number(value, f"selection.mode_allocation.{key}")
                if num < 0:
                    raise ValueError(f"selection.mode_allocation.{key} must be >= 0")
                alloc_out[key] = num
                total_a += num
            if total_a <= 0:
                raise ValueError("selection.mode_allocation must sum to a positive value")
            sel_out["mode_allocation"] = {k: v / total_a for k, v in alloc_out.items()}
        if "scaffold_cap_modes" in selection:
            modes = selection["scaffold_cap_modes"]
            if not isinstance(modes, list) or not all(isinstance(m, str) for m in modes):
                raise ValueError("selection.scaffold_cap_modes must be a list of strings")
            sel_out["scaffold_cap_modes"] = list(modes)
        out["selection"] = sel_out

    if "planner" in patch:
        planner = patch["planner"]
        if not isinstance(planner, Mapping):
            raise ValueError("auto_patch.planner must be an object")
        unknown = set(planner) - AUTO_PLANNER_KEYS
        if unknown:
            raise ValueError(f"Unknown planner auto_patch keys: {sorted(unknown)}")
        plan_out: dict[str, Any] = {}
        float_keys = {
            "max_tool_fraction",
            "plateau_reseed_max_similarity",
            "niche_max_similarity_to_leader",
            "qed_niche_floor",
            "diversity_niche_qed_floor",
            "qed_partner_floor",
            "anti_grease_qed_floor",
            "tool_parent_qed_floor",
            "tool_parent_qed_ceil",
            "high_qed_min_parent_similarity",
            "backtrack_max_fraction",
            "backtrack_score_threshold",
            "backtrack_max_similarity",
            "campaign_best_offset",
            "soft_threshold",
            "escape_phase_a_margin",
        }
        bool_keys = {"escape_budget_enabled"}
        for key, value in planner.items():
            if key in bool_keys:
                if type(value) is not bool:
                    raise ValueError(f"planner.{key} must be a boolean")
                plan_out[key] = value
            elif key in float_keys:
                plan_out[key] = _require_number(value, f"planner.{key}")
            else:
                plan_out[key] = _require_int(value, f"planner.{key}", min_value=0)
        out["planner"] = plan_out

    if "analysis" in patch:
        analysis = patch["analysis"]
        if not isinstance(analysis, Mapping):
            raise ValueError("auto_patch.analysis must be an object")
        unknown = set(analysis) - AUTO_ANALYSIS_KEYS
        if unknown:
            raise ValueError(f"Unknown analysis auto_patch keys: {sorted(unknown)}")
        anal_out: dict[str, Any] = {}
        for key, value in analysis.items():
            if key in {"elite_size", "elite_max_per_scaffold"}:
                anal_out[key] = _require_int(value, f"analysis.{key}", min_value=1)
            else:
                anal_out[key] = _require_number(value, f"analysis.{key}")
        out["analysis"] = anal_out

    return out


def apply_auto_patch(config: Mapping[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """Deep-copy config and merge a validated auto_patch.

    Budget knobs whose matching ``*_enabled`` flag is not true in the base
    config are dropped (e.g. ``ga_mutate_n`` while GA is disabled).
    """
    validated = validate_auto_patch(patch)
    result = copy.deepcopy(dict(config))
    base_planner = (
        config.get("planner") if isinstance(config.get("planner"), Mapping) else {}
    )
    for section, values in validated.items():
        block = result.get(section)
        if not isinstance(block, dict):
            block = {}
            result[section] = block
        for key, value in values.items():
            if section == "planner" and not _planner_knob_active(base_planner, key):
                continue
            if key in {"weights", "mode_allocation"} and isinstance(value, dict):
                existing = block.get(key) if isinstance(block.get(key), dict) else {}
                merged = dict(existing)
                merged.update(value)
                if key == "weights":
                    total = sum(float(v) for v in merged.values()) or 1.0
                    merged = {k: float(v) / total for k, v in merged.items()}
                block[key] = merged
            else:
                block[key] = value
    return result


def _strip_fences(text: str) -> str:
    match = _FENCE_RE.search(text)
    if match:
        return match.group(1).strip()
    return text.strip()


def _normalize_suggestion(item: Any, index: int) -> dict[str, Any]:
    if not isinstance(item, Mapping):
        raise ValueError(f"suggestions[{index}] must be an object")
    path = item.get("path")
    if not isinstance(path, str) or not path:
        raise ValueError(f"suggestions[{index}].path must be a non-empty string")
    if path not in SUGGESTION_PATHS:
        raise ValueError(
            f"suggestions[{index}].path must be one of {sorted(SUGGESTION_PATHS)}"
        )
    proposed = item.get("proposed")
    if not isinstance(proposed, str):
        raise ValueError(f"suggestions[{index}].proposed must be a string")
    why = item.get("why", "")
    if why is not None and not isinstance(why, str):
        raise ValueError(f"suggestions[{index}].why must be a string")
    return {"path": path, "proposed": proposed, "why": why or ""}


def parse_meta_response(
    raw: str | Mapping[str, Any],
    *,
    default_decision: str = "restart",
) -> dict[str, Any]:
    """Parse LLM JSON into ``rationale``, ``decision``, ``auto_patch``, ``wave``, ``suggestions``."""
    from meta_harness.offline_wave import validate_wave_spec

    if isinstance(raw, Mapping):
        data = dict(raw)
    else:
        text = _strip_fences(raw)
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"meta response is not valid JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("meta response must be a JSON object")

    rationale = data.get("rationale", "")
    if rationale is not None and not isinstance(rationale, str):
        raise ValueError("rationale must be a string")

    decision = data.get("decision", default_decision)
    if decision is None or decision == "":
        decision = default_decision
    if not isinstance(decision, str) or decision not in META_DECISIONS:
        raise ValueError(f"decision must be one of {sorted(META_DECISIONS)}")

    auto_raw = data.get("auto_patch") or {}
    if auto_raw is None:
        auto_raw = {}
    auto_patch = validate_auto_patch(auto_raw)

    suggestions_raw = data.get("suggestions") or []
    if suggestions_raw is None:
        suggestions_raw = []
    if not isinstance(suggestions_raw, list):
        raise ValueError("suggestions must be a list")
    suggestions = [_normalize_suggestion(item, i) for i, item in enumerate(suggestions_raw)]

    wave_raw = data.get("wave")
    wave: dict[str, Any] | None = None
    if decision == "offline_wave":
        wave = validate_wave_spec(wave_raw)
        # Waves never carry numeric config patches (avoids load_config failures).
        auto_patch = {}
    elif decision == "escape":
        # Optional nested wave (scaffold escape); auto_patch may force live rounds.
        if wave_raw not in (None, {}, []):
            wave = validate_wave_spec(wave_raw)
        planner_patch = auto_patch.get("planner") if isinstance(auto_patch, dict) else None
        if not isinstance(planner_patch, dict):
            planner_patch = {}
            auto_patch = {"planner": planner_patch}
        else:
            auto_patch = dict(auto_patch)
            auto_patch["planner"] = dict(planner_patch)
            planner_patch = auto_patch["planner"]
        planner_patch.setdefault("escape_budget_enabled", True)
        if "force_escape_rounds" not in planner_patch:
            planner_patch["force_escape_rounds"] = 5
        # Escape patches are planner-only (no selection/analysis noise).
        auto_patch = {"planner": planner_patch}
    elif wave_raw not in (None, {}, []):
        raise ValueError(
            "wave is only allowed when decision=offline_wave or decision=escape "
            f"(got decision={decision!r})"
        )

    if decision == "resume" and auto_patch:
        # Resume keeps the same run; numeric patches are ignored (restart applies them).
        auto_patch = {}
    if decision == "stop" and auto_patch:
        auto_patch = {}

    return {
        "rationale": rationale or "",
        "decision": decision,
        "auto_patch": auto_patch,
        "wave": wave,
        "suggestions": suggestions,
    }


def set_dotted_path(config: dict[str, Any], path: str, value: Any) -> dict[str, Any]:
    """Set a dotted path like ``planner.objective_prompt`` on a deep-copied config."""
    result = copy.deepcopy(config)
    parts = path.split(".")
    if len(parts) < 2:
        raise ValueError(f"path must be dotted (got {path!r})")
    cursor: Any = result
    for part in parts[:-1]:
        nxt = cursor.get(part) if isinstance(cursor, dict) else None
        if not isinstance(nxt, dict):
            nxt = {}
            cursor[part] = nxt
        cursor = nxt
    cursor[parts[-1]] = value
    return result
