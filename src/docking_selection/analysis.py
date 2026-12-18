"""Turn one round of docking results into the facts the Critic and Planner consume.

Code computes and the LLMs interpret: this module never judges *why* a molecule improved, it
reports what happened (ranking, improvement over the run-best, over each parent and over the known
seeds, elite changes, funnel, similarity, diversity, novelty, success, surrogate agreement, cost) with
every denominator stated and every caveat listed in ``notes``.

The analysis is as-of ``round_id``: records from later rounds are ignored, so re-analyzing an
old round after the run has moved on reproduces exactly what was known then. Scores are
computational proxies, never experimental potency.

Two kinds of known scores can stand in for a parent that was never docked in this run: an exact hit in
the DOCKSTRING dataset and a ``known_scores`` mapping (what ``python -m docking_selection seeds`` printed).
Both come from the dataset's docking, which used a different seed and toolchain, so they are labelled
``dockstring_dataset`` and reported separately from in-run baselines wherever they could be mixed.
"""
from __future__ import annotations

from collections.abc import Mapping
import csv
from dataclasses import dataclass, field
import hashlib
import io
import json
import math
import os
from pathlib import Path
import sqlite3

from rdkit import DataStructs

from .bridge import FINISHED_STATUSES, RunData, read_run
from .fingerprints import Fingerprinter, goodness, improvement, require_finite, tanimoto
from .metrics import (
    BASELINE_SOURCES, diversity_metrics, funnel_metrics, mode_scorecard, novelty_metrics,
    parent_improvement_metrics, rounded, scaffold_scorecard, similarity_metrics, success_metrics,
    surrogate_agreement, valid_unique_novelty)
from .provenance import mode_for, provenance_lookup
from .ranking import EliteConfig, archive_transition, order_key, rank_records, validated_records

SCHEMA_VERSION = 1
ANALYSIS_FILE = "docking_analysis.json"
RANKING_FILE = "docking_ranking.csv"
ELITES_FILE = "elites.json"
# New columns are appended so that readers of the original fifteen keep their positions.
RANKING_COLUMNS = ("rank", "candidate_id", "smiles", "score", "mode", "seed_id", "parent_id", "predicted_score",
                   "baseline_score", "baseline_source", "parent_improvement", "elite", "novel",
                   "run_percentile", "dataset_top_fraction", "parent_smiles", "parent_similarity",
                   "nearest_seed_id", "nearest_seed_similarity", "hypothesis")
HYPOTHESIS_LIMIT = 500
KNOWN_SCORE_UNITS = "kcal/mol"
KNOWN_SCORE_DIRECTION = "minimize"
DATASET_NOTE = ("DOCKSTRING dataset scores share the kcal/mol scale but were generated with a different seed, "
                "pH handling and toolchain than this run's docking, so dataset baselines and top-fraction "
                "values are approximate context, not like-for-like measurements.")
PROXY_NOTE = "Scores are computational proxies (ChemProp predictions and DOCKSTRING docking), not experimental potency."
NO_THRESHOLD_NOTE = ("No elite score threshold was declared, so the elite archive is only the diverse top-{size} of "
                     "everything docked so far: in a young run nearly every docked molecule is elite, and a "
                     "cross_mode promotion only means a diverse or explore molecule entered that top-N, not that it "
                     "is threshold-qualified.")
DOCKED_POPULATION = ("molecules docked successfully this round; if the controller already excluded reference "
                     "members these are novel by construction, so read novelty.valid_unique")
PREDICTED_POPULATION = ("eligible molecules with a surrogate prediction this round; if the controller already "
                        "excluded reference members these are novel by construction, so read novelty.valid_unique")
VALID_UNIQUE_POPULATION = "all valid unique proposals of this round, including filtered and reference-excluded ones"
AGREEMENT_POPULATION = "selected top-k that were docked (not the full scored pool)"
# A cell starting with one of these is read as a formula by spreadsheet programs.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


@dataclass(frozen=True)
class SuccessCriteria:
    """What counts as a successful molecule; see ``metrics.success_metrics`` for the exact rules.

    ``baseline_sources`` lists the parent-baseline sources that may satisfy ``require_parent_improvement``:
    pass ``("docked_in_run",)`` to ignore the noisier dataset baselines.
    """
    score_threshold: float | None = None
    require_parent_improvement: bool = False
    min_parent_improvement: float = 0.0
    require_novel: bool = True
    baseline_sources: tuple = BASELINE_SOURCES

    def __post_init__(self):
        if self.score_threshold is not None:
            object.__setattr__(self, "score_threshold", require_finite(self.score_threshold, "score_threshold"))
        for name in ("require_parent_improvement", "require_novel"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} must be a boolean")
        minimum = require_finite(self.min_parent_improvement, "min_parent_improvement")
        if minimum < 0:
            raise ValueError("min_parent_improvement must be >= 0")
        object.__setattr__(self, "min_parent_improvement", minimum)
        sources = self.baseline_sources
        allowed = ", ".join(BASELINE_SOURCES)
        if not isinstance(sources, (list, tuple, set, frozenset)) or not sources \
                or any(s not in BASELINE_SOURCES for s in sources):
            raise ValueError(f"baseline_sources must be a non-empty collection drawn from: {allowed}")
        object.__setattr__(self, "baseline_sources", tuple(s for s in BASELINE_SOURCES if s in sources))

    def to_dict(self):
        return {"score_threshold": self.score_threshold,
                "require_parent_improvement": self.require_parent_improvement,
                "min_parent_improvement": self.min_parent_improvement, "require_novel": self.require_novel,
                "baseline_sources": list(self.baseline_sources)}


@dataclass(frozen=True)
class AnalysisConfig:
    """Settings for one analysis.

    ``improvement_epsilon`` is the margin (endpoint units) the run-best must beat to count as an
    improvement. ``parent_rsi_near_margin`` is how close a child must be to ``best_known_f`` for a
    parent-beat to reset the parent-relative RSI clock (MCTS escape/reseed). Weak-island parent
    wins outside this margin do not reset the clock. ``novelty_similarity_threshold`` optionally
    adds a "nearest reference neighbor below this Tanimoto" fraction to the novelty block.
    """
    elite: EliteConfig = field(default_factory=EliteConfig)
    success: SuccessCriteria = field(default_factory=SuccessCriteria)
    improvement_epsilon: float = 0.0
    parent_rsi_near_margin: float = 1.0
    top_scaffolds: int = 10
    novelty_similarity_threshold: float | None = None

    def __post_init__(self):
        if not isinstance(self.elite, EliteConfig) or not isinstance(self.success, SuccessCriteria):
            raise ValueError("elite and success must be EliteConfig and SuccessCriteria")
        epsilon = require_finite(self.improvement_epsilon, "improvement_epsilon")
        if epsilon < 0:
            raise ValueError("improvement_epsilon must be >= 0")
        object.__setattr__(self, "improvement_epsilon", epsilon)
        near = require_finite(self.parent_rsi_near_margin, "parent_rsi_near_margin")
        if near < 0:
            raise ValueError("parent_rsi_near_margin must be >= 0")
        object.__setattr__(self, "parent_rsi_near_margin", near)
        if type(self.top_scaffolds) is not int or self.top_scaffolds < 1:
            raise ValueError("top_scaffolds must be an integer >= 1")
        if self.novelty_similarity_threshold is not None:
            threshold = require_finite(self.novelty_similarity_threshold, "novelty_similarity_threshold")
            if not 0.0 < threshold <= 1.0:
                raise ValueError("novelty_similarity_threshold must be in (0, 1]")

    def to_dict(self):
        return {"elite": self.elite.to_dict(), "success": self.success.to_dict(),
                "improvement_epsilon": self.improvement_epsilon,
                "parent_rsi_near_margin": self.parent_rsi_near_margin,
                "top_scaffolds": self.top_scaffolds,
                "novelty_similarity_threshold": self.novelty_similarity_threshold}


