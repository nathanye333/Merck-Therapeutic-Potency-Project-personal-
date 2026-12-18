"""Campaign-level meta-harness: score runs, propose config patches, keep/revert."""

from meta_harness.context import build_campaign_diagnosis, window_summaries
from meta_harness.offline_wave import (
    DEFAULT_PROMOTE_THRESHOLD,
    RECIPE_NAMES,
    dock_queue_content_hash,
    expand_wave_candidates,
    filter_dock_queue,
    keeps_me_and_fluorines,
    run_offline_wave,
    validate_wave_spec,
)
from meta_harness.patch import (
    AUTO_PLANNER_KEYS,
    AUTO_SELECTION_KEYS,
    META_DECISIONS,
    SUGGESTION_PATHS,
    apply_auto_patch,
    extract_whitelisted_excerpt,
    parse_meta_response,
    validate_auto_patch,
)
from meta_harness.repair import repair_config_constraints
from meta_harness.score import (
    campaign_score_from_run,
    is_better,
    passes_diversity_gate,
    top5pct_mean,
)

__all__ = [
    "AUTO_PLANNER_KEYS",
    "AUTO_SELECTION_KEYS",
    "DEFAULT_PROMOTE_THRESHOLD",
    "META_DECISIONS",
    "RECIPE_NAMES",
    "SUGGESTION_PATHS",
    "apply_auto_patch",
    "build_campaign_diagnosis",
    "campaign_score_from_run",
    "dock_queue_content_hash",
    "expand_wave_candidates",
    "extract_whitelisted_excerpt",
    "filter_dock_queue",
    "is_better",
    "keeps_me_and_fluorines",
    "parse_meta_response",
    "passes_diversity_gate",
    "repair_config_constraints",
    "run_offline_wave",
    "top5pct_mean",
    "validate_auto_patch",
    "validate_wave_spec",
    "window_summaries",
]
