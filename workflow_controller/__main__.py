"""python -m workflow_controller --config configs/demo.json"""
import argparse
from dataclasses import replace
from functools import lru_cache
import json
from pathlib import Path
import shlex
import sys
import time
from uuid import uuid4

from .adapters import DiverseSelector, FixedGenerator, RDKitChemistry, Week1Predictor
from .contracts import Components, RoundConfig
from .controller import run_round
from .terminal import TerminalOutput, capture_diagnostics, save_diagnostics, terminal_stream


@lru_cache(maxsize=2)
def _dockstring_dataset(path, target):
    """Load the DOCKSTRING dataset once per process; ``path=None`` uses the library's default location."""
    from docking_selection.dockstring_data import DockstringDataset
    return DockstringDataset.load(path, target=target)


def _flag(value, name):
    """JSON booleans only: a string like "false" is truthy and would silently do the opposite of what was meant."""
    if type(value) is not bool:
        raise ValueError(f"{name} must be true or false")
    return value


def _dataset_settings(data, relative):
    """Validate the optional ``dockstring_dataset`` block; return None when it is absent.

    ``use_as_reference`` is None when unspecified: it then defaults to true if a ``selection`` block exists
    (the dataset becomes the novelty reference) and is not applicable otherwise.
    """
    block = data.get("dockstring_dataset")
    if block is None:
        return None
    allowed = {
        "path", "use_as_reference", "reference_top_n",
        "cluster_split_path", "basin_index_path",
    }
    if not isinstance(block, dict) or set(block) - allowed:
        raise ValueError("Unknown dockstring_dataset fields")
    path, top_n, use = block.get("path"), block.get("reference_top_n"), block.get("use_as_reference")
    if path is not None and (not isinstance(path, str) or not path.strip()):
        raise ValueError("dockstring_dataset.path must be a non-empty string, or omitted for DOCKSTRING's default location")
    if top_n is not None and (type(top_n) is not int or top_n < 1):
        raise ValueError("dockstring_dataset.reference_top_n must be a positive integer or omitted")
    for key in ("cluster_split_path", "basin_index_path"):
        value = block.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"dockstring_dataset.{key} must be a non-empty string or omitted")
    return {"path": relative(path) if path else None,
            "use_as_reference": None if use is None else _flag(use, "dockstring_dataset.use_as_reference"),
            "reference_top_n": top_n}


def _build_selector(data, config, chemistry, relative):
    """The portfolio selector when a ``selection`` block is configured, else the Part 4 reference selector."""
    selection = data.get("selection")
    dataset = _dataset_settings(data, relative)  # validated even when unused, so a typo cannot hide
    if selection is None:
        if dataset and dataset["use_as_reference"]:
            raise ValueError("dockstring_dataset.use_as_reference needs a selection block "
                             "(the Part 4 selector has no novelty reference); add one or set it to false")
        return DiverseSelector(chemistry, data.get("max_similarity", 0.85))
    from docking_selection.dockability import DockabilityChecker
    from docking_selection.fingerprints import Fingerprinter, FingerprintSpec
    from docking_selection.selector import PortfolioSelector, SelectionConfig
    allowed = {"weights", "max_similarity", "max_per_scaffold", "scaffold_cap_modes", "mode_allocation",
               "exclude_reference_members", "require_dockable", "check_embedding", "embedding_timeout_seconds",
               "epsilon", "epsilon_pool", "mode_quality_top_fraction"}
    if not isinstance(selection, dict) or set(selection) - allowed:
        raise ValueError("Unknown selection configuration fields")
    weights = selection.get("weights", {})
    if not isinstance(weights, dict) or set(weights) - {"potency", "diversity", "novelty"}:
        raise ValueError("Unknown selection weight fields")
    defaults = SelectionConfig()
    optional = {}
    if "scaffold_cap_modes" in selection:
        if not isinstance(selection["scaffold_cap_modes"], list):
            raise ValueError("selection.scaffold_cap_modes must be a list of mode names")
        optional["scaffold_cap_modes"] = tuple(selection["scaffold_cap_modes"])
    if "epsilon" in selection:
        optional["epsilon"] = selection["epsilon"]
    if "epsilon_pool" in selection:
        optional["epsilon_pool"] = selection["epsilon_pool"]
    if "mode_quality_top_fraction" in selection:
        optional["mode_quality_top_fraction"] = selection["mode_quality_top_fraction"]
    settings = SelectionConfig(
        w_potency=weights.get("potency", defaults.w_potency),
        w_diversity=weights.get("diversity", defaults.w_diversity),
        w_novelty=weights.get("novelty", defaults.w_novelty),
        max_similarity=selection.get("max_similarity", data.get("max_similarity", defaults.max_similarity)),
        max_per_scaffold=selection.get("max_per_scaffold", defaults.max_per_scaffold),
        mode_allocation=selection.get("mode_allocation"),
        exclude_reference_members=selection.get("exclude_reference_members", defaults.exclude_reference_members),
        require_dockable=selection.get("require_dockable", defaults.require_dockable), **optional)
    spec = FingerprintSpec.from_settings(chemistry.settings)
    reference = None
    if dataset and dataset["use_as_reference"] is not False:
        reference = _dockstring_dataset(dataset["path"], config.target).reference_set(
            Fingerprinter(spec), top_n=dataset["reference_top_n"])
    # The pre-flight embeds with the docking seed so it mirrors what the real run will attempt, skips molecules
    # beyond the controller's own heavy-atom limit, and bounds each embedding with a time limit.
    checker = None
    if settings.require_dockable:
        timeout = ({"embedding_timeout_seconds": selection["embedding_timeout_seconds"]}
                   if "embedding_timeout_seconds" in selection else {})
        checker = DockabilityChecker(
            check_embedding=_flag(selection.get("check_embedding", True), "selection.check_embedding"),
            embed_seed=config.seed, max_heavy_atoms=int(chemistry.limits["max_heavy_atoms"]), **timeout)
    return PortfolioSelector(spec, settings, reference, checker)


def load_analysis(path, config, components):
    """Keyword arguments for ``docking_selection.analysis.write_round_analysis``, or None if not configured.

    Read before the round starts so a bad ``analysis`` block fails before any paid generation.
    """
    path = Path(path).resolve()
    data = json.loads(path.read_text())
    block = data.get("analysis")
    if block is None:
        return None
    allowed = {"elite_size", "niche_similarity", "elite_max_per_scaffold", "elite_score_threshold",
               "elite_dataset_top_fraction", "success_score_threshold", "success_dataset_top_fraction",
               "require_parent_improvement", "min_parent_improvement", "require_novel",
               "improvement_epsilon", "parent_rsi_near_margin", "top_scaffolds", "seed_scores_file",
               "baseline_sources"}
    if not isinstance(block, dict) or set(block) - allowed:
        raise ValueError("Unknown analysis configuration fields")
    from docking_selection.analysis import AnalysisConfig, SuccessCriteria, load_known_scores
    from docking_selection.fingerprints import Fingerprinter, FingerprintSpec
    from docking_selection.ranking import EliteConfig

    def relative(value):
        return (path.parent / Path(value).expanduser()).resolve()

    from docking_selection.optimization_metric import parse_optimization_metric

    metric = parse_optimization_metric(data.get("optimization_metric"))
    dataset_block = _dataset_settings(data, relative)
    dataset = _dockstring_dataset(dataset_block["path"], config.target) if dataset_block else None
    known_scores = None
    if block.get("seed_scores_file") is not None:
        if not isinstance(block["seed_scores_file"], str) or not block["seed_scores_file"].strip():
            raise ValueError("analysis.seed_scores_file must be a path")
        known_scores = load_known_scores(
            relative(block["seed_scores_file"]),
            target=config.target,
            metric=metric,
        )
    thresholds = {}
    for kind in ("elite", "success"):
        absolute, fraction = block.get(f"{kind}_score_threshold"), block.get(f"{kind}_dataset_top_fraction")
        if absolute is not None and fraction is not None:
            raise ValueError(f"Give {kind}_score_threshold or {kind}_dataset_top_fraction, not both")
        if fraction is not None:
            if not metric.is_identity:
                raise ValueError(
                    f"{kind}_dataset_top_fraction requires optimization_metric.kind=docking "
                    f"(dataset percentiles are raw F2)"
                )
            if dataset is None:
                raise ValueError(f"{kind}_dataset_top_fraction requires a dockstring_dataset block")
            if getattr(components.docker, "signature", {}).get("is_synthetic"):
                raise ValueError(f"{kind}_dataset_top_fraction is an F2 kcal/mol cutoff and cannot apply to synthetic scores")
            absolute = dataset.threshold_for_top_fraction(fraction)  # approximate: the dataset used another seed/toolchain
        thresholds[kind] = absolute
    elite = EliteConfig(max_size=block.get("elite_size", 10), niche_similarity=block.get("niche_similarity", 0.70),
                        max_per_scaffold=block.get("elite_max_per_scaffold"), score_threshold=thresholds["elite"])
    sources = {}
    if "baseline_sources" in block:
        if not isinstance(block["baseline_sources"], list):
            raise ValueError("analysis.baseline_sources must be a list")
        sources["baseline_sources"] = tuple(block["baseline_sources"])
    success = SuccessCriteria(score_threshold=thresholds["success"],
                              require_parent_improvement=_flag(block.get("require_parent_improvement", False),
                                                               "analysis.require_parent_improvement"),
                              min_parent_improvement=block.get("min_parent_improvement", 0.0),
                              require_novel=_flag(block.get("require_novel", True), "analysis.require_novel"),
                              **sources)
    settings = AnalysisConfig(
        elite=elite,
        success=success,
        improvement_epsilon=block.get("improvement_epsilon", 0.0),
        parent_rsi_near_margin=block.get("parent_rsi_near_margin", 1.0),
        top_scaffolds=block.get("top_scaffolds", 10),
    )
    return {"config": settings, "reference": getattr(components.selector, "reference", None), "dataset": dataset,
            "known_scores": known_scores,
            "optimization_metric": metric,
            "fingerprinter": Fingerprinter(FingerprintSpec.from_settings(components.chemistry.settings))}