def load_known_scores(path, *, target=None, fingerprinter=None, metric=None):
    """Known optimization scores of seed molecules as ``{canonical SMILES: score}``.

    Accepts the file ``python -m docking_selection seeds`` writes (every ``roles.<role>`` entry's
    ``smiles`` and ``score``) or a plain ``{smiles: score}`` object. SMILES are canonicalized with
    ``fingerprinter`` so they match the run's molecules; when a molecule appears twice its better score
    (lower for minimize) is kept. Scores must be finite numbers. When ``target``
    is given and the file names a different target the file is refused, because another target's scores
    would silently be wrong baselines.

    When ``metric`` is ``f2_qed_pen``, prefers an entry's ``objective_score`` when present; otherwise
    computes ``F2 + weight*(1-QED)`` from ``score`` + ``qed`` (or QED from SMILES).
    Raises ``ValueError`` with a short message for any unusable file.
    """
    from .optimization_metric import KIND_F2_QED_PEN, OptimizationMetric, parse_optimization_metric

    fp = fingerprinter or Fingerprinter()
    if not isinstance(metric, OptimizationMetric):
        metric = parse_optimization_metric(metric)
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
        data = json.loads(text)
    except OSError as exc:
        raise ValueError(f"Cannot read the seed scores file ({exc.strerror or type(exc).__name__})") from None
    except UnicodeDecodeError:
        raise ValueError("The seed scores file is not UTF-8 text") from None
    except (ValueError, RecursionError):
        raise ValueError("The seed scores file is not valid JSON") from None
    if not isinstance(data, dict):
        raise ValueError("The seed scores file must hold a JSON object")
    pairs = []
    if "roles" in data:
        roles = data["roles"]
        if not isinstance(roles, dict) or not all(isinstance(entries, list) for entries in roles.values()):
            raise ValueError("The seed scores file has a malformed 'roles' section")
        declared = data.get("target")
        if target is not None and isinstance(declared, str) and declared != target:
            raise ValueError(f"The seed scores file is for target {declared}, but this run's target is {target}")
        for role in sorted(roles):
            for item in roles[role]:
                if not isinstance(item, dict):
                    raise ValueError("The seed scores file has a malformed 'roles' entry")
                pairs.append(item)
    else:
        pairs = [{"smiles": smiles, "score": score} for smiles, score in data.items()]
    known: dict[str, float] = {}
    for item in pairs:
        if not isinstance(item, dict):
            raise ValueError("The seed scores file must map SMILES strings to finite numbers")
        smiles = item.get("smiles")
        if metric.kind == KIND_F2_QED_PEN:
            # Prefer explicit f-units. ``score`` alone is ambiguous (raw F2 vs f), so
            # never treat score_metric as proof that score is already f — remap from
            # docking + QED when objective_score is absent.
            score = item.get("objective_score")
            if score is None and item.get("score_is_objective"):
                score = item.get("score")
            if score is None:
                docking = item.get("score")
                qed = item.get("qed")
                if isinstance(docking, (int, float)) and not isinstance(docking, bool) and math.isfinite(docking):
                    try:
                        score = metric.from_docking(
                            float(docking),
                            smiles=smiles if isinstance(smiles, str) else None,
                            qed=float(qed) if isinstance(qed, (int, float)) and not isinstance(qed, bool) else None,
                        )
                    except ValueError as exc:
                        raise ValueError(f"Cannot derive f2_qed_pen seed score: {exc}") from None
        else:
            score = item.get("score")
        if not isinstance(smiles, str) or isinstance(score, bool) or not isinstance(score, (int, float)) \
                or not math.isfinite(score):
            raise ValueError("The seed scores file must map SMILES strings to finite numbers")
        try:
            key = fp.canonical(smiles)
        except ValueError:
            raise ValueError("The seed scores file contains a SMILES that cannot be parsed") from None
        known[key] = min(float(score), known[key]) if key in known else float(score)
    if not known:
        raise ValueError("The seed scores file contains no scores")
    return known


def _known_scores(known_scores, fp):
    """``known_scores`` as ``{canonical SMILES: float}`` (``{}`` for ``None``), rejecting anything unusable."""
    if known_scores is None:
        return {}
    if not isinstance(known_scores, Mapping):
        raise ValueError("known_scores must map SMILES to scores")
    known: dict[str, float] = {}
    for smiles, score in known_scores.items():
        if not isinstance(smiles, str):
            raise ValueError("known_scores must map SMILES strings to scores")
        score = require_finite(score, "known score")
        try:
            key = fp.canonical(smiles)
        except ValueError:
            raise ValueError("known_scores contains a SMILES that cannot be parsed") from None
        known[key] = min(score, known[key]) if key in known else score
    return known


def _best_of(records):
    return min(records, key=order_key) if records else None


def _entry(record):
    return None if record is None else {"candidate_id": record.candidate_id, "score": float(record.score)}


def _parent_improvement_clock(
    history,
    round_id,
    direction,
    epsilon,
    baseline_of,
    *,
    run_best=None,
    near_margin=1.0,
):
    """Rounds since a *near-champion* child beat its parent (parent-relative RSI).

    Clock starts at round 0. A round resets the clock only when some docked molecule:
      1. beats its parent baseline (``improvement(child, parent) > epsilon``), and
      2. is within ``near_margin`` of ``run_best`` / ``best_known_f``
         (``improvement(child, run_best) > -near_margin``), so weak-island parent
         wins do not keep MCTS locked in grind while the run-best is stalled.

    ``improved_vs_parent`` still reports any parent-beat this round; the clock fields
    use the near-champion filter. When no docked molecule has a parent baseline yet,
    clock fields are ``None``.
    """
    last = 0
    last_any = 0
    n_baselined = 0
    any_this = False
    near_this = False
    rid = int(round_id)
    margin = 0.0 if near_margin is None else float(near_margin)
    for record in history:
        if record.parent_id is None:
            continue
        score, _source = baseline_of(record.parent_id)
        if score is None:
            continue
        n_baselined += 1
        direc = direction or record.direction
        delta = rounded(improvement(record.score, score, direc))
        if delta is None or not (delta > epsilon):
            continue
        rnum = int(record.round_id)
        if rnum >= last_any:
            last_any = rnum
        if rnum == rid:
            any_this = True
        near_ok = True
        if run_best is not None:
            vs_best = rounded(improvement(record.score, float(run_best), direc))
            near_ok = vs_best is not None and vs_best > -margin
        if not near_ok:
            continue
        if rnum >= last:
            last = rnum
        if rnum == rid:
            near_this = True
    if n_baselined == 0:
        return {
            "improved_vs_parent": False,
            "improved_vs_parent_near_best": False,
            "last_parent_improvement_round": None,
            "rounds_since_parent_improvement": None,
            "last_any_parent_improvement_round": None,
            "rounds_since_any_parent_improvement": None,
            "parent_rsi_near_margin": margin,
        }
    return {
        "improved_vs_parent": bool(any_this),
        "improved_vs_parent_near_best": bool(near_this),
        "last_parent_improvement_round": last,
        "rounds_since_parent_improvement": rid - last,
        "last_any_parent_improvement_round": last_any,
        "rounds_since_any_parent_improvement": rid - last_any,
        "parent_rsi_near_margin": margin,
    }


def _improvement_block(history, current, round_id, direction, epsilon, seed_baseline):
    """Run-best progress with separate known vs newly-docked champions.

    * ``best_new_f`` / ``rounds_since_new_best``: only molecules docked in this run.
    * ``best_known_f`` / ``rounds_since_improvement``: seeds + newly docked. Strategy,
      plateau detection, and RSI use this so a known seed champion is never ignored.
    * ``rounds_since_parent_improvement``: consecutive rounds with no *near-champion*
      child-beats-parent (filled by ``analyze_round`` via ``_parent_improvement_clock``).
    * Campaign evaluation still emphasizes ``best_new_f`` (and ``improved`` vs prior docks).

    ``seed_baseline`` is the best known seed score (or ``None``). Seeds are not elite-archive
    members, but they do initialize ``best_known_f`` and the strategy RSI clock (as round 0).
    """
    by_round: dict[int, list] = {}
    for record in history:
        by_round.setdefault(record.round_id, []).append(record)

    seed_score = None if seed_baseline is None else float(seed_baseline["score"])
    # Newly docked champion + RSI against prior docks only.
    cumulative_new, last_new_improvement, best_by_round = None, None, []
    # Known champion (seed ∪ docks) + RSI used by strategy / plateau.
    known_best_score = seed_score
    last_known_improvement = 0 if seed_score is not None else None
    known_best_entry = (
        None if seed_baseline is None
        else {"candidate_id": seed_baseline["candidate_id"], "score": seed_score}
    )

    for number in sorted(by_round):
        best = _best_of(by_round[number])
        if cumulative_new is None or rounded(improvement(best.score, cumulative_new.score, direction)) > epsilon:
            last_new_improvement = number
        if cumulative_new is None or order_key(best) < order_key(cumulative_new):
            cumulative_new = best

        known_improved = (
            known_best_score is None
            or rounded(improvement(best.score, known_best_score, direction)) > epsilon
        )
        if known_improved:
            last_known_improvement = number
            known_best_score = float(best.score)
            known_best_entry = {"candidate_id": best.candidate_id, "score": float(best.score)}

        run_best = known_best_score if known_best_score is not None else float(cumulative_new.score)
        best_by_round.append({
            "round": number,
            "best_score": float(best.score),
            "best_candidate_id": best.candidate_id,
            "best_new_score": float(cumulative_new.score),
            "run_best_score": float(run_best),
            "best_known_score": float(run_best),
        })

    before = _best_of([r for r in history if r.round_id < round_id])
    best_now = _best_of(current)
    delta = None
    if before is not None and best_now is not None:
        delta = rounded(improvement(best_now.score, before.score, direction))
    if not history:
        improved = None
    elif best_now is None:
        improved = False
    else:
        improved = True if before is None else delta > epsilon

    delta_seed = improved_seed = None
    if seed_baseline is not None and cumulative_new is not None:
        delta_seed = rounded(improvement(cumulative_new.score, seed_baseline["score"], direction))
        improved_seed = delta_seed > epsilon

    best_new_entry = _entry(cumulative_new)
    rsi_known = None if last_known_improvement is None else round_id - last_known_improvement
    rsi_new = None if last_new_improvement is None else round_id - last_new_improvement

    return {
        "best_before_round": _entry(before),
        "best_this_round": _entry(best_now),
        "delta_vs_best": delta,
        "improved": improved,
        # Strategy / plateau: seeds + newly docked.
        "last_improvement_round": last_known_improvement,
        "rounds_since_improvement": rsi_known,
        "best_known_f": known_best_entry,
        "best_so_far": known_best_entry if known_best_entry is not None else best_new_entry,
        # Campaign / within-run: newly docked only.
        "last_new_best_round": last_new_improvement,
        "rounds_since_new_best": rsi_new,
        "best_new_f": best_new_entry,
        "seed_baseline": seed_baseline,
        "delta_vs_seed_baseline": delta_seed,
        "improved_vs_seed_baseline": improved_seed,
        "best_by_round": best_by_round,
    }


def _dataset_compatibility(dataset, endpoint, target):
    """Whether dataset scores may be compared with this run's measurements, and the signature used."""
    if dataset is None:
        return None, False
    signature = dataset.signature()
    if endpoint is None:
        return signature, True
    same_scale = (signature.get("units", "kcal/mol") == endpoint["units"]
                  and signature.get("direction", "minimize") == endpoint["direction"])
    same_target = signature.get("target") is None or target is None or signature.get("target") == target
    return signature, same_scale and same_target


def dataset_threshold(dataset, top_fraction, *, endpoint=None, target=None):
    """The score that puts a molecule in the top ``top_fraction`` of ``dataset``, as an absolute bar.

    ``endpoint`` (``{"units", "direction", ...}`` or ``None`` before anything is docked) and ``target``
    are the run's: the bar is refused with ``ValueError`` when the dataset's scale or target differs,
    because a kcal/mol percentile means nothing on a pIC50 endpoint.
    """
    _, usable = _dataset_compatibility(dataset, endpoint, target)
    if not usable:
        raise ValueError("The DOCKSTRING dataset's units, direction or target differ from this run's endpoint, "
                         "so a dataset top fraction cannot be used as a score threshold")
    return require_finite(dataset.threshold_for_top_fraction(top_fraction), "dataset threshold")


def _pairs(records):
    pairs = []
    for r in records:
        if None in (r.predicted_score, r.predicted_endpoint, r.predicted_units, r.predicted_direction):
            continue
        pairs.append({"predicted": r.predicted_score, "docked": r.score, "direction_pred": r.predicted_direction,
                      "direction_dock": r.direction, "candidate_id": r.candidate_id,
                      "same_units": r.predicted_endpoint == r.endpoint and r.predicted_units == r.units})
    return pairs


def _agreement(records):
    """Surrogate agreement over ``records``, labelled with the biased population it was computed on.

    Only molecules the selector put forward are ever docked, so the pairs are the surrogate's top picks and
    not a random sample of what it scored: the correlation understates how well it ranks the whole pool.
    """
    return {**surrogate_agreement(_pairs(records)), "population": AGREEMENT_POPULATION, "selection_biased": True}