def _smiles_from_seed_portfolio(data, *, target=None):
    """SMILES from ``python -m docking_selection seeds`` output (elite, then diverse)."""
    roles = data["roles"]
    if not isinstance(roles, dict) or not all(isinstance(entries, list) for entries in roles.values()):
        raise ValueError("seeds file has a malformed 'roles' section")
    declared = data.get("target")
    if target is not None and isinstance(declared, str) and declared != target:
        raise ValueError(f"seeds file is for target {declared}, but this run's target is {target}")
    smiles = []
    for role in ("elite", "diverse"):
        for item in roles.get(role) or []:
            if not isinstance(item, dict):
                raise ValueError("seeds file has a malformed 'roles' entry")
            value = item.get("smiles")
            if not isinstance(value, str) or not value.strip():
                raise ValueError("seeds file roles entries must include nonempty smiles")
            smiles.append(value.strip())
    return smiles


def load_seeds_file(path, *, target=None):
    """Load starter SMILES from JSON or text.

    JSON accepts ``{"seeds": [...]}``, a list, or the portfolio JSON from
    ``python -m docking_selection seeds`` (``roles.elite`` / ``roles.diverse``).
    Plain text: one SMILES per line (# comments allowed).
    """
    path = Path(path)
    text = path.read_text(encoding="utf-8-sig").strip()
    if not text:
        raise ValueError(f"seeds file is empty: {path}")
    if path.suffix.lower() == ".json" or text[:1] in {"{", "["}:
        data = json.loads(text)
        if isinstance(data, dict):
            inline = data.get("seeds")
            if isinstance(inline, list) and inline:
                seeds = inline
            elif "roles" in data:
                seeds = _smiles_from_seed_portfolio(data, target=target)
            elif isinstance(inline, list):
                seeds = inline
            else:
                seeds = None
        elif isinstance(data, list):
            seeds = data
        else:
            raise ValueError("seeds JSON must be a list or an object with a seeds array")
    else:
        seeds = [
            line.strip()
            for line in text.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
    if not isinstance(seeds, list) or not seeds:
        raise ValueError("seeds file must contain a nonempty list of SMILES")
    if not all(isinstance(s, str) and s.strip() for s in seeds):
        raise ValueError("seeds must contain nonempty SMILES strings")
    return tuple(s.strip() for s in seeds)


def load_config(path, env_file=None):
    """Build the round settings and adapters; resolve file paths relative to the config."""
    path = Path(path).resolve()
    data = json.loads(path.read_text())
    allowed = {"round", "mode", "output_root", "model_dir", "proposals_file", "limits", "max_similarity", "generation", "docking", "scoring",
               "selection", "dockstring_dataset", "analysis", "potency", "evaluation", "planner",
               "optimization_metric"}
    if set(data) - allowed:
        raise ValueError("Unknown top-level configuration fields")
    from docking_selection.optimization_metric import parse_optimization_metric

    optimization_metric = parse_optimization_metric(data.get("optimization_metric"))
    def relative(value):
        return (path.parent / Path(value).expanduser()).resolve()
    round_block = dict(data["round"])
    seeds_file = round_block.pop("seeds_file", None)
    inline_seeds = round_block.get("seeds", [])
    if seeds_file is not None:
        if inline_seeds:
            raise ValueError("Provide either round.seeds or round.seeds_file, not both")
        if not isinstance(seeds_file, str) or not seeds_file.strip():
            raise ValueError("round.seeds_file must be a path")
        seeds = load_seeds_file(relative(seeds_file), target=round_block.get("target"))
    else:
        seeds = tuple(inline_seeds)
    config = RoundConfig(**{**round_block, "seeds": seeds})
    mode = data["mode"]
    if mode not in {"demo", "live", "fixed_live", "team", "team_fixed"}:
        raise ValueError("mode must be demo, live, fixed_live, team, or team_fixed")
    if mode == "team" and not 1 <= len(config.seeds) <= config.max_proposals:
        raise ValueError("Team generation requires 1..max_proposals seeds")
    planner_block = data.get("planner")
    if planner_block is not None:
        if not isinstance(planner_block, dict):
            raise ValueError("planner must be an object")
        allowed_planner = {
            "enabled", "model", "max_attempts", "use_llm", "max_rounds", "soft_threshold",
            "critique", "reasoning_effort", "enable_thinking", "use_previous_critic",
            "plateau_reseed", "plateau_reseed_n", "plateau_reseed_max_similarity",
            "cluster_basin_reseed", "reseed_qed_floor", "reseed_qed_pen_weight",
            "reseed_force_dock_slots",
            "crossover_enabled", "crossover_n", "crossover_on_plateau_only", "crossover_max",
            "enum_edits_enabled", "enum_edits_n", "enum_edits_on_plateau_only",
            "enum_edits_max_depth", "enum_shrink_enabled", "enum_grow_enabled",
            "enum_grow_me_dock_slots", "enum_champion_grow_slots",
            "champion_lineage_dock_slots",
            "champion_deplete_force_escape", "champion_deplete_escape_rsi",
            "champion_stall_escape_rsi",
            "escape_hop_dock_slots", "enum_edits_max",
            "max_tool_fraction", "reseed_max",
            "tool_lineage_dock_ceiling", "tool_lineage_max_parents", "tool_lineage_max_carryover",
            "brics_replace_enabled", "brics_replace_n", "brics_replace_max",
            "brics_replace_on_plateau_only",
            "mmp_edits_enabled", "mmp_edits_n", "mmp_edits_max", "mmp_edits_on_plateau_only",
            "scaffold_hop_enabled", "scaffold_hop_n", "scaffold_hop_max",
            "scaffold_hop_on_plateau_only",
            "pose_filter_enabled", "pose_filter_n", "pose_filter_max",
            "rxn_explore_enabled", "rxn_explore_n", "rxn_explore_max",
            "ga_mutate_enabled", "ga_mutate_n", "ga_mutate_max", "ga_mutate_on_plateau_only",
            "selfies_mutate_enabled", "selfies_mutate_n", "selfies_mutate_max",
            "selfies_mutate_on_plateau_only",
            "aza_scan_enabled", "aza_scan_n", "aza_scan_max", "aza_scan_on_plateau_only",
            "halo_migrate_enabled", "halo_migrate_n", "halo_migrate_max",
            "halo_migrate_on_plateau_only",
            "ring_contract_enabled", "ring_contract_n", "ring_contract_max",
            "ring_contract_on_plateau_only",
            "campaign_mode_enabled", "campaign_enum_grow_me_dock_slots",
            "campaign_best_offset", "campaign_min_rsi",
            "escape_phase_a_margin",
            "novelty_rsi_start", "novelty_rsi_full", "novelty_rsi_max_weight",
            "n_workers", "n_per_worker",
            "niche_local_patience", "niche_max_similarity_to_leader",
            "qed_niche_slots", "qed_niche_floor", "diversity_niche_qed_floor",
            "crossover_qed_bridge", "qed_partner_floor",
            "anti_grease_qed_floor", "high_qed_leader_dock_slots",
            "high_qed_brics_dock_slots", "high_qed_min_parent_similarity",
            "tool_parent_qed_floor", "tool_parent_qed_ceil",
            "max_locals_on_leader_scaffold",
            "incubate_enabled", "incubate_reserved_local_seats",
            "incubate_dock_ceil", "incubate_qed_floor", "incubate_f_margin",
            "incubate_max_parents", "incubate_ttl_rounds",
            "mcts_enabled", "mcts_explore_c", "mcts_dock_leaf_n",
            "mcts_explore_reserve_frac", "mcts_reward_baseline",
            "mcts_macro_enabled", "mcts_escape_rsi", "mcts_reseed_rsi",
            "mcts_macro_global_grace",
            "mcts_escape_sticky_rounds", "mcts_escape_landing_cooldown",
            "mcts_escape_fail_latch", "mcts_escape_credit_margin",
            "parent_board_enabled", "parent_board_max_rows", "parent_board_focus_k",
            "focus_parent_dock_slots",
            "near_miss_f_dock_slots", "near_miss_f_margin", "qed_pen_weight",
            "diversify_near_miss_f_margin", "escape_hop_min_rsi",
            "escape_floor_dock_slots",
            "hop_predicted_f_max_delta",
            "other_murcko_f_dock_slots", "other_murcko_f_margin",
            "same_murcko_dock_cap",
            "near_miss_productive_min", "near_miss_productive_margin",
            "plateau_escape_patience_rsi", "plateau_deepen_max_rsi",
            "stale_escape_floor_dock_slots",
            "deepen_escape_floor_dock_slots",
            "deepen_focus_dock_slots", "deepen_near_miss_dock_slots",
            "deepen_family_f_dock_slots", "deepen_champion_lineage_dock_slots",
            "deepen_same_murcko_dock_cap",
            "pivot_escape_floor_dock_slots", "pivot_escape_hop_dock_slots",
            "pivot_other_murcko_f_dock_slots", "pivot_same_murcko_dock_cap",
            "pivot_hop_predicted_f_max_delta",
            "escape_merge_priority", "escape_merge_reserve_slots",
            "champion_family_f_dock_slots", "champion_family_f_margin",
            "diversify_focus_dock_slots", "diversify_near_miss_dock_slots",
            "diversify_family_f_dock_slots",
            "diversify_champion_lineage_dock_slots",
            "qed_polish_rounds", "qed_plateau_followup", "qed_plateau_followup_min_rsi", "qed_graphga_escape",
            "qed_graphga_reserved_slots", "qed_followup_max_docks_without_gain",
            "qed_chemprop_overflow_probes", "qed_plateau_high_qed_probe", "qed_plateau_near_hit_trial",
            "qed_escape_coverage_probe", "qed_scaffold_redesign",
            "best_f_pin_rsi", "qed_recovery_ttl",
            "diversify_focus_max_delta_f",
            "allocation_memory_enabled", "allocation_memory_max_rows",
            "lineage_rsi_half_life", "lineage_rsi_hard_patience",
            "lineage_dock_half_life", "lineage_dock_hard_cap",
            "lineage_effort_metric",
            "tool_parent_gate", "tool_parent_pareto_max", "tool_parent_stale_penalty",
            "wave_parents_from_run_only",
            "objective", "objective_prompt", "display_score",
            "backtrack_archive", "backtrack_score_threshold", "backtrack_max_similarity",
            "backtrack_max_size", "backtrack_max_per_scaffold", "backtrack_prefer_on_plateau",
            "backtrack_max_fraction",
            "global_backtrack", "global_backtrack_path", "global_backtrack_max_size",
            "use_experiment_memory",
            "pose_reports",
            "escape_budget_enabled", "escape_mode_allocation",
            "escape_mode_quality_top_fraction", "escape_min_explore_slots",
            "force_escape_rounds", "escape_force_default_rounds",
            "escape_phase_a_margin", "escape_min_lineages",
            "escape_anti_grease_qed_floor", "hard_ban_smarts",
            "escape_docking_budget", "escape_docking_batch_size", "escape_docking_min_rsi",
            "escape_soft_relative_to_frontier", "escape_frontier_horizon",
        }
        unknown_planner = set(planner_block) - allowed_planner
        if unknown_planner:
            raise ValueError(
                "Unknown planner configuration fields: "
                + ", ".join(sorted(unknown_planner))
            )
        if "reasoning_effort" in planner_block and planner_block["reasoning_effort"] not in {
            "low", "medium", "xhigh",
        }:
            raise ValueError("planner.reasoning_effort must be low, medium, or xhigh")
        if "enable_thinking" in planner_block:
            _flag(planner_block["enable_thinking"], "planner.enable_thinking")
        if "use_previous_critic" in planner_block:
            _flag(planner_block["use_previous_critic"], "planner.use_previous_critic")
        if "use_experiment_memory" in planner_block:
            _flag(planner_block["use_experiment_memory"], "planner.use_experiment_memory")
        if planner_block.get("use_previous_critic") and planner_block.get("critique") is not None:
            raise ValueError("Choose previous Critic feedback or a configured critique, not both")
        if planner_block.get("use_previous_critic") and not (data.get("evaluation") or {}).get("investigation"):
            raise ValueError("Previous Critic feedback requires evaluation.investigation")
        if "plateau_reseed" in planner_block:
            _flag(planner_block["plateau_reseed"], "planner.plateau_reseed")
        if "plateau_reseed_n" in planner_block:
            n_reseed = planner_block["plateau_reseed_n"]
            if type(n_reseed) is not int or n_reseed < 1:
                raise ValueError("planner.plateau_reseed_n must be a positive integer")
        if "plateau_reseed_max_similarity" in planner_block:
            sim = planner_block["plateau_reseed_max_similarity"]
            if type(sim) not in {int, float} or not 0 <= float(sim) <= 1:
                raise ValueError("planner.plateau_reseed_max_similarity must be in [0, 1]")
        if "cluster_basin_reseed" in planner_block:
            _flag(planner_block["cluster_basin_reseed"], "planner.cluster_basin_reseed")
        if "escape_budget_enabled" in planner_block:
            _flag(planner_block["escape_budget_enabled"], "planner.escape_budget_enabled")
        if "force_escape_rounds" in planner_block:
            n_force = planner_block["force_escape_rounds"]
            if type(n_force) is not int or n_force < 0:
                raise ValueError("planner.force_escape_rounds must be an integer >= 0")
        if "escape_docking_budget" in planner_block:
            esc_b = planner_block["escape_docking_budget"]
            if type(esc_b) is not int or esc_b < 1:
                raise ValueError("planner.escape_docking_budget must be a positive integer")
        if "escape_docking_batch_size" in planner_block:
            esc_s = planner_block["escape_docking_batch_size"]
            if type(esc_s) is not int or esc_s < 1:
                raise ValueError(
                    "planner.escape_docking_batch_size must be a positive integer"
                )
        if "escape_docking_min_rsi" in planner_block:
            min_rsi = planner_block["escape_docking_min_rsi"]
            if type(min_rsi) is not int or min_rsi < 0:
                raise ValueError("planner.escape_docking_min_rsi must be an integer >= 0")
        if "qed_plateau_followup_min_rsi" in planner_block:
            min_rsi = planner_block["qed_plateau_followup_min_rsi"]
            if type(min_rsi) is not int or min_rsi < 1:
                raise ValueError("planner.qed_plateau_followup_min_rsi must be a positive integer")
        if "qed_graphga_reserved_slots" in planner_block:
            slots = planner_block["qed_graphga_reserved_slots"]
            if type(slots) is not int or not 0 <= slots <= 4:
                raise ValueError("planner.qed_graphga_reserved_slots must be an integer from 0 to 4")
        if "qed_followup_max_docks_without_gain" in planner_block:
            dock_limit = planner_block["qed_followup_max_docks_without_gain"]
            if type(dock_limit) is not int or dock_limit < 0:
                raise ValueError("planner.qed_followup_max_docks_without_gain must be a nonnegative integer")
        if "escape_force_default_rounds" in planner_block:
            n_def = planner_block["escape_force_default_rounds"]
            if type(n_def) is not int or n_def < 1:
                raise ValueError("planner.escape_force_default_rounds must be a positive integer")
        if "escape_min_explore_slots" in planner_block:
            n_esc = planner_block["escape_min_explore_slots"]
            if type(n_esc) is not int or n_esc < 0:
                raise ValueError("planner.escape_min_explore_slots must be an integer >= 0")
        if "escape_mode_allocation" in planner_block:
            alloc = planner_block["escape_mode_allocation"]
            if not isinstance(alloc, dict) or not alloc:
                raise ValueError("planner.escape_mode_allocation must be a non-empty object")
            if set(alloc) - {"local", "diverse", "explore"}:
                raise ValueError(
                    "planner.escape_mode_allocation keys must be local, diverse, or explore"
                )
        if "crossover_enabled" in planner_block:
            _flag(planner_block["crossover_enabled"], "planner.crossover_enabled")
        if "crossover_on_plateau_only" in planner_block:
            _flag(
                planner_block["crossover_on_plateau_only"],
                "planner.crossover_on_plateau_only",
            )
        if "enum_edits_enabled" in planner_block:
            _flag(planner_block["enum_edits_enabled"], "planner.enum_edits_enabled")
        if "enum_edits_on_plateau_only" in planner_block:
            _flag(
                planner_block["enum_edits_on_plateau_only"],
                "planner.enum_edits_on_plateau_only",
            )
        if "enum_shrink_enabled" in planner_block:
            _flag(planner_block["enum_shrink_enabled"], "planner.enum_shrink_enabled")
        if "enum_grow_enabled" in planner_block:
            _flag(planner_block["enum_grow_enabled"], "planner.enum_grow_enabled")
        if "enum_edits_n" in planner_block:
            n_enum = planner_block["enum_edits_n"]
            if type(n_enum) is not int or n_enum < 1:
                raise ValueError("planner.enum_edits_n must be a positive integer")
        if "enum_edits_max_depth" in planner_block:
            depth = planner_block["enum_edits_max_depth"]
            if type(depth) is not int or depth < 1:
                raise ValueError("planner.enum_edits_max_depth must be a positive integer")
        if "enum_grow_me_dock_slots" in planner_block:
            slots = planner_block["enum_grow_me_dock_slots"]
            if type(slots) is not int or slots < 0:
                raise ValueError("planner.enum_grow_me_dock_slots must be a non-negative integer")
        if "enum_champion_grow_slots" in planner_block:
            cgs = planner_block["enum_champion_grow_slots"]
            if type(cgs) is not int or cgs < 0:
                raise ValueError(
                    "planner.enum_champion_grow_slots must be a non-negative integer"
                )
        if "champion_lineage_dock_slots" in planner_block:
            cds = planner_block["champion_lineage_dock_slots"]
            if type(cds) is not int or cds < 0:
                raise ValueError(
                    "planner.champion_lineage_dock_slots must be a non-negative integer"
                )
        if "champion_deplete_force_escape" in planner_block:
            _flag(
                planner_block["champion_deplete_force_escape"],
                "planner.champion_deplete_force_escape",
            )
        if "champion_deplete_escape_rsi" in planner_block:
            cdr = planner_block["champion_deplete_escape_rsi"]
            if type(cdr) is not int or cdr < 0:
                raise ValueError(
                    "planner.champion_deplete_escape_rsi must be an integer >= 0"
                )
        if "champion_stall_escape_rsi" in planner_block:
            csr = planner_block["champion_stall_escape_rsi"]
            if type(csr) is not int or csr < 0:
                raise ValueError(
                    "planner.champion_stall_escape_rsi must be an integer >= 0"
                )
        if "campaign_mode_enabled" in planner_block:
            _flag(planner_block["campaign_mode_enabled"], "planner.campaign_mode_enabled")
        if "campaign_enum_grow_me_dock_slots" in planner_block:
            cslots = planner_block["campaign_enum_grow_me_dock_slots"]
            if type(cslots) is not int or cslots < 1:
                raise ValueError(
                    "planner.campaign_enum_grow_me_dock_slots must be a positive integer"
                )
        if "campaign_min_rsi" in planner_block:
            crsi = planner_block["campaign_min_rsi"]
            if type(crsi) is not int or crsi < 1:
                raise ValueError("planner.campaign_min_rsi must be a positive integer")
        if "campaign_best_offset" in planner_block:
            coff = planner_block["campaign_best_offset"]
            if type(coff) not in {int, float} or float(coff) <= 0:
                raise ValueError("planner.campaign_best_offset must be a positive number")
        if "crossover_n" in planner_block:
            n_xover = planner_block["crossover_n"]
            if type(n_xover) is not int or n_xover < 1:
                raise ValueError("planner.crossover_n must be a positive integer")
        if "n_workers" in planner_block:
            n_w = planner_block["n_workers"]
            if type(n_w) is not int or not 1 <= n_w <= 32:
                raise ValueError("planner.n_workers must be an integer in 1..32")
        if "n_per_worker" in planner_block:
            n_pw = planner_block["n_per_worker"]
            if type(n_pw) is not int or not 1 <= n_pw <= 10:
                raise ValueError("planner.n_per_worker must be an integer in 1..10")
        n_workers_eff = int(planner_block.get("n_workers", 10))
        n_per_eff = int(planner_block.get("n_per_worker", 5))
        if n_workers_eff * n_per_eff > config.max_proposals:
            raise ValueError(
                "planner.n_workers * n_per_worker must be <= round.max_proposals "
                "(Designer topology must fit the proposal cap; BRICS fills the rest)"
            )
        if "niche_local_patience" in planner_block:
            patience = planner_block["niche_local_patience"]
            if type(patience) is not int or patience < 1:
                raise ValueError("planner.niche_local_patience must be a positive integer")
        if "niche_max_similarity_to_leader" in planner_block:
            niche_sim = planner_block["niche_max_similarity_to_leader"]
            if type(niche_sim) not in {int, float} or not 0 < float(niche_sim) <= 1:
                raise ValueError("planner.niche_max_similarity_to_leader must be in (0, 1]")
        if "qed_niche_slots" in planner_block:
            qed_slots = planner_block["qed_niche_slots"]
            if type(qed_slots) is not int or qed_slots < 0:
                raise ValueError("planner.qed_niche_slots must be an integer >= 0")
        if "qed_niche_floor" in planner_block:
            qed_floor = planner_block["qed_niche_floor"]
            if type(qed_floor) not in {int, float} or isinstance(qed_floor, bool) \
                    or not 0 < float(qed_floor) <= 1:
                raise ValueError("planner.qed_niche_floor must be in (0, 1]")
        if "diversity_niche_qed_floor" in planner_block \
                and planner_block["diversity_niche_qed_floor"] is not None:
            div_floor = planner_block["diversity_niche_qed_floor"]
            if type(div_floor) not in {int, float} or isinstance(div_floor, bool) \
                    or not 0 <= float(div_floor) <= 1:
                raise ValueError("planner.diversity_niche_qed_floor must be in [0, 1] or null")
        if "qed_partner_floor" in planner_block:
            partner_floor = planner_block["qed_partner_floor"]
            if type(partner_floor) not in {int, float} or isinstance(partner_floor, bool) \
                    or not 0 <= float(partner_floor) <= 1:
                raise ValueError("planner.qed_partner_floor must be in [0, 1]")
        if "anti_grease_qed_floor" in planner_block:
            grease_floor = planner_block["anti_grease_qed_floor"]
            if type(grease_floor) not in {int, float} or isinstance(grease_floor, bool) \
                    or not 0 <= float(grease_floor) <= 1:
                raise ValueError("planner.anti_grease_qed_floor must be in [0, 1]")
        if "escape_anti_grease_qed_floor" in planner_block:
            esc_grease = planner_block["escape_anti_grease_qed_floor"]
            if type(esc_grease) not in {int, float} or isinstance(esc_grease, bool) \
                    or not 0 <= float(esc_grease) <= 1:
                raise ValueError("planner.escape_anti_grease_qed_floor must be in [0, 1]")
        if "hard_ban_smarts" in planner_block:
            bans = planner_block["hard_ban_smarts"]
            if not isinstance(bans, list) or any(type(x) is not str or not x.strip() for x in bans):
                raise ValueError("planner.hard_ban_smarts must be a list of non-empty SMARTS strings")
        if "tool_parent_qed_floor" in planner_block \
                and planner_block["tool_parent_qed_floor"] is not None:
            tpf = planner_block["tool_parent_qed_floor"]
            if type(tpf) not in {int, float} or isinstance(tpf, bool) \
                    or not 0 <= float(tpf) <= 1:
                raise ValueError("planner.tool_parent_qed_floor must be in [0, 1] or null")
        if "tool_parent_qed_ceil" in planner_block \
                and planner_block["tool_parent_qed_ceil"] is not None:
            tpc = planner_block["tool_parent_qed_ceil"]
            if type(tpc) not in {int, float} or isinstance(tpc, bool) \
                    or not 0 <= float(tpc) <= 1:
                raise ValueError("planner.tool_parent_qed_ceil must be in [0, 1] or null")
        if "high_qed_leader_dock_slots" in planner_block:
            hq_slots = planner_block["high_qed_leader_dock_slots"]
            if type(hq_slots) is not int or hq_slots < 0:
                raise ValueError(
                    "planner.high_qed_leader_dock_slots must be an integer >= 0"
                )
        if "high_qed_brics_dock_slots" in planner_block:
            hq_brics = planner_block["high_qed_brics_dock_slots"]
            if type(hq_brics) is not int or hq_brics < 0:
                raise ValueError(
                    "planner.high_qed_brics_dock_slots must be an integer >= 0"
                )
        if "high_qed_min_parent_similarity" in planner_block:
            hq_sim = planner_block["high_qed_min_parent_similarity"]
            if type(hq_sim) not in {int, float} or isinstance(hq_sim, bool) \
                    or not 0.0 <= float(hq_sim) <= 1.0:
                raise ValueError(
                    "planner.high_qed_min_parent_similarity must be in [0, 1]"
                )
        if "crossover_qed_bridge" in planner_block:
            _flag(planner_block["crossover_qed_bridge"], "planner.crossover_qed_bridge")
        if "max_locals_on_leader_scaffold" in planner_block:
            max_locals = planner_block["max_locals_on_leader_scaffold"]
            if type(max_locals) is not int or max_locals < 0:
                raise ValueError(
                    "planner.max_locals_on_leader_scaffold must be an integer >= 0"
                )
        if "wave_parents_from_run_only" in planner_block:
            _flag(
                planner_block["wave_parents_from_run_only"],
                "planner.wave_parents_from_run_only",
            )
        if "incubate_enabled" in planner_block:
            _flag(planner_block["incubate_enabled"], "planner.incubate_enabled")
        if "incubate_reserved_local_seats" in planner_block:
            n_inc = planner_block["incubate_reserved_local_seats"]
            if type(n_inc) is not int or n_inc < 0:
                raise ValueError(
                    "planner.incubate_reserved_local_seats must be an integer >= 0"
                )
        if "incubate_max_parents" in planner_block:
            n_par = planner_block["incubate_max_parents"]
            if type(n_par) is not int or n_par < 1:
                raise ValueError("planner.incubate_max_parents must be a positive integer")
        if "incubate_ttl_rounds" in planner_block:
            n_ttl = planner_block["incubate_ttl_rounds"]
            if type(n_ttl) is not int or n_ttl < 1:
                raise ValueError("planner.incubate_ttl_rounds must be a positive integer")
        for _f_name in ("incubate_dock_ceil", "incubate_f_margin"):
            if _f_name in planner_block:
                val = planner_block[_f_name]
                if type(val) not in {int, float} or isinstance(val, bool):
                    raise ValueError(f"planner.{_f_name} must be a number")
        if "incubate_qed_floor" in planner_block:
            qf = planner_block["incubate_qed_floor"]
            if type(qf) not in {int, float} or isinstance(qf, bool) or not 0.0 <= float(qf) <= 1.0:
                raise ValueError("planner.incubate_qed_floor must be in [0, 1]")
        if "mcts_enabled" in planner_block:
            _flag(planner_block["mcts_enabled"], "planner.mcts_enabled")
        if "mcts_explore_c" in planner_block:
            c = planner_block["mcts_explore_c"]
            if type(c) not in {int, float} or isinstance(c, bool) or float(c) <= 0:
                raise ValueError("planner.mcts_explore_c must be > 0")
        if "mcts_dock_leaf_n" in planner_block:
            n_leaf = planner_block["mcts_dock_leaf_n"]
            if type(n_leaf) is not int or n_leaf < 0:
                raise ValueError("planner.mcts_dock_leaf_n must be an integer >= 0")
        if "mcts_explore_reserve_frac" in planner_block:
            erf = planner_block["mcts_explore_reserve_frac"]
            if (
                type(erf) not in {int, float}
                or isinstance(erf, bool)
                or not 0.0 <= float(erf) <= 1.0
            ):
                raise ValueError("planner.mcts_explore_reserve_frac must be in [0, 1]")
        if "mcts_reward_baseline" in planner_block and planner_block["mcts_reward_baseline"] is not None:
            mrb = planner_block["mcts_reward_baseline"]
            if type(mrb) not in {int, float} or isinstance(mrb, bool):
                raise ValueError("planner.mcts_reward_baseline must be a number or null")
        if "mcts_macro_enabled" in planner_block:
            _flag(planner_block["mcts_macro_enabled"], "planner.mcts_macro_enabled")
        if "mcts_escape_rsi" in planner_block:
            er = planner_block["mcts_escape_rsi"]
            if type(er) is not int or er < 0:
                raise ValueError("planner.mcts_escape_rsi must be an integer >= 0")
        if "mcts_reseed_rsi" in planner_block:
            rr = planner_block["mcts_reseed_rsi"]
            if type(rr) is not int or rr < 0:
                raise ValueError("planner.mcts_reseed_rsi must be an integer >= 0")
        if "mcts_macro_global_grace" in planner_block:
            mg = planner_block["mcts_macro_global_grace"]
            if type(mg) is not int or mg < 0:
                raise ValueError("planner.mcts_macro_global_grace must be an integer >= 0")
        if "mcts_escape_sticky_rounds" in planner_block:
            esr = planner_block["mcts_escape_sticky_rounds"]
            if type(esr) is not int or esr < 1:
                raise ValueError(
                    "planner.mcts_escape_sticky_rounds must be an integer >= 1"
                )
        if "mcts_escape_landing_cooldown" in planner_block:
            elc = planner_block["mcts_escape_landing_cooldown"]
            if type(elc) is not int or elc < 0:
                raise ValueError(
                    "planner.mcts_escape_landing_cooldown must be an integer >= 0"
                )
        if "mcts_escape_fail_latch" in planner_block:
            _flag(
                planner_block["mcts_escape_fail_latch"],
                "planner.mcts_escape_fail_latch",
            )
        if "mcts_escape_credit_margin" in planner_block:
            ecm = planner_block["mcts_escape_credit_margin"]
            if not isinstance(ecm, (int, float)) or float(ecm) < 0:
                raise ValueError(
                    "planner.mcts_escape_credit_margin must be a number >= 0"
                )
        if "parent_board_enabled" in planner_block:
            _flag(planner_block["parent_board_enabled"], "planner.parent_board_enabled")
        if "focus_parent_dock_slots" in planner_block:
            fpds = planner_block["focus_parent_dock_slots"]
            if type(fpds) is not int or isinstance(fpds, bool) or fpds < 0:
                raise ValueError(
                    "planner.focus_parent_dock_slots must be a non-negative integer"
                )
        if "parent_board_max_rows" in planner_block:
            pbm = planner_block["parent_board_max_rows"]
            if type(pbm) is not int or pbm < 1:
                raise ValueError("planner.parent_board_max_rows must be an integer >= 1")
        if "parent_board_focus_k" in planner_block:
            pbk = planner_block["parent_board_focus_k"]
            if type(pbk) is not int or pbk < 1:
                raise ValueError("planner.parent_board_focus_k must be an integer >= 1")
        if "allocation_memory_enabled" in planner_block:
            _flag(
                planner_block["allocation_memory_enabled"],
                "planner.allocation_memory_enabled",
            )
        if "allocation_memory_max_rows" in planner_block:
            amr = planner_block["allocation_memory_max_rows"]
            if type(amr) is not int or amr < 1:
                raise ValueError(
                    "planner.allocation_memory_max_rows must be an integer >= 1"
                )
        if "lineage_rsi_half_life" in planner_block and planner_block["lineage_rsi_half_life"] is not None:
            hl = planner_block["lineage_rsi_half_life"]
            if type(hl) not in {int, float} or isinstance(hl, bool) or float(hl) <= 0:
                raise ValueError("planner.lineage_rsi_half_life must be > 0 or null")
        if "lineage_rsi_hard_patience" in planner_block:
            hp = planner_block["lineage_rsi_hard_patience"]
            if type(hp) is not int or hp < 1:
                raise ValueError(
                    "planner.lineage_rsi_hard_patience must be a positive integer"
                )
        if "objective" in planner_block:
            if not isinstance(planner_block["objective"], str) or not planner_block["objective"].strip():
                raise ValueError("planner.objective must be a non-empty string")
        if "objective_prompt" in planner_block and planner_block["objective_prompt"] is not None:
            if not isinstance(planner_block["objective_prompt"], str):
                raise ValueError("planner.objective_prompt must be a string or null")
        if "display_score" in planner_block and planner_block["display_score"] is not None:
            if planner_block["display_score"] not in {"docking", "f2_qed_pen"}:
                raise ValueError("planner.display_score must be docking or f2_qed_pen")
        if "pose_reports" in planner_block and planner_block["pose_reports"] is not None:
            pose_block = planner_block["pose_reports"]
            if not isinstance(pose_block, dict):
                raise ValueError("planner.pose_reports must be an object")
            allowed_pose = {"enabled", "max_chars", "include_parent_delta"}
            if set(pose_block) - allowed_pose:
                raise ValueError("Unknown planner.pose_reports fields")
            if "enabled" in pose_block:
                _flag(pose_block["enabled"], "planner.pose_reports.enabled")
            if "max_chars" in pose_block:
                mc = pose_block["max_chars"]
                if type(mc) is not int or mc < 80:
                    raise ValueError("planner.pose_reports.max_chars must be an int >= 80")
            if "include_parent_delta" in pose_block:
                _flag(
                    pose_block["include_parent_delta"],
                    "planner.pose_reports.include_parent_delta",
                )
        if "backtrack_archive" in planner_block:
            _flag(planner_block["backtrack_archive"], "planner.backtrack_archive")
        if "global_backtrack" in planner_block:
            _flag(planner_block["global_backtrack"], "planner.global_backtrack")
        if "global_backtrack_path" in planner_block and planner_block["global_backtrack_path"] is not None:
            if not isinstance(planner_block["global_backtrack_path"], str) or not planner_block["global_backtrack_path"].strip():
                raise ValueError("planner.global_backtrack_path must be a non-empty string")
        if "global_backtrack_max_size" in planner_block:
            gsize = planner_block["global_backtrack_max_size"]
            if type(gsize) is not int or gsize < 1:
                raise ValueError("planner.global_backtrack_max_size must be a positive integer")
        if "backtrack_prefer_on_plateau" in planner_block:
            _flag(
                planner_block["backtrack_prefer_on_plateau"],
                "planner.backtrack_prefer_on_plateau",
            )
        if "backtrack_score_threshold" in planner_block:
            thr = planner_block["backtrack_score_threshold"]
            if type(thr) not in {int, float}:
                raise ValueError("planner.backtrack_score_threshold must be a number")
        if "backtrack_max_similarity" in planner_block:
            bsim = planner_block["backtrack_max_similarity"]
            if type(bsim) not in {int, float} or not 0 <= float(bsim) <= 1:
                raise ValueError("planner.backtrack_max_similarity must be in [0, 1]")
        if "backtrack_max_size" in planner_block:
            bsize = planner_block["backtrack_max_size"]
            if type(bsize) is not int or bsize < 1:
                raise ValueError("planner.backtrack_max_size must be a positive integer")
        if "backtrack_max_per_scaffold" in planner_block:
            bscaf = planner_block["backtrack_max_per_scaffold"]
            if type(bscaf) is not int or bscaf < 1:
                raise ValueError(
                    "planner.backtrack_max_per_scaffold must be a positive integer"
                )
        if "backtrack_max_fraction" in planner_block:
            bfrac = planner_block["backtrack_max_fraction"]
            if type(bfrac) not in {int, float} or not 0 <= float(bfrac) <= 1:
                raise ValueError("planner.backtrack_max_fraction must be in [0, 1]")
    # demo uses synthetic scores; live and fixed_live both use the saved model and DOCKSTRING.
    if mode == "demo":
        from .demo import DemoDocker, DemoPredictor
        from .docking import split_docking_config
        chemistry = RDKitChemistry(data.get("limits"))
        predictor, docker = DemoPredictor(), DemoDocker()
        _, dock_workers = split_docking_config(data.get("docking"))
        docker.max_workers = dock_workers
    elif mode in {"team", "team_fixed"}:
        from .team_scoring import ChempropPredictor, TeamChemistry
        from .docking import DockstringDocker, split_docking_config
        if config.target != "F2":
            raise ValueError("The team ChemProp adapter supports F2 only")
        scoring = dict(data["scoring"])
        for name in ("model_path", "metadata_path"):
            scoring[name] = relative(scoring[name])
        predictor = ChempropPredictor(**scoring)
        chemistry = TeamChemistry(data.get("limits"))
        dock_kwargs, dock_workers = split_docking_config(data.get("docking"))
        docker = DockstringDocker(target=config.target, seed=config.seed, **dock_kwargs)
        docker.max_workers = dock_workers
    else:
        from .docking import DockstringDocker, split_docking_config
        directory = relative(data["model_dir"])
        predictor = Week1Predictor(directory, config.target)
        chemistry = RDKitChemistry(data.get("limits"), directory / "molecules_and_splits.csv",
                                   fingerprint=predictor.settings)
        dock_kwargs, dock_workers = split_docking_config(data.get("docking"))
        docker = DockstringDocker(target=config.target, seed=config.seed, **dock_kwargs)
        docker.max_workers = dock_workers
    if mode in {"live", "team"}:
        # Only live mode calls NRP. The other modes load proposals from a local JSON file.
        from .generation import NRPGenerator
        generation = dict(data.get("generation", {}))
        # Accept the older explicit NRP field so existing local configs still work.
        if generation.pop("provider", "nrp") != "nrp":
            raise ValueError("Only NRP generation is supported")
        if mode == "team":
            from .team_generation import TeamGenerator
            generator = TeamGenerator(chemistry, **generation, env_file=env_file)
            if planner_block is not None:
                dataset_block = data.get("dockstring_dataset") or {}
                dataset_path = dataset_block.get("path")
                settings = {
                    "enabled": planner_block.get("enabled", True),
                    "model": planner_block.get("model", generation.get("model", "qwen3-small")),
                    "max_attempts": planner_block.get("max_attempts", 2),
                    "use_llm": planner_block.get("use_llm", False),
                    "max_rounds": planner_block.get("max_rounds", 10),
                    "soft_threshold": planner_block.get("soft_threshold"),
                    "critique": planner_block.get("critique"),
                    "use_previous_critic": planner_block.get("use_previous_critic", False),
                    "use_experiment_memory": planner_block.get("use_experiment_memory", False),
                    "reasoning_effort": planner_block.get("reasoning_effort", "low"),
                    "enable_thinking": planner_block.get("enable_thinking", False),
                    "plateau_reseed": planner_block.get("plateau_reseed", True),
                    "plateau_reseed_n": planner_block.get("plateau_reseed_n", 16),
                    "plateau_reseed_max_similarity": float(
                        planner_block.get("plateau_reseed_max_similarity", 0.55)
                    ),
                    "cluster_basin_reseed": planner_block.get(
                        "cluster_basin_reseed", True
                    ),
                    "reseed_qed_floor": float(
                        planner_block.get("reseed_qed_floor", 0.70)
                    ),
                    "reseed_qed_pen_weight": float(
                        planner_block.get("reseed_qed_pen_weight", 10.0)
                    ),
                    "reseed_force_dock_slots": int(
                        planner_block.get("reseed_force_dock_slots", 8)
                    ),
                    "crossover_enabled": planner_block.get("crossover_enabled", True),
                    "crossover_n": int(planner_block.get("crossover_n", 10)),
                    "crossover_max": int(
                        planner_block.get(
                            "crossover_max", planner_block.get("crossover_n", 10)
                        )
                    ),
                    "crossover_on_plateau_only": planner_block.get(
                        "crossover_on_plateau_only", True
                    ),
                    "enum_edits_enabled": planner_block.get(
                        "enum_edits_enabled", False
                    ),
                    "enum_edits_n": int(planner_block.get("enum_edits_n", 40)),
                    "enum_edits_max": int(
                        planner_block.get(
                            "enum_edits_max", planner_block.get("enum_edits_n", 40)
                        )
                    ),
                    "enum_edits_on_plateau_only": planner_block.get(
                        "enum_edits_on_plateau_only", False
                    ),
                    "enum_edits_max_depth": int(
                        planner_block.get("enum_edits_max_depth", 3)
                    ),
                    "enum_shrink_enabled": planner_block.get(
                        "enum_shrink_enabled", True
                    ),
                    "enum_grow_enabled": planner_block.get("enum_grow_enabled", True),
                    "enum_grow_me_dock_slots": int(
                        planner_block.get("enum_grow_me_dock_slots", 0)
                    ),
                    "enum_champion_grow_slots": int(
                        planner_block.get("enum_champion_grow_slots", 8)
                    ),
                    "champion_lineage_dock_slots": int(
                        planner_block.get("champion_lineage_dock_slots", 4)
                    ),
                    "champion_deplete_force_escape": bool(
                        planner_block.get("champion_deplete_force_escape", True)
                    ),
                    "champion_deplete_escape_rsi": int(
                        planner_block.get("champion_deplete_escape_rsi", 2)
                    ),
                    "champion_stall_escape_rsi": int(
                        planner_block.get("champion_stall_escape_rsi", 8)
                    ),
                    "max_tool_fraction": float(
                        planner_block.get("max_tool_fraction", 0.70)
                    ),
                    "reseed_max": int(
                        planner_block.get(
                            "reseed_max", planner_block.get("plateau_reseed_n", 16)
                        )
                    ),
                    "brics_replace_enabled": bool(
                        planner_block.get("brics_replace_enabled", False)
                    ),
                    "brics_replace_n": int(planner_block.get("brics_replace_n", 12)),
                    "brics_replace_max": int(
                        planner_block.get(
                            "brics_replace_max",
                            planner_block.get("brics_replace_n", 12),
                        )
                    ),
                    "brics_replace_on_plateau_only": bool(
                        planner_block.get("brics_replace_on_plateau_only", False)
                    ),
                    "mmp_edits_enabled": bool(
                        planner_block.get("mmp_edits_enabled", False)
                    ),
                    "mmp_edits_n": int(planner_block.get("mmp_edits_n", 20)),
                    "mmp_edits_max": int(
                        planner_block.get(
                            "mmp_edits_max", planner_block.get("mmp_edits_n", 20)
                        )
                    ),
                    "mmp_edits_on_plateau_only": bool(
                        planner_block.get("mmp_edits_on_plateau_only", False)
                    ),
                    "scaffold_hop_enabled": bool(
                        planner_block.get("scaffold_hop_enabled", False)
                    ),
                    "scaffold_hop_n": int(planner_block.get("scaffold_hop_n", 8)),
                    "scaffold_hop_max": int(
                        planner_block.get(
                            "scaffold_hop_max", planner_block.get("scaffold_hop_n", 8)
                        )
                    ),
                    "scaffold_hop_on_plateau_only": bool(
                        planner_block.get("scaffold_hop_on_plateau_only", True)
                    ),
                    "pose_filter_enabled": bool(
                        planner_block.get("pose_filter_enabled", False)
                    ),
                    "pose_filter_n": int(planner_block.get("pose_filter_n", 1)),
                    "pose_filter_max": int(
                        planner_block.get(
                            "pose_filter_max", planner_block.get("pose_filter_n", 1)
                        )
                    ),
                    "rxn_explore_enabled": bool(
                        planner_block.get("rxn_explore_enabled", False)
                    ),
                    "rxn_explore_n": int(planner_block.get("rxn_explore_n", 10)),
                    "rxn_explore_max": int(
                        planner_block.get(
                            "rxn_explore_max", planner_block.get("rxn_explore_n", 10)
                        )
                    ),
                    "ga_mutate_enabled": bool(
                        planner_block.get("ga_mutate_enabled", False)
                    ),
                    "ga_mutate_n": int(planner_block.get("ga_mutate_n", 12)),
                    "ga_mutate_max": int(
                        planner_block.get(
                            "ga_mutate_max", planner_block.get("ga_mutate_n", 12)
                        )
                    ),
                    "ga_mutate_on_plateau_only": bool(
                        planner_block.get("ga_mutate_on_plateau_only", False)
                    ),
                    "selfies_mutate_enabled": bool(
                        planner_block.get("selfies_mutate_enabled", False)
                    ),
                    "selfies_mutate_n": int(planner_block.get("selfies_mutate_n", 12)),
                    "selfies_mutate_max": int(
                        planner_block.get(
                            "selfies_mutate_max",
                            planner_block.get("selfies_mutate_n", 12),
                        )
                    ),
                    "selfies_mutate_on_plateau_only": bool(
                        planner_block.get("selfies_mutate_on_plateau_only", True)
                    ),
                    "aza_scan_enabled": bool(
                        planner_block.get("aza_scan_enabled", False)
                    ),
                    "aza_scan_n": int(planner_block.get("aza_scan_n", 16)),
                    "aza_scan_max": int(
                        planner_block.get(
                            "aza_scan_max", planner_block.get("aza_scan_n", 16)
                        )
                    ),
                    "aza_scan_on_plateau_only": bool(
                        planner_block.get("aza_scan_on_plateau_only", False)
                    ),
                    "halo_migrate_enabled": bool(
                        planner_block.get("halo_migrate_enabled", False)
                    ),
                    "halo_migrate_n": int(planner_block.get("halo_migrate_n", 16)),
                    "halo_migrate_max": int(
                        planner_block.get(
                            "halo_migrate_max",
                            planner_block.get("halo_migrate_n", 16),
                        )
                    ),
                    "halo_migrate_on_plateau_only": bool(
                        planner_block.get("halo_migrate_on_plateau_only", False)
                    ),
                    "ring_contract_enabled": bool(
                        planner_block.get("ring_contract_enabled", False)
                    ),
                    "ring_contract_n": int(planner_block.get("ring_contract_n", 16)),
                    "ring_contract_max": int(
                        planner_block.get(
                            "ring_contract_max",
                            planner_block.get("ring_contract_n", 16),
                        )
                    ),
                    "ring_contract_on_plateau_only": bool(
                        planner_block.get("ring_contract_on_plateau_only", False)
                    ),
                    "campaign_mode_enabled": bool(
                        planner_block.get("campaign_mode_enabled", False)
                    ),
                    "campaign_enum_grow_me_dock_slots": int(
                        planner_block.get("campaign_enum_grow_me_dock_slots", 24)
                    ),
                    "campaign_best_offset": float(
                        planner_block.get("campaign_best_offset", 0.5)
                    ),
                    "campaign_min_rsi": int(planner_block.get("campaign_min_rsi", 2)),
                    "escape_phase_a_margin": float(
                        planner_block.get("escape_phase_a_margin", 0.8)
                    ),
                    "escape_soft_relative_to_frontier": bool(
                        planner_block.get("escape_soft_relative_to_frontier", False)
                    ),
                    "escape_frontier_horizon": float(
                        planner_block.get("escape_frontier_horizon", 2.5)
                    ),
                    "novelty_rsi_start": int(
                        planner_block.get("novelty_rsi_start", 3)
                    ),
                    "novelty_rsi_full": int(
                        planner_block.get("novelty_rsi_full", 12)
                    ),
                    "novelty_rsi_max_weight": float(
                        planner_block.get("novelty_rsi_max_weight", 0.40)
                    ),
                    "n_workers": int(planner_block.get("n_workers", 10)),
                    "n_per_worker": int(planner_block.get("n_per_worker", 5)),
                    "niche_local_patience": int(
                        planner_block.get("niche_local_patience", 4)
                    ),
                    "niche_max_similarity_to_leader": float(
                        planner_block.get("niche_max_similarity_to_leader", 0.70)
                    ),
                    "qed_niche_slots": int(planner_block.get("qed_niche_slots", 0)),
                    "qed_niche_floor": float(planner_block.get("qed_niche_floor", 0.55)),
                    "diversity_niche_qed_floor": (
                        None
                        if planner_block.get("diversity_niche_qed_floor") is None
                        else float(planner_block["diversity_niche_qed_floor"])
                    ),
                    "crossover_qed_bridge": bool(
                        planner_block.get(
                            "crossover_qed_bridge",
                            planner_block.get("display_score") == "f2_qed_pen",
                        )
                    ),
                    "qed_partner_floor": float(planner_block.get("qed_partner_floor", 0.35)),
                    "anti_grease_qed_floor": float(
                        planner_block.get("anti_grease_qed_floor", 0.5)
                    ),
                    "tool_parent_qed_floor": (
                        None
                        if planner_block.get("tool_parent_qed_floor") is None
                        else float(planner_block["tool_parent_qed_floor"])
                    ),
                    "tool_parent_qed_ceil": (
                        None
                        if planner_block.get("tool_parent_qed_ceil") is None
                        else float(planner_block["tool_parent_qed_ceil"])
                    ),
                    "high_qed_leader_dock_slots": int(
                        planner_block.get("high_qed_leader_dock_slots", 0)
                    ),
                    "high_qed_brics_dock_slots": int(
                        planner_block.get("high_qed_brics_dock_slots", 0)
                    ),
                    "high_qed_min_parent_similarity": float(
                        planner_block.get("high_qed_min_parent_similarity", 0.6)
                    ),
                    "max_locals_on_leader_scaffold": int(
                        planner_block.get("max_locals_on_leader_scaffold", 2)
                    ),
                    "incubate_enabled": bool(
                        planner_block.get("incubate_enabled", False)
                    ),
                    "incubate_reserved_local_seats": int(
                        planner_block.get("incubate_reserved_local_seats", 0)
                    ),
                    "incubate_dock_ceil": float(
                        planner_block.get("incubate_dock_ceil", -9.5)
                    ),
                    "incubate_qed_floor": float(
                        planner_block.get("incubate_qed_floor", 0.75)
                    ),
                    "incubate_f_margin": float(
                        planner_block.get("incubate_f_margin", 0.5)
                    ),
                    "incubate_max_parents": int(
                        planner_block.get("incubate_max_parents", 4)
                    ),
                    "incubate_ttl_rounds": int(
                        planner_block.get("incubate_ttl_rounds", 3)
                    ),
                    "mcts_enabled": bool(planner_block.get("mcts_enabled", False)),
                    "mcts_explore_c": float(planner_block.get("mcts_explore_c", 1.4)),
                    "mcts_dock_leaf_n": int(planner_block.get("mcts_dock_leaf_n", 24)),
                    "mcts_explore_reserve_frac": float(
                        planner_block.get("mcts_explore_reserve_frac", 0.25)
                    ),
                    "mcts_reward_baseline": (
                        None
                        if planner_block.get("mcts_reward_baseline") is None
                        else float(planner_block["mcts_reward_baseline"])
                    ),
                    "mcts_macro_enabled": bool(
                        planner_block.get("mcts_macro_enabled", False)
                    ),
                    "mcts_escape_rsi": int(planner_block.get("mcts_escape_rsi", 3)),
                    "mcts_reseed_rsi": int(planner_block.get("mcts_reseed_rsi", 6)),
                    "mcts_macro_global_grace": int(
                        planner_block.get("mcts_macro_global_grace", 2)
                    ),
                    "mcts_escape_sticky_rounds": int(
                        planner_block.get("mcts_escape_sticky_rounds", 2)
                    ),
                    "mcts_escape_landing_cooldown": int(
                        planner_block.get("mcts_escape_landing_cooldown", 1)
                    ),
                    "mcts_escape_fail_latch": bool(
                        planner_block.get("mcts_escape_fail_latch", True)
                    ),
                    "mcts_escape_credit_margin": float(
                        planner_block.get("mcts_escape_credit_margin", 1.0)
                    ),
                    "parent_board_enabled": bool(
                        planner_block.get("parent_board_enabled", False)
                    ),
                    "parent_board_max_rows": int(
                        planner_block.get("parent_board_max_rows", 32)
                    ),
                    "parent_board_focus_k": int(
                        planner_block.get("parent_board_focus_k", 4)
                    ),
                    "focus_parent_dock_slots": int(
                        planner_block.get("focus_parent_dock_slots", 0)
                    ),
                    "near_miss_f_dock_slots": int(
                        planner_block.get("near_miss_f_dock_slots", 0)
                    ),
                    "near_miss_f_margin": float(
                        planner_block.get("near_miss_f_margin", 1.0)
                    ),
                    "diversify_near_miss_f_margin": float(
                        planner_block.get("diversify_near_miss_f_margin", 1.75)
                    ),
                    "escape_hop_min_rsi": int(
                        planner_block.get("escape_hop_min_rsi", 3)
                    ),
                    "escape_floor_dock_slots": int(
                        planner_block.get("escape_floor_dock_slots", 5)
                    ),
                    "hop_predicted_f_max_delta": float(
                        planner_block.get("hop_predicted_f_max_delta", 2.25)
                    ),
                    "other_murcko_f_dock_slots": int(
                        planner_block.get("other_murcko_f_dock_slots", 5)
                    ),
                    "other_murcko_f_margin": float(
                        planner_block.get("other_murcko_f_margin", 2.25)
                    ),
                    "same_murcko_dock_cap": int(
                        planner_block.get("same_murcko_dock_cap", 8)
                    ),
                    "near_miss_productive_min": int(
                        planner_block.get("near_miss_productive_min", 2)
                    ),
                    "near_miss_productive_margin": float(
                        planner_block.get("near_miss_productive_margin", 1.5)
                    ),
                    "plateau_escape_patience_rsi": int(
                        planner_block.get("plateau_escape_patience_rsi", 8)
                    ),
                    "plateau_deepen_max_rsi": int(
                        planner_block.get("plateau_deepen_max_rsi", 12)
                    ),
                    "stale_escape_floor_dock_slots": int(
                        planner_block.get("stale_escape_floor_dock_slots", 1)
                    ),
                    "deepen_escape_floor_dock_slots": int(
                        planner_block.get("deepen_escape_floor_dock_slots", 2)
                    ),
                    "deepen_focus_dock_slots": int(
                        planner_block.get("deepen_focus_dock_slots", 5)
                    ),
                    "deepen_near_miss_dock_slots": int(
                        planner_block.get("deepen_near_miss_dock_slots", 4)
                    ),
                    "deepen_family_f_dock_slots": int(
                        planner_block.get("deepen_family_f_dock_slots", 4)
                    ),
                    "deepen_champion_lineage_dock_slots": int(
                        planner_block.get(
                            "deepen_champion_lineage_dock_slots", 2
                        )
                    ),
                    "deepen_same_murcko_dock_cap": int(
                        planner_block.get("deepen_same_murcko_dock_cap", 12)
                    ),
                    "pivot_escape_floor_dock_slots": int(
                        planner_block.get("pivot_escape_floor_dock_slots", 8)
                    ),
                    "pivot_escape_hop_dock_slots": int(
                        planner_block.get("pivot_escape_hop_dock_slots", 6)
                    ),
                    "pivot_other_murcko_f_dock_slots": int(
                        planner_block.get("pivot_other_murcko_f_dock_slots", 6)
                    ),
                    "pivot_same_murcko_dock_cap": int(
                        planner_block.get("pivot_same_murcko_dock_cap", 4)
                    ),
                    "pivot_hop_predicted_f_max_delta": float(
                        planner_block.get("pivot_hop_predicted_f_max_delta", 4.0)
                    ),
                    "escape_merge_priority": bool(
                        planner_block.get("escape_merge_priority", True)
                    ),
                    "escape_merge_reserve_slots": int(
                        planner_block.get("escape_merge_reserve_slots", 24)
                    ),
                    "champion_family_f_dock_slots": int(
                        planner_block.get("champion_family_f_dock_slots", 4)
                    ),
                    "champion_family_f_margin": float(
                        planner_block.get("champion_family_f_margin", 1.25)
                    ),
                    "diversify_focus_dock_slots": int(
                        planner_block.get("diversify_focus_dock_slots", 2)
                    ),
                    "diversify_near_miss_dock_slots": int(
                        planner_block.get("diversify_near_miss_dock_slots", 2)
                    ),
                    "diversify_family_f_dock_slots": int(
                        planner_block.get("diversify_family_f_dock_slots", 2)
                    ),
                    "diversify_champion_lineage_dock_slots": int(
                        planner_block.get(
                            "diversify_champion_lineage_dock_slots", 1
                        )
                    ),
                    "qed_pen_weight": float(
                        planner_block.get("qed_pen_weight", 10.0)
                    ),
                    "qed_polish_rounds": int(
                        planner_block.get("qed_polish_rounds", 6)
                    ),
                    "qed_plateau_followup": _flag(
                        planner_block.get("qed_plateau_followup", False), "planner.qed_plateau_followup"
                    ),
                    "qed_plateau_followup_min_rsi": planner_block.get("qed_plateau_followup_min_rsi"),
                    "qed_graphga_escape": _flag(planner_block.get("qed_graphga_escape", False), "planner.qed_graphga_escape"),
                    "qed_graphga_reserved_slots": planner_block.get("qed_graphga_reserved_slots", 2),
                    "qed_followup_max_docks_without_gain": planner_block.get("qed_followup_max_docks_without_gain", 0),
                    "qed_chemprop_overflow_probes": _flag(
                        planner_block.get("qed_chemprop_overflow_probes", False), "planner.qed_chemprop_overflow_probes"
                    ),
                    "qed_plateau_high_qed_probe": _flag(
                        planner_block.get("qed_plateau_high_qed_probe", False), "planner.qed_plateau_high_qed_probe"
                    ),
                    "qed_plateau_near_hit_trial": _flag(
                        planner_block.get("qed_plateau_near_hit_trial", False), "planner.qed_plateau_near_hit_trial"
                    ),
                    "qed_escape_coverage_probe": _flag(
                        planner_block.get("qed_escape_coverage_probe", False), "planner.qed_escape_coverage_probe"
                    ),
                    "qed_scaffold_redesign": _flag(
                        planner_block.get("qed_scaffold_redesign", False), "planner.qed_scaffold_redesign"
                    ),
                    "best_f_pin_rsi": int(
                        planner_block.get("best_f_pin_rsi", 12)
                    ),
                    "qed_recovery_ttl": int(
                        planner_block.get("qed_recovery_ttl", 3)
                    ),
                    "diversify_focus_max_delta_f": float(
                        planner_block.get("diversify_focus_max_delta_f", 1.25)
                    ),
                    "allocation_memory_enabled": bool(
                        planner_block.get("allocation_memory_enabled", False)
                    ),
                    "allocation_memory_max_rows": int(
                        planner_block.get("allocation_memory_max_rows", 8)
                    ),
                    "lineage_rsi_half_life": (
                        None
                        if planner_block.get("lineage_rsi_half_life") is None
                        else float(planner_block["lineage_rsi_half_life"])
                    ),
                    "lineage_rsi_hard_patience": int(
                        planner_block.get("lineage_rsi_hard_patience", 20)
                    ),
                    "lineage_dock_half_life": (
                        None
                        if planner_block.get("lineage_dock_half_life") is None
                        else float(planner_block["lineage_dock_half_life"])
                    ),
                    "lineage_dock_hard_cap": int(
                        planner_block.get("lineage_dock_hard_cap", 64)
                    ),
                    "lineage_effort_metric": str(
                        planner_block.get("lineage_effort_metric", "n_docked")
                        or "n_docked"
                    ),
                    "objective": str(
                        planner_block.get("objective", "strong_diverse_lineages")
                    ),
                    "objective_prompt": planner_block.get("objective_prompt"),
                    "display_score": planner_block.get("display_score"),
                    "escape_budget_enabled": bool(
                        planner_block.get("escape_budget_enabled", True)
                    ),
                    "escape_mode_allocation": (
                        dict(planner_block["escape_mode_allocation"])
                        if isinstance(planner_block.get("escape_mode_allocation"), dict)
                        else {"local": 0.5, "explore": 0.5}
                    ),
                    "escape_mode_quality_top_fraction": (
                        dict(planner_block["escape_mode_quality_top_fraction"])
                        if isinstance(
                            planner_block.get("escape_mode_quality_top_fraction"), dict
                        )
                        else None
                    ),
                    "escape_min_explore_slots": int(
                        planner_block.get("escape_min_explore_slots", 4)
                    ),
                    "force_escape_rounds": int(
                        planner_block.get("force_escape_rounds", 0)
                    ),
                    "escape_force_default_rounds": int(
                        planner_block.get("escape_force_default_rounds", 5)
                    ),
                    "escape_phase_a_margin": float(
                        planner_block.get("escape_phase_a_margin", 0.8)
                    ),
                    "escape_min_lineages": int(
                        planner_block.get("escape_min_lineages", 3)
                    ),
                    "escape_soft_relative_to_frontier": bool(
                        planner_block.get("escape_soft_relative_to_frontier", False)
                    ),
                    "escape_frontier_horizon": float(
                        planner_block.get("escape_frontier_horizon", 2.5)
                    ),
                    "escape_anti_grease_qed_floor": (
                        None
                        if planner_block.get("escape_anti_grease_qed_floor") is None
                        else float(planner_block["escape_anti_grease_qed_floor"])
                    ),
                    "escape_docking_budget": (
                        None
                        if planner_block.get("escape_docking_budget") is None
                        else int(planner_block["escape_docking_budget"])
                    ),
                    "escape_docking_batch_size": (
                        None
                        if planner_block.get("escape_docking_batch_size") is None
                        else int(planner_block["escape_docking_batch_size"])
                    ),
                    "escape_docking_min_rsi": planner_block.get("escape_docking_min_rsi", 0),
                    "hard_ban_smarts": (
                        list(planner_block["hard_ban_smarts"])
                        if isinstance(planner_block.get("hard_ban_smarts"), list)
                        else None
                    ),
                    "pose_reports": (
                        {
                            "enabled": bool(
                                (planner_block.get("pose_reports") or {}).get(
                                    "enabled", False
                                )
                            ),
                            "max_chars": int(
                                (planner_block.get("pose_reports") or {}).get(
                                    "max_chars", 600
                                )
                            ),
                            "include_parent_delta": bool(
                                (planner_block.get("pose_reports") or {}).get(
                                    "include_parent_delta", True
                                )
                            ),
                        }
                        if isinstance(planner_block.get("pose_reports"), dict)
                        else {"enabled": False, "max_chars": 600, "include_parent_delta": True}
                    ),
                    "backtrack_archive": planner_block.get("backtrack_archive", True),
                    "backtrack_score_threshold": float(
                        planner_block.get("backtrack_score_threshold", -11.0)
                    ),
                    "backtrack_max_similarity": float(
                        planner_block.get("backtrack_max_similarity", 0.55)
                    ),
                    "backtrack_max_size": int(
                        planner_block.get("backtrack_max_size", 32)
                    ),
                    "backtrack_max_per_scaffold": int(
                        planner_block.get("backtrack_max_per_scaffold", 1)
                    ),
                    "backtrack_prefer_on_plateau": planner_block.get(
                        "backtrack_prefer_on_plateau", True
                    ),
                    "backtrack_max_fraction": float(
                        planner_block.get("backtrack_max_fraction", 0.5)
                    ),
                    "global_backtrack": planner_block.get("global_backtrack", True),
                    "global_backtrack_path": (
                        str(relative(planner_block["global_backtrack_path"]))
                        if planner_block.get("global_backtrack_path")
                        else str(relative("../data/f2_global_backtrack.json"))
                    ),
                    "global_backtrack_max_size": int(
                        planner_block.get("global_backtrack_max_size", 64)
                    ),
                    "dockstring_dataset_path": (
                        str(relative(dataset_path)) if dataset_path else None
                    ),
                    "cluster_split_path": (
                        str(relative(dataset_block["cluster_split_path"]))
                        if dataset_block.get("cluster_split_path")
                        else None
                    ),
                    "basin_index_path": (
                        str(relative(dataset_block["basin_index_path"]))
                        if dataset_block.get("basin_index_path")
                        else None
                    ),
                }
                generator.planner_settings = settings
                # Portfolio dock scores for planner elite merge (not part of locked signature).
                analysis_block = data.get("analysis") or {}
                seed_scores_file = analysis_block.get("seed_scores_file")
                if seed_scores_file:
                    from docking_selection.analysis import load_known_scores

                    generator.known_seed_scores = load_known_scores(
                        relative(seed_scores_file),
                        target=config.target,
                        metric=optimization_metric,
                    )
                else:
                    generator.known_seed_scores = None
                if settings["enabled"]:
                    generator.allow_partial = True
                    # Keep path out of the locked signature; only policy knobs.
                    # Adaptive strategist knobs are runtime-only (policy_epoch) so
                    # mid-run stance/knob deltas do not break resume.
                    from strategy_planner.strategist import ADAPTIVE_SIGNATURE_KEYS

                    exclude = {
                        "critique",
                        "dockstring_dataset_path",
                        "cluster_split_path",
                        "basin_index_path",
                        "escape_docking_min_rsi",
                        "qed_plateau_followup",
                        "qed_plateau_followup_min_rsi",
                        "qed_graphga_escape",
                        "qed_graphga_reserved_slots",
                        "qed_followup_max_docks_without_gain",
                        "qed_chemprop_overflow_probes",
                        *ADAPTIVE_SIGNATURE_KEYS,
                    }
                    sig_planner = {
                        k: settings[k] for k in settings if k not in exclude
                    }
                    if not settings["qed_plateau_high_qed_probe"]:
                        sig_planner.pop("qed_plateau_high_qed_probe")
                    if not settings["qed_plateau_near_hit_trial"]:
                        sig_planner.pop("qed_plateau_near_hit_trial")
                    if not settings["qed_escape_coverage_probe"]:
                        sig_planner.pop("qed_escape_coverage_probe")
                    if not settings["qed_scaffold_redesign"]:
                        sig_planner.pop("qed_scaffold_redesign")
                    sig_planner["policy_epoch"] = 1
                    generator.signature = {**generator.signature, "allow_partial": True,
                                           "planner": sig_planner}
        else:
            generator = NRPGenerator(**generation, limits=chemistry.limits, env_file=env_file)
    else:
        generator = FixedGenerator(json.loads(relative(data["proposals_file"]).read_text()))
    # Both model paths use the same selector, docking budget, state, and reporting.
    potency = None
    if "potency" in data:
        block = data["potency"]
        if (not isinstance(block, dict) or set(block) != {"model_dir"}
                or not isinstance(block["model_dir"], str) or not block["model_dir"].strip()):
            raise ValueError("potency must contain a non-empty model_dir path")
        if config.target != "F2":
            raise ValueError("Potency supports human thrombin (F2) only")
        from .potency import PotencyPredictor
        potency = PotencyPredictor(relative(block["model_dir"]))
    evaluation = None
    if "evaluation" in data:
        from .evaluation import build_evaluator
        planner_block = data.get("planner") or {}
        evaluation = build_evaluator(
            data["evaluation"],
            potency=potency,
            env_file=env_file,
            base_dir=path.parent,
            planner_objective=planner_block.get("objective"),
            planner_objective_prompt=planner_block.get("objective_prompt"),
            display_score=planner_block.get("display_score"),
            api_key_env=getattr(generator, "api_key_env", "NRP_LLM_API_KEY"),
        )
    components = Components(
        generator,
        chemistry,
        predictor,
        _build_selector(data, config, chemistry, relative),
        docker,
        potency,
        evaluation,
        optimization_metric,
    )
    return config, components, relative(data.get("output_root", "../runs"))


def _fresh_run(config, root):
    """Keep settings, but start round 1 with independent state and a new docking budget."""
    while True:
        run_id = f"{config.run_id[:67]}_{uuid4().hex[:12]}"
        if not (root / run_id).exists():
            return replace(config, run_id=run_id, round_id=1)


def _resume_command(args, config):
    """Use the chosen ID, never --new-run, so recovery cannot launch another experiment."""
    command = [sys.executable, "-m", "workflow_controller", "--config", args.config,
               "--run-id", config.run_id, "--round-id", str(config.round_id), "--no-input"]
    if args.env_file:
        command.extend(["--env-file", args.env_file])
    return shlex.join(command)


def _execute(args, output, *, fresh=False):
    """Run once; restore diagnostic streams before the terminal asks for another batch."""
    directory = diagnostics = summary = report = issue = config = components = None
    analysis_failed, exit_code = False, 1
    recovery = "Rerun the same command"
    try:
        with capture_diagnostics(enabled=not args.verbose) as diagnostics:
            output.setup()
            config, components, root = load_config(args.config, args.env_file)
            if fresh:
                config = _fresh_run(config, root)
            else:
                config = replace(config, run_id=config.run_id if args.run_id is None else args.run_id,
                                 round_id=config.round_id if args.round_id is None else args.round_id)
            directory = root / config.run_id / f"round_{config.round_id:03d}"
            analysis = load_analysis(args.config, config, components)
            if fresh or args.run_id or args.round_id is not None:
                output.console.print("To load or resume this experiment:", style="dim")
                output.console.print(_resume_command(args, config), style="dim", soft_wrap=True)
                recovery = "Use the load/resume command above"
            if analysis is not None:
                output.enable_analysis()
            if components.evaluation is not None:
                output.enable_evaluation(critic=components.evaluation.critic is not None)
            summary = run_round(config, components, root, progress=output)
            exit_code = 0 if summary["status"] == "completed" else 2
            if analysis is not None:
                from docking_selection.analysis import write_round_analysis
                output.event("Analysis: building reports from saved results...", kind="analysis",
                             state="running", detail="building reports from saved results")
                started = time.monotonic()
                try:
                    report = write_round_analysis(root / config.run_id, config.round_id, **analysis)
                except Exception as exc:
                    elapsed = time.monotonic() - started
                    output.event("Analysis: failed.", kind="analysis", state="failed",
                                 detail=type(exc).__name__, seconds=elapsed)
                    analysis_failed, exit_code = True, 1
                    issue = (f"Round {summary['status']} and saved, but the analysis step failed ({type(exc).__name__}: {exc}). "
                             f"{recovery} to retry only the analysis; nothing is generated, predicted, or docked again.")
                else:
                    elapsed = time.monotonic() - started
                    output.event(f"Analysis: finished in {elapsed:.1f}s.", kind="analysis",
                                 state="done", detail="3 reports saved", seconds=elapsed)
    except KeyboardInterrupt:
        issue = f"Interrupted. {recovery} to recover saved progress."
        analysis_failed = summary is not None
        exit_code = 130
    except Exception as exc:
        # API exceptions are already redacted by their adapter.
        issue = f"{type(exc).__name__}: {exc}"
        analysis_failed = summary is not None
        exit_code = 1
    finally:
        output.stop()
    try:
        log = save_diagnostics(diagnostics, directory)
    except OSError:
        log = diagnostics  # Keep the temporary log if the destination is not writable.
    if issue:
        output.error(issue)
    if summary is not None:
        output.finish(summary, directory, analysis=report, analysis_failed=analysis_failed, log=log)
    elif log:
        output.console.print(f"Diagnostics: {log}")
    return exit_code, config, components


def main():
    parser = argparse.ArgumentParser(description="Execute or resume a molecular evaluation round")
    parser.add_argument("--config", required=True, help="JSON configuration; paths are relative to its directory")
    parser.add_argument("--env-file", help="Optional dotenv path; reads only NRP_LLM_API_KEY")
    run = parser.add_mutually_exclusive_group()
    run.add_argument("--new-run", action="store_true", help="Start round 1 with a fresh run ID and docking budget")
    run.add_argument("--run-id", help="Override the configured run ID (load/resume if it already exists)")
    parser.add_argument("--round-id", type=int, help="Override the configured round number when loading/resuming")
    parser.add_argument("--no-input", action="store_true", help="Exit after results without the interactive next-action menu")
    display = parser.add_mutually_exclusive_group()
    display.add_argument("--verbose", action="store_true", help="Show detailed progress and raw library diagnostics")
    display.add_argument("--json", action="store_true", help="Write only the summary JSON to stdout (diagnostics go to a log)")
    args = parser.parse_args()
    if args.new_run and args.round_id is not None:
        parser.error("--new-run starts at round 1; do not combine it with --round-id")
    with terminal_stream() as stream:
        interactive = not (args.json or args.no_input) and all(
            handle.isatty() for handle in (sys.stdin, sys.stdout, stream))
        fresh = args.new_run
        while True:
            output = TerminalOutput(stream, verbose=args.verbose, json_output=args.json)
            exit_code, config, components = _execute(args, output, fresh=fresh)
            if exit_code or not interactive or not output.next_batch(config, components.generator.signature):
                return exit_code
            fresh = True


if __name__ == "__main__":
    raise SystemExit(main())