def _finite_json(value):
    """``value`` with non-finite numbers replaced by ``None`` (stored summaries are hand-editable)."""
    try:
        if isinstance(value, float):
            return value if math.isfinite(value) else None
        if isinstance(value, dict):
            return {str(k): _finite_json(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [_finite_json(v) for v in value]
        return value if value is None or isinstance(value, (str, int, bool)) else None
    except RecursionError:
        return None


def _cost_block(summary, attempts_this_round):
    """What the round cost, from the controller's stored round summary (``None`` when it has none)."""
    if not isinstance(summary, dict):
        return None
    seconds = summary.get("compute_seconds_recorded")
    seconds = float(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) \
        and math.isfinite(seconds) else None
    return {"generation_usage": _finite_json(summary.get("generation_usage")),
            "compute_seconds_recorded": seconds, "docking_attempts_this_round": attempts_this_round,
            "budget": _finite_json(summary.get("budget"))}


def _fingerprint_or_none(fp, smiles):
    """The fingerprint of ``smiles``, or ``None`` when this fingerprinter cannot parse it."""
    try:
        return fp.fingerprint(smiles)
    except ValueError:
        return None


def _seed_ids_as_of(run, round_id, fp):
    """IDs of the run's seed molecules, minus any a later round's configuration introduced.

    The ledger stores every seed with ``first_round`` 0, so a seed added by a later round cannot be dated
    from the molecules table. The per-round configuration lists the seeds each round was given; a seed that
    only appears there after ``round_id`` is left out so that re-analyzing an old round reproduces it.
    A seed whose SMILES cannot be matched to a configuration is kept.
    """
    seeds = sorted(mid for mid, molecule in run.molecules.items()
                   if isinstance(molecule, dict) and molecule.get("role") == "seed")

    def configured(numbers):
        found = set()
        for number in numbers:
            config = run.rounds[number].get("config")
            listed = config.get("seeds") if isinstance(config, dict) else None
            for item in listed if isinstance(listed, list) else []:
                try:
                    found.add(fp.canonical(item))
                except ValueError:
                    continue
        return found
    later = configured(n for n in run.rounds if n > round_id) - configured(n for n in run.rounds if n <= round_id)
    if not later:
        return seeds
    kept = []
    for mid in seeds:
        try:
            key = fp.canonical(run.molecules[mid].get("canonical_smiles"))
        except ValueError:
            key = None
        if key not in later:
            kept.append(mid)
    return kept


def analyze_round(run: RunData, round_id, config=None, *, reference=None, dataset=None, fingerprinter=None,
                  known_scores=None, optimization_metric=None):
    """Facts about ``round_id`` for the Critic and Planner (see the module docstring).

    ``reference`` is a ``ReferenceSet`` used for novelty. ``dataset`` is any object with
    ``lookup(smiles) -> hit(.score, .match) | None``, ``top_fraction(score)`` and ``signature()``
    (the real one is ``DockstringDataset``). ``known_scores`` maps canonical SMILES to a known
    optimization score (see ``load_known_scores``). A parent's baseline is, in this order: its docking
    in this run, its entry in ``known_scores``, an *exact* dataset hit on the parent's SMILES
    (connectivity-only hits are ignored, and counted in the notes), else none. Dataset F2 scores are
    used as baselines only when the active metric is raw docking. Raises ``ValueError`` for an unknown
    round, mixed endpoints or unusable ``known_scores``.
    """
    from .optimization_metric import OptimizationMetric, parse_optimization_metric

    config = config if config is not None else AnalysisConfig()
    if not isinstance(config, AnalysisConfig):
        raise ValueError("config must be an AnalysisConfig")
    if type(round_id) is not int or round_id not in run.rounds:
        raise ValueError("Round not found in run")
    metric = (
        optimization_metric
        if isinstance(optimization_metric, OptimizationMetric)
        else parse_optimization_metric(optimization_metric)
    )
    fp = fingerprinter or (reference.fingerprinter if reference is not None else Fingerprinter())
    known = _known_scores(known_scores, fp)
    round_data = run.rounds[round_id]
    rows = round_data["rows"]
    # Fixed order, so float sums below never depend on the order the records were supplied in.
    # Ledger stores raw docking; map into the run's optimization metric before ranking/elites.
    history = sorted(
        validated_records(metric.transform_records([r for r in run.records if r.round_id <= round_id])),
        key=lambda r: (r.round_id, r.candidate_id),
    )
    baseline_history = validated_records(
        metric.transform_records([r for r in run.baseline_records if r.round_id <= round_id])
    )
    # Baselines share the run's endpoint, but never enter candidate rankings or elites.
    measurements = validated_records([*history, *baseline_history])
    current = sorted((r for r in history if r.round_id == round_id), key=order_key)
    endpoint = None
    if measurements:
        endpoint = {"endpoint": measurements[0].endpoint, "units": measurements[0].units,
                    "direction": measurements[0].direction}
    direction = endpoint["direction"] if endpoint else None
    notes = [PROXY_NOTE]
    if run.is_synthetic:
        notes.append("This run used synthetic demo components: scores are placeholders, not prediction or docking results.")
    if round_data["status"] not in FINISHED_STATUSES:
        notes.append(f"Round status is '{round_data['status']}': results may be partial.")

    # Known scores and baselines.
    history_by_id = {r.candidate_id: r for r in measurements}
    explicit_baseline = round_data.get("seed_baseline")
    explicit_baseline_id = explicit_baseline["candidate_id"] if explicit_baseline else None
    explicit_record = history_by_id.get(explicit_baseline_id)
    signature, dataset_ok = _dataset_compatibility(dataset, endpoint, run.target)
    if not metric.is_identity:
        # Dataset F2 scores are not in the optimization metric's units.
        dataset_ok = False
    if dataset is not None and not dataset_ok:
        notes.append("The DOCKSTRING dataset was not used: its units, direction or target differ from this run's endpoint.")
    if metric.is_identity:
        known_ok = bool(known) and (endpoint is None or (endpoint["units"] == KNOWN_SCORE_UNITS
                                                         and endpoint["direction"] == KNOWN_SCORE_DIRECTION))
        known_label = f"{KNOWN_SCORE_UNITS} ({KNOWN_SCORE_DIRECTION}) DOCKSTRING scores"
    else:
        known_ok = bool(known) and (endpoint is None or (endpoint["units"] == metric.units
                                                         and endpoint["direction"] == metric.direction))
        known_label = f"{metric.endpoint} ({metric.units}, {metric.direction}) optimization scores"
    if known and not known_ok:
        notes.append(f"The supplied seed scores were not used: they are {known_label} "
                     f"but this run's endpoint is {endpoint['endpoint']} "
                     f"({endpoint['units']}, {endpoint['direction']}).")
    if not metric.is_identity:
        notes.append(
            f"Optimization metric: {metric.kind} "
            f"(endpoint={metric.endpoint}, units={metric.units}, direction={metric.direction})."
        )
    resolved: dict[str, tuple] = {}
    connectivity_only: set[str] = set()

    def molecule_smiles(mid):
        molecule = run.molecules.get(mid)
        smiles = molecule.get("canonical_smiles") if isinstance(molecule, dict) else None
        if isinstance(smiles, str) and smiles.strip():
            return smiles
        return history_by_id[mid].smiles if mid in history_by_id else None

    def baseline_of(mid):
        """``(score, source)`` for a molecule: docked here, else a known score, else an exact dataset hit."""
        if mid in resolved:
            return resolved[mid]
        outcome = (None, None)
        if mid in history_by_id:
            outcome = (history_by_id[mid].score, "docked_in_run")
        elif mid == explicit_baseline_id:
            # A failed requested baseline must not silently turn into a dataset comparison.
            outcome = (None, None)
        else:
            smiles = molecule_smiles(mid)
            if smiles is not None:
                if known_ok:
                    try:
                        key = fp.canonical(smiles)
                    except ValueError:
                        key = None
                    if key in known:
                        outcome = (known[key], "dockstring_dataset")
                if outcome[1] is None and dataset_ok:
                    hit = dataset.lookup(smiles)
                    if hit is not None and hit.match == "exact":
                        outcome = (require_finite(hit.score, "dataset score"), "dockstring_dataset")
                    elif hit is not None:
                        connectivity_only.add(mid)
        resolved[mid] = outcome
        return outcome

    baselines = {}
    for record in current:
        score, source = baseline_of(record.parent_id) if record.parent_id is not None else (None, None)
        delta = None if score is None else rounded(improvement(record.score, score, record.direction))
        baselines[record.candidate_id] = (score, source, delta)
    parents_connectivity_only = set(connectivity_only)

    # Seeds: where the run started, with whatever is known about how good they were.
    seed_ids = _seed_ids_as_of(run, round_id, fp)
    seed_baselines = []
    for sid in seed_ids:
        score, source = baseline_of(sid)
        if source is not None:
            seed_baselines.append({"candidate_id": sid, "score": float(score), "source": source})
    seeds_connectivity_only = connectivity_only - parents_connectivity_only
    seed_baseline = min(seed_baselines, key=lambda b: (-goodness(b["score"], direction or KNOWN_SCORE_DIRECTION),
                                                       b["candidate_id"]), default=None)
    seed_fps = [(sid, seed_fp) for sid in seed_ids
                if (seed_fp := _fingerprint_or_none(fp, molecule_smiles(sid))) is not None]

    # Elite archive and promotions.
    changes, _before, after = archive_transition(history, config.elite, fp, round_id)
    elite_ids = {m["candidate_id"] for m in after["members"]}
    promoted_ids = {p["candidate_id"] for p in changes["promoted"]}

    # Ranking.
    reference_usable = reference is not None and len(reference) > 0
    run_percentile = {r["candidate_id"]: r["percentile"] for r in rank_records(history)}
    rows_by_id = {}
    for row in rows:
        if row.get("eligible") and isinstance(row.get("candidate_id"), str):
            rows_by_id.setdefault(row["candidate_id"], row)
    ranking = []
    for entry in rank_records(current):
        cid = entry["candidate_id"]
        score, source, delta = baselines[cid]
        parent = entry["parent_id"]
        parent_smiles = molecule_smiles(parent) if parent is not None else None
        proposal = rows_by_id.get(cid, {}).get("proposal")
        hypothesis = proposal.get("hypothesis") if isinstance(proposal, dict) else None
        parent_similarity = nearest_seed_similarity = nearest_seed_id = None
        child_fp = _fingerprint_or_none(fp, entry["smiles"])
        parent_fp = None if parent_smiles is None else _fingerprint_or_none(fp, parent_smiles)
        if child_fp is not None and parent_fp is not None:
            parent_similarity = rounded(tanimoto(child_fp, parent_fp))
        if child_fp is not None and seed_fps:
            similarities = DataStructs.BulkTanimotoSimilarity(child_fp, [f for _, f in seed_fps])
            nearest = max(range(len(similarities)), key=lambda i: (similarities[i], -i))  # ties: first seed
            nearest_seed_similarity, nearest_seed_id = rounded(similarities[nearest]), seed_fps[nearest][0]
        ranking.append({
            "rank": entry["rank"], "candidate_id": cid, "smiles": entry["smiles"], "score": entry["score"],
            "mode": entry["mode"], "seed_id": entry["seed_id"], "parent_id": parent,
            "predicted_score": entry["predicted_score"], "baseline_score": score, "baseline_source": source,
            "parent_improvement": delta, "elite": cid in elite_ids,
            "novel": (entry["smiles"] not in reference) if reference_usable else None,
            "run_percentile": run_percentile[cid],
            "dataset_top_fraction": (float(dataset.top_fraction(entry["score"]))
                                     if dataset is not None and dataset_ok else None),
            "parent_smiles": parent_smiles, "parent_similarity": parent_similarity,
            "nearest_seed_id": nearest_seed_id, "nearest_seed_similarity": nearest_seed_similarity,
            "hypothesis": hypothesis[:HYPOTHESIS_LIMIT] if isinstance(hypothesis, str) else None})
        if explicit_baseline:
            ranking[-1].update(
                seed_baseline_id=explicit_baseline_id,
                seed_baseline_improvement=(rounded(improvement(entry["score"], explicit_record.score, direction))
                                           if explicit_record is not None else None))
    n_dataset_baselines = sum(b[1] == "dockstring_dataset" for b in baselines.values())
    similarity = {**similarity_metrics(ranking), "n_seeds": len(seed_fps), "fingerprint": fp.signature(),
                  "definition": "Morgan Tanimoto of each docked molecule to its parent and to its most similar seed; "
                                "n counts the molecules for which the comparison exists"}

    funnel = funnel_metrics(rows)
    total_attempts = sum(a.get("round_id") == round_id for a in run.attempts)
    baseline_attempts = sum(a.get("round_id") == round_id and a.get("evaluation_role") == "seed_baseline"
                            for a in run.attempts)
    attempts_this_round = total_attempts - baseline_attempts
    criteria = config.success
    success = success_metrics(
        [{"candidate_id": e["candidate_id"], "score": e["score"], "parent_improvement": e["parent_improvement"],
          "baseline_source": e["baseline_source"], "novel": e["novel"]} for e in ranking],
        direction=direction, n_proposed=funnel["proposed"], score_threshold=criteria.score_threshold,
        require_parent_improvement=criteria.require_parent_improvement,
        min_parent_improvement=criteria.min_parent_improvement, require_novel=criteria.require_novel,
        reference_available=reference_usable, baseline_sources=criteria.baseline_sources,
        n_attempts=attempts_this_round)
    # Cost per outcome. ``docks_per_completed_docking`` is attempts / scored dockings (1 / docking_success_rate:
    # it only measures wasted slots); ``docks_per_success`` is attempts / declared successes.
    funnel["docking_attempts"] = attempts_this_round
    if explicit_baseline:
        funnel.update(seed_baseline_attempts=baseline_attempts, total_docking_attempts=total_attempts)
    funnel["docks_per_completed_docking"] = rounded(attempts_this_round / len(current)) if current else None
    funnel["docks_per_success"] = (rounded(attempts_this_round / success["n_success"])
                                   if success["defined"] and success["n_success"] else None)

    improvement_block = _improvement_block(history, current, round_id, direction, config.improvement_epsilon,
                                           seed_baseline)
    known_entry = improvement_block.get("best_known_f") or improvement_block.get("best_so_far")
    run_best_score = None
    if isinstance(known_entry, dict) and known_entry.get("score") is not None:
        run_best_score = float(known_entry["score"])
    improvement_block.update(
        _parent_improvement_clock(
            history,
            round_id,
            direction,
            config.improvement_epsilon,
            baseline_of,
            run_best=run_best_score,
            near_margin=config.parent_rsi_near_margin,
        )
    )

    elite_smiles = [m["smiles"] for m in after["members"]]
    elites = {"config": after["config"], "threshold_declared": config.elite.threshold_declared,
              "size": len(after["members"]), "max_size": config.elite.max_size,
              "members": after["members"], "promoted": changes["promoted"], "demoted": changes["demoted"],
              "cross_mode_promotions": sum(p["cross_mode"] and not p["resurrected"] for p in changes["promoted"]),
              "diversity": diversity_metrics(elite_smiles, fp)}

    predicted_smiles = [r["canonical_smiles"] for r in rows
                        if r.get("eligible") and r.get("prediction") is not None]
    valid_smiles = [r["canonical_smiles"] for r in rows
                    if isinstance(r.get("canonical_smiles"), str) and r["canonical_smiles"]]
    docked_smiles = [r.smiles for r in current]
    diversity = {"docked_this_round": diversity_metrics(docked_smiles, fp),
                 "predicted_population": diversity_metrics(predicted_smiles, fp)}
    threshold = config.novelty_similarity_threshold
    novelty = {"docked_this_round": {**novelty_metrics(docked_smiles, reference, similarity_threshold=threshold,
                                                       fingerprinter=fp), "population": DOCKED_POPULATION},
               "predicted_population": {**novelty_metrics(predicted_smiles, reference, similarity_threshold=threshold,
                                                          fingerprinter=fp), "population": PREDICTED_POPULATION},
               "valid_unique": {**valid_unique_novelty(valid_smiles, reference, fingerprinter=fp),
                                "population": VALID_UNIQUE_POPULATION}}
    agreement = {**_agreement(current), "run_to_date": _agreement(history)}

    # Per-mode and per-scaffold scorecards.
    lookup = provenance_lookup(round_data["generation"])
    by_id = {r.candidate_id: r for r in current}
    entries, accounted = [], set()
    for row in rows:
        cid = row.get("candidate_id")
        primary = bool(row.get("eligible")) and isinstance(cid, str)
        record = by_id.get(cid) if primary else None
        if record is not None:
            accounted.add(cid)
        entries.append({"candidate_id": cid, "mode": mode_for(row, lookup), "selected": primary and bool(row.get("selected")),
                        "docked": primary and isinstance(row.get("docking"), dict), "docked_ok": record is not None,
                        "score": None if record is None else record.score,
                        "parent_improvement": None if record is None else baselines[cid][2],
                        "baseline_source": None if record is None else baselines[cid][1]})
    orphans = [r for r in current if r.candidate_id not in accounted]
    for record in orphans:
        entries.append({"candidate_id": record.candidate_id, "mode": record.mode, "selected": True, "docked": True,
                        "docked_ok": True, "score": record.score,
                        "parent_improvement": baselines[record.candidate_id][2],
                        "baseline_source": baselines[record.candidate_id][1]})
    per_mode = mode_scorecard(entries, direction=direction, promoted_ids=promoted_ids,
                              successful_ids=success["successful_candidate_ids"] if success["defined"] else None)
    per_scaffold = scaffold_scorecard(
        [{"candidate_id": r.candidate_id, "smiles": r.smiles, "score": r.score, "mode": r.mode,
          "generic_scaffold": fp.scaffold(r.smiles, generic=True),
          "parent_improvement": baselines[r.candidate_id][2]} for r in current],
        direction=direction, top_n=config.top_scaffolds)

    # Notes.
    if not current:
        notes.append("No molecule was docked successfully in this round.")
    if funnel["docked_failed"]:
        notes.append(f"{funnel['docked_failed']} docking attempt(s) failed or were interrupted and still consumed budget.")
    if orphans:
        notes.append(f"{len(orphans)} docked molecule(s) have no screening row in this round and were counted from the ledger only.")
    if not reference_usable:
        notes.append(("The reference set is empty" if reference is not None else "No reference set supplied")
                     + ": novelty is not assessed"
                     + (" and the novelty criterion is skipped." if criteria.require_novel else "."))
    if not success["defined"]:
        if success["reason"] == "no endpoint criterion declared":
            notes.append("Success is undefined: no endpoint criterion (score threshold or parent improvement) was declared.")
        else:
            notes.append(f"Success is undefined: parent improvement is required but all {success['denominator_docked']} "
                         f"docked molecule(s) lack a usable parent baseline "
                         f"(allowed baseline sources: {', '.join(criteria.baseline_sources)}).")
    elif success["n_without_usable_baseline"]:
        notes.append(f"{success['n_without_usable_baseline']} of {success['denominator_docked']} docked molecule(s) have no "
                     f"usable parent baseline and count as failing the parent-improvement criterion.")
    if (dataset is not None and dataset_ok) or known_ok:
        notes.append(DATASET_NOTE)
    if n_dataset_baselines:
        notes.append(f"{n_dataset_baselines} parent baseline(s) come from the DOCKSTRING dataset, not from a docking in this run.")
    if parents_connectivity_only:
        notes.append(f"{len(parents_connectivity_only)} parent(s) matched the DOCKSTRING dataset only by connectivity "
                     f"(stereo/isomer differ) and were not used as baselines")
    if seeds_connectivity_only:
        notes.append(f"{len(seeds_connectivity_only)} seed(s) matched the DOCKSTRING dataset only by connectivity "
                     f"(stereo/isomer differ) and were not used as seed baselines")
    if not config.elite.threshold_declared:
        notes.append(NO_THRESHOLD_NOTE.format(size=config.elite.max_size))
    if seed_baseline is not None:
        notes.append(
            f"The best known seed score is {seed_baseline['score']:g} ({seed_baseline['candidate_id']}, "
            f"{seed_baseline['source']}). Seeds are not elite-archive members, but they initialize "
            f"best_known_f and strategy RSI (as round 0). improvement.best_new_f / rounds_since_new_best "
            f"track newly docked molecules only; improvement.improved still compares this round to prior "
            f"in-run docks; improvement.delta_vs_seed_baseline compares best_new_f with the seeds; "
            f"improvement.rounds_since_parent_improvement counts rounds with no near-champion "
            f"child-beats-parent (within parent_rsi_near_margin of best_known_f); MCTS escape/reseed "
            f"uses that clock so weak-island parent wins do not block escape."
        )
    if improvement_block["improved"] is True and improvement_block["best_before_round"] is None:
        notes.append("improvement.improved is True only because nothing had been docked before this round, so there "
                     "was nothing to beat" + ("; see improved_vs_seed_baseline / best_known_f for the seed bar."
                                              if seed_baseline is not None else "."))

    selection_report = round_data["selection_report"]
    plateau_followup = (selection_report or {}).get("qed_plateau_followup")
    if plateau_followup is not None:
        by_id = {row["candidate_id"]: row for row in ranking}
        incumbent = plateau_followup.get("prior_run_best")
        outcomes = []
        for pick in plateau_followup.get("selected") or []:
            row = by_id.get(pick["candidate_id"])
            score = row["score"] if row is not None else None
            outcomes.append({
                "candidate_id": pick["candidate_id"], "family": pick["family"], "score": score,
                "selection_basis": pick.get("selection_basis"),
                "gain_vs_parent": rounded(pick["parent_score"] - score) if score is not None else None,
                "gain_vs_run_best": rounded(incumbent - score) if score is not None and incumbent is not None else None,
            })
        selection_report = {
            **selection_report,
            "qed_plateau_followup": {**plateau_followup, "outcomes": outcomes},
        }
    overflow_probes = (selection_report or {}).get("chemprop_overflow_probes")
    if overflow_probes is not None:
        by_id = {row["candidate_id"]: row for row in ranking}
        incumbent = overflow_probes.get("prior_run_best")
        outcomes = []
        for swap in overflow_probes["swaps"]:
            row = by_id.get(swap["candidate_id"]) or {}
            score = row.get("score")
            outcomes.append({
                **swap, "score": score, "gain_vs_parent": row.get("parent_improvement"),
                "gain_vs_run_best": rounded(incumbent - score) if score is not None and incumbent is not None else None,
            })
        selection_report = {
            **selection_report, "chemprop_overflow_probes": {**overflow_probes, "outcomes": outcomes},
        }
    graphga = (selection_report or {}).get("graphga_escape")
    if graphga is not None:
        by_id = {row["candidate_id"]: row for row in ranking}
        prior_best = graphga.get("prior_run_best")
        graph_outcomes = []
        escape_ids = graphga.get("candidate_ids") or []
        allocations = {cid: "escape" for cid in escape_ids}
        allocations.update({cid: "portfolio" for cid in graphga.get("portfolio_candidate_ids") or []})
        for cid, allocation in allocations.items():
            row = by_id.get(cid)
            score = row["score"] if row else None
            graph_outcomes.append({
                "candidate_id": cid,
                "allocation": allocation,
                "score": score,
                "within_followup_margin": (
                    score <= prior_best + 0.5 if score is not None and prior_best is not None else None
                ),
            })
        selection_report = {
            **selection_report, "graphga_escape": {**graphga, "outcomes": graph_outcomes},
        }

    result = {
        "schema_version": SCHEMA_VERSION, "run_id": run.run_id, "round_id": round_id, "target": run.target,
        "optimization_metric": metric.to_dict(),
        "endpoint": endpoint, "funnel": funnel, "ranking": ranking, "improvement": improvement_block,
        "parent_improvement": parent_improvement_metrics(
            [{"candidate_id": e["candidate_id"], "mode": e["mode"], "delta": e["parent_improvement"],
              "baseline_source": e["baseline_source"]} for e in ranking]),
        "similarity": similarity,
        "elites": elites, "diversity": diversity, "novelty": novelty, "surrogate_agreement": agreement,
        "success": success, "per_mode": per_mode, "per_scaffold": per_scaffold,
        "cost": _cost_block(round_data.get("summary"), total_attempts),
        "selection": selection_report,
        "dockstring": {"dataset": signature,
                       "baseline_note": DATASET_NOTE if (dataset is not None and dataset_ok) or known_ok else None,
                       "dataset_used": bool(dataset is not None and dataset_ok), "known_scores_used": known_ok},
        "analysis_config": {
            **config.to_dict(),
            "elite": {**config.elite.to_dict(), "threshold_declared": config.elite.threshold_declared},
            "fingerprint": fp.signature(),
            "reference": None if reference is None else {"label": getattr(reference, "label", None),
                                                        "size": len(reference)},
            "dataset": signature, "dataset_used": bool(dataset is not None and dataset_ok),
            "known_scores": None if not known else {
                "n": len(known), "used": known_ok,
                "sha256": hashlib.sha256("\n".join(f"{k}\t{known[k]!r}" for k in sorted(known)).encode()).hexdigest()},
            "seed_baselines": seed_baselines},
        "notes": notes}
    if explicit_baseline:
        result["seed_baseline"] = explicit_baseline
        if explicit_record is None:
            notes.append("The requested seed baseline has no successful docking; seed comparisons are unavailable.")
        if result["cost"] is not None:
            result["cost"].update(seed_baseline_attempts=baseline_attempts,
                                  candidate_docking_attempts=attempts_this_round)
    json.dumps(result, allow_nan=False)  # fail here, not in a writer, if a non-finite number slipped in
    return result


def _cell(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value  # a spreadsheet would run this text as a formula; LLM-written text must not
    return value


def render_ranking_csv(analysis):
    """This round's docking ranking as CSV text (stable columns, ``None`` as an empty cell).

    A text cell that starts with ``=``, ``+``, ``-``, ``@``, a tab or a carriage return gets a leading
    apostrophe so a spreadsheet shows it as text instead of evaluating it (numbers are untouched). The
    hypothesis is Designer output and the molecule strings come from the ledger, so none is trusted.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    columns = [*RANKING_COLUMNS]
    if "seed_baseline" in analysis:
        columns += ["seed_baseline_id", "seed_baseline_improvement"]
    writer.writerow(columns)
    for entry in analysis["ranking"]:
        writer.writerow([_cell(entry.get(column)) for column in columns])
    return buffer.getvalue()


def _elite_summary(analysis):
    """One line for the Planner: where the run-best stands and how long it has been stuck."""
    endpoint, improvement_block, elites = analysis["endpoint"], analysis["improvement"], analysis["elites"]
    by_round = improvement_block["best_by_round"]
    known = improvement_block.get("best_known_f") or improvement_block.get("best_so_far")
    new = improvement_block.get("best_new_f")
    if known is not None and endpoint:
        best = (
            f"best_known {format(known['score'], 'g')} {endpoint['units']} ({endpoint['direction']})"
        )
        if (
            new is not None
            and new.get("score") is not None
            and float(new["score"]) != float(known["score"])
        ):
            best += f"; best_new {format(new['score'], 'g')}"
    elif by_round and endpoint:
        best = (
            f"best {format(by_round[-1]['run_best_score'], 'g')} {endpoint['units']} "
            f"({endpoint['direction']})"
        )
    else:
        best = "no successful docking yet"
    last, since = improvement_block["last_improvement_round"], improvement_block["rounds_since_improvement"]
    progress = ["no improvement yet"] if last is None else [
        f"last improvement round {last}", f"{since} round{'' if since == 1 else 's'} since improvement"]
    parent_since = improvement_block.get("rounds_since_parent_improvement")
    if parent_since is not None:
        progress.append(
            f"{parent_since} round{'' if parent_since == 1 else 's'} since parent improvement"
        )
    return "; ".join([best, *progress, f"{elites['size']}/{elites['max_size']} elites"])


def elites_view(analysis):
    """The planner-facing slice of an analysis: current elites, how elite is defined, and recent progress.

    ``elite_config.threshold_declared`` is False when no absolute score bar was set, in which case the
    elites are only the diverse top-N so far. ``per_mode`` is the compact per-mode scorecard.
    """
    keys = ("candidate_id", "smiles", "score", "mode", "seed_id", "parent_id", "rank")
    elites = analysis["elites"]
    config = elites["config"]
    return {"round_id": analysis["round_id"], "endpoint": analysis["endpoint"],
            "members": [{key: member[key] for key in keys} for member in elites["members"]],
            "promoted": elites["promoted"],
            "last_improvement_round": analysis["improvement"]["last_improvement_round"],
            "rounds_since_improvement": analysis["improvement"]["rounds_since_improvement"],
            "last_parent_improvement_round": analysis["improvement"].get(
                "last_parent_improvement_round"
            ),
            "rounds_since_parent_improvement": analysis["improvement"].get(
                "rounds_since_parent_improvement"
            ),
            "elite_config": {"score_threshold": config["score_threshold"],
                             "threshold_declared": elites.get("threshold_declared",
                                                              config["score_threshold"] is not None),
                             "niche_similarity": config["niche_similarity"], "max_size": config["max_size"],
                             "max_per_scaffold": config["max_per_scaffold"]},
            "diversity": elites.get("diversity"),
            "per_mode": {mode: {key: card[key] for key in ("n_docked_ok", "best_score", "n_promoted_elite")}
                         for mode, card in analysis["per_mode"].items()},
            "summary": _elite_summary(analysis)}


def _atomic_write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(text.encode("utf-8"))  # bytes, so Windows never rewrites the newlines
    os.replace(temporary, path)


def _json_text(value):
    return json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + "\n"


def round_output_dir(run_dir, round_id):
    """Default output directory ``<run_dir>/round_NNN`` (``run_dir`` may be the ``state.sqlite`` path)."""
    base = Path(run_dir)
    return (base.parent if base.is_file() else base) / f"round_{round_id:03d}"


def write_analysis_files(analysis, out_dir):
    """Atomically write the analysis JSON, ranking CSV and elites JSON; return their paths.

    Contents depend only on the analysis, so writing twice gives byte-identical files.
    """
    out_dir = Path(out_dir)
    files = ((ANALYSIS_FILE, _json_text(analysis)), (RANKING_FILE, render_ranking_csv(analysis)),
             (ELITES_FILE, _json_text(elites_view(analysis))))
    paths = []
    for name, text in files:
        _atomic_write(out_dir / name, text)
        paths.append(out_dir / name)
    return paths


def write_round_analysis(run_dir, round_id, config=None, *, reference=None, dataset=None, fingerprinter=None,
                         known_scores=None, out_dir=None, optimization_metric=None):
    """Read the ledger, analyze ``round_id``, write the three output files, and return the analysis.

    ``run_dir`` is a run directory or ``state.sqlite`` path (or, with an explicit ``out_dir``, an open
    connection). The default output directory is ``<run_dir>/round_NNN``. ``known_scores`` is passed to
    ``analyze_round`` (see ``load_known_scores``).
    """
    if out_dir is None and isinstance(run_dir, sqlite3.Connection):
        raise ValueError("out_dir is required when run_dir is a connection")
    analysis = analyze_round(
        read_run(run_dir),
        round_id,
        config,
        reference=reference,
        dataset=dataset,
        fingerprinter=fingerprinter,
        known_scores=known_scores,
        optimization_metric=optimization_metric,
    )
    write_analysis_files(analysis, out_dir if out_dir is not None else round_output_dir(run_dir, round_id))
    return analysis


def _fmt(value, spec=""):
    return "n/a" if value is None else format(value, spec)


def summarize_analysis(analysis):
    """A short human-readable summary for the command line."""
    funnel, improvement_block = analysis["funnel"], analysis["improvement"]
    elites, success = analysis["elites"], analysis["success"]
    endpoint = analysis["endpoint"]
    best = improvement_block["best_this_round"]
    previous = improvement_block["best_before_round"]
    improved = {True: "yes", False: "no", None: "n/a"}[improvement_block["improved"]]
    seed_baseline = improvement_block["seed_baseline"]
    parent_similarity = analysis["similarity"]["parent_similarity"]["overall"]
    seed_similarity = analysis["similarity"]["nearest_seed_similarity"]["overall"]
    lines = [
        f"Run {analysis['run_id']} | round {analysis['round_id']} | target {analysis['target']}",
        "Endpoint: " + (f"{endpoint['endpoint']} ({endpoint['units']}, {endpoint['direction']})"
                        if endpoint else "none (no successful docking yet)"),
        (f"Funnel: proposed {funnel['proposed']}, valid {funnel['valid']} ({_fmt(funnel['validity_rate'], '.1%')}), "
         f"eligible {funnel['eligible']}, predicted {funnel['predicted']}, selected {funnel['selected']}, "
         f"docked {funnel['docked']} (ok {funnel['docked_ok']}, failed {funnel['docked_failed']})"),
        (f"Best this round: {_fmt(best and best['score'], '.3f')} ({_fmt(best and best['candidate_id'])}); "
         f"best before: {_fmt(previous and previous['score'], '.3f')}; improved: {improved} "
         f"(delta {_fmt(improvement_block['delta_vs_best'], '+.3f')})"),
        (f"Rounds since improvement: {_fmt(improvement_block['rounds_since_improvement'])} "
         f"(last improvement: round {_fmt(improvement_block['last_improvement_round'])})"),
        (f"Seed baseline: {_fmt(seed_baseline and seed_baseline['score'], '.3f')}"
         + (f" ({seed_baseline['source']})" if seed_baseline else "")
         + f"; delta vs seed baseline {_fmt(improvement_block['delta_vs_seed_baseline'], '+.3f')}; "
         f"similarity: parent mean {_fmt(parent_similarity['mean'], '.2f')} (n={parent_similarity['n']}), "
         f"nearest seed mean {_fmt(seed_similarity['mean'], '.2f')} (n={seed_similarity['n']})"),
        (f"Elites: {elites['size']}/{elites['max_size']} | promoted: {len(elites['promoted'])} "
         f"({elites['cross_mode_promotions']} cross-mode) | demoted: {len(elites['demoted'])}"
         + ("" if elites["threshold_declared"] else " | no elite threshold declared")),
        ("Success: " + (f"{success['n_success']}/{success['denominator_docked']} docked "
                        f"({_fmt(success['success_rate_of_docked'], '.1%')}), "
                        f"{_fmt(success['success_rate_of_slots'], '.1%')} of docking attempts, "
                        f"{_fmt(success['success_rate_of_proposed'], '.1%')} of proposed"
                        if success["defined"] else f"undefined ({success['reason']})")),
        f"Notes: {len(analysis['notes'])}",
    ]
    return "\n".join(lines)
