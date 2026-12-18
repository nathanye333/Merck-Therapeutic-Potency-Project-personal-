"""Per-round metrics over plain dicts: the numbers the Critic and Planner read.

Conventions that apply to every function here:

* Output is JSON-safe. A statistic with no data is ``None``, never NaN or infinity.
* Ratios of counts are exact divisions. Derived floating-point statistics (means, medians,
  correlations, deltas) are rounded to six decimals so that float noise such as
  ``10.4 - 9.9 = 0.5000000000000004`` cannot flip a strict comparison or clutter the Critic's
  context. Raw scores are passed through unchanged.
* Anything that depends on order is computed over a sorted copy, so results do not depend on
  the order the caller supplies molecules in.
* ``direction`` is always explicit: no function assumes lower is better.
"""
from __future__ import annotations

from collections import Counter
import math
import statistics

from rdkit import DataStructs

from .fingerprints import (
    Fingerprinter, check_direction, goodness, internal_diversity, rank_normalize, require_finite)
from .provenance import MODES, UNKNOWN

_DECIMALS = 6
WORST_DISAGREEMENTS = 5
# A rank correlation over fewer pairs than this is dominated by chance (at 7 pairs |rho| must reach about
# 0.79 to beat chance at the 5% level, at 5 pairs nothing short of 1.0 does), so it is reported but flagged.
SPEARMAN_MIN_PAIRS = 8
BASELINE_SOURCES = ("docked_in_run", "dockstring_dataset")


def rounded(value):
    """Round a derived statistic to six decimals; ``None`` stays ``None`` and ``-0.0`` becomes ``0.0``."""
    if value is None:
        return None
    return round(float(value), _DECIMALS) + 0.0


def _rate(numerator, denominator):
    return None if not denominator else numerator / denominator


def _mean(values):
    return rounded(sum(values) / len(values)) if values else None


def _median(values):
    return rounded(statistics.median(values)) if values else None


def _best(scores, direction):
    if not scores:
        return None
    if direction is None:
        raise ValueError("direction is required to rank scores")
    return max(scores, key=lambda s: goodness(s, direction))


def funnel_metrics(rows):
    """Count how many proposals survived each stage of one round, with explicit denominators.

    ``rows`` are the round's enriched candidate rows (screening row plus ``prediction``,
    ``selected`` and ``docking``). Denominators:

    * ``validity_rate`` = rows with a canonical SMILES / all rows
    * ``uniqueness_rate`` = distinct canonical SMILES / valid rows
    * ``eligible_rate`` = eligible / all rows
    * ``selection_rate_of_predicted`` = selected / predicted
    * ``docking_success_rate`` = docked_ok / docked

    ``docked`` counts every attempt that holds a docking slot (running, completed, failed or
    interrupted) on an eligible row; ``docked_ok`` is completed with a measurement, ``docked_failed`` is failed or
    interrupted. A zero denominator gives ``None``.
    """
    rows = list(rows)
    if not all(isinstance(row, dict) for row in rows):
        raise ValueError("rows must be dictionaries")
    valid = [r for r in rows if isinstance(r.get("canonical_smiles"), str) and r["canonical_smiles"]]
    unique = {r["canonical_smiles"] for r in valid}
    eligible = [r for r in rows if r.get("eligible")]
    predicted = [r for r in eligible if r.get("prediction") is not None]
    # Older controller exports can attach an attempt to duplicate rows; only the eligible row owns
    # the selection and docking, so nothing is counted twice when those exports are read.
    docked = [r for r in eligible if isinstance(r.get("docking"), dict)]
    docked_ok = [r for r in docked if r["docking"].get("status") == "completed"
                 and isinstance(r["docking"].get("measurement"), dict)]
    docked_failed = [r for r in docked if r["docking"].get("status") in ("failed", "interrupted")]
    selected = [r for r in eligible if r.get("selected")]
    return {
        "proposed": len(rows), "valid": len(valid), "unique_valid": len(unique),
        "duplicates": sum(r.get("status") == "duplicate" for r in rows),
        "filtered": sum(r.get("status") == "filtered" for r in rows),
        "invalid": sum(r.get("status") == "invalid" for r in rows),
        "eligible": len(eligible), "predicted": len(predicted), "selected": len(selected),
        "docked": len(docked), "docked_ok": len(docked_ok), "docked_failed": len(docked_failed),
        "validity_rate": _rate(len(valid), len(rows)),
        "uniqueness_rate": _rate(len(unique), len(valid)),
        "eligible_rate": _rate(len(eligible), len(rows)),
        "selection_rate_of_predicted": _rate(len(selected), len(predicted)),
        "docking_success_rate": _rate(len(docked_ok), len(docked)),
    }


def _unique_parseable(smiles, fingerprinter):
    """Sorted distinct canonical SMILES plus the count of inputs that could not be parsed."""
    canonical, unparseable = set(), 0
    for item in smiles:
        try:
            canonical.add(fingerprinter.canonical(item))
        except ValueError:
            unparseable += 1
    return sorted(canonical), unparseable


def novelty_metrics(smiles, reference, *, similarity_threshold=None, fingerprinter=None):
    """Novelty of a molecule set against a reference set.

    ``n`` counts distinct parseable molecules (the README's "valid unique molecules").
    ``fraction_novel_exact`` is the share that are not exact members of the reference;
    ``mean_novelty``/``min_novelty`` summarize ``1 - nearest-neighbor Tanimoto``; with
    ``similarity_threshold`` the extra ``fraction_novel_below_similarity`` is the share whose nearest
    reference neighbor is strictly below that similarity. A missing or empty reference gives
    ``{"available": False, ...}`` because every molecule would be trivially novel.
    """
    if similarity_threshold is not None:
        require_finite(similarity_threshold, "similarity_threshold")
        if not 0.0 < similarity_threshold <= 1.0:
            raise ValueError("similarity_threshold must be in (0, 1]")
    usable = reference is not None and len(reference) > 0
    fp = reference.fingerprinter if reference is not None else (fingerprinter or Fingerprinter())
    unique, unparseable = _unique_parseable(smiles, fp)
    result = {"available": usable, "n": len(unique), "n_unparseable": unparseable,
              "reference_size": len(reference) if reference is not None else None,
              "n_novel_exact": None, "fraction_novel_exact": None, "mean_novelty": None, "min_novelty": None}
    if similarity_threshold is not None:
        result["fraction_novel_below_similarity"] = None
    if not usable:
        result["reason"] = "no_reference" if reference is None else "empty_reference"
        return result
    novel_exact = sum(item not in reference for item in unique)
    similarities = [reference.max_similarity(item) for item in unique]
    novelties = [1.0 - s for s in similarities]
    result["n_novel_exact"] = novel_exact
    result["fraction_novel_exact"] = _rate(novel_exact, len(unique))
    result["mean_novelty"] = _mean(novelties)
    result["min_novelty"] = rounded(min(novelties)) if novelties else None
    if similarity_threshold is not None:
        result["fraction_novel_below_similarity"] = _rate(
            sum(s < similarity_threshold for s in similarities), len(unique))
    return result


def valid_unique_novelty(smiles, reference, *, fingerprinter=None):
    """How many of a round's valid unique molecules are already in the reference, before any exclusion.

    The README defines novelty over *all* valid unique molecules. Once the controller has excluded
    reference members upstream, the docked and predicted populations can only be novel (trivially 100%),
    so this is computed over every valid proposal, filtered and excluded ones included.
    ``n_known_in_reference`` and ``fraction_known`` are ``None`` without a usable reference.
    """
    usable = reference is not None and len(reference) > 0
    fp = reference.fingerprinter if reference is not None else (fingerprinter or Fingerprinter())
    unique, unparseable = _unique_parseable(smiles, fp)
    known = sum(item in reference for item in unique) if usable else None
    return {"available": usable, "n": len(unique), "n_unparseable": unparseable,
            "n_known_in_reference": known, "fraction_known": _rate(known, len(unique)) if usable else None}


def diversity_metrics(smiles, fingerprinter):
    """Fingerprint and scaffold diversity of a molecule set.

    Duplicates (after canonicalization) are collapsed and unparseable SMILES are skipped and
    counted. ``internal_diversity`` is the mean pairwise Tanimoto distance. ``n_scaffolds`` and
    ``n_generic_scaffolds`` count distinct ring scaffolds; acyclic molecules have no scaffold, so
    they are counted in ``n_acyclic`` and form one bucket in ``scaffold_entropy`` (Shannon entropy
    in bits of the scaffold-bucket sizes; 0.0 when everything shares one scaffold).
    ``mean_nearest_neighbor_similarity`` is the average over molecules of the highest Tanimoto
    to any other molecule; high values mean the set clusters tightly.
    """
    unique, unparseable = _unique_parseable(smiles, fingerprinter)
    fps = [fingerprinter.fingerprint(item) for item in unique]
    scaffolds = [fingerprinter.scaffold(item) for item in unique]
    generic = [fingerprinter.scaffold(item, generic=True) for item in unique]
    counts = Counter(scaffolds)
    entropy = None
    if unique:
        entropy = -sum((c / len(unique)) * math.log2(c / len(unique)) for c in counts.values())
    nearest = None
    mean_pairwise_tanimoto = None
    min_pairwise_tanimoto = None
    max_pairwise_tanimoto = None
    if len(unique) >= 2:
        nearest_values = []
        pair_sims = []
        for index, fp in enumerate(fps):
            others = fps[:index] + fps[index + 1:]
            sims = list(DataStructs.BulkTanimotoSimilarity(fp, others))
            nearest_values.append(max(sims))
            # Each unordered pair once: only compare to earlier fingerprints.
            if index > 0:
                pair_sims.extend(DataStructs.BulkTanimotoSimilarity(fp, fps[:index]))
        nearest = _mean(nearest_values)
        if pair_sims:
            mean_pairwise_tanimoto = _mean(pair_sims)
            min_pairwise_tanimoto = rounded(min(pair_sims))
            max_pairwise_tanimoto = rounded(max(pair_sims))
    diversity = internal_diversity(fps)
    if mean_pairwise_tanimoto is None and diversity is not None:
        mean_pairwise_tanimoto = rounded(1.0 - diversity)
    return {"n": len(unique), "n_unparseable": unparseable,
            "internal_diversity": rounded(diversity),
            "mean_pairwise_tanimoto": rounded(mean_pairwise_tanimoto),
            "min_pairwise_tanimoto": min_pairwise_tanimoto,
            "max_pairwise_tanimoto": max_pairwise_tanimoto,
            "n_scaffolds": len({s for s in scaffolds if s}), "n_generic_scaffolds": len({s for s in generic if s}),
            "n_acyclic": sum(not s for s in scaffolds),
            "scaffold_entropy": rounded(entropy), "mean_nearest_neighbor_similarity": nearest}


def _pearson(x, y):
    if len(x) < 3 or len(set(x)) == 1 or len(set(y)) == 1:
        return None
    mean_x, mean_y = sum(x) / len(x), sum(y) / len(y)
    sxx = sum((a - mean_x) ** 2 for a in x)
    syy = sum((b - mean_y) ** 2 for b in y)
    sxy = sum((a - mean_x) * (b - mean_y) for a, b in zip(x, y))
    return max(-1.0, min(1.0, sxy / math.sqrt(sxx * syy)))


def _parse_pair(pair, index):
    keys = ("predicted", "docked", "direction_pred", "direction_dock", "same_units", "candidate_id")
    if isinstance(pair, dict):
        values = [pair.get(key) for key in keys]
    elif isinstance(pair, (tuple, list)) and len(pair) in (5, 6):
        values = [*pair, None][:6]
    else:
        raise ValueError("pairs must be 5- or 6-element sequences or dictionaries")
    predicted, docked, direction_pred, direction_dock, same_units, candidate_id = values
    require_finite(predicted, "predicted")
    require_finite(docked, "docked")
    check_direction(direction_pred)
    check_direction(direction_dock)
    if type(same_units) is not bool:
        raise ValueError("same_units must be a boolean")
    return {"predicted": float(predicted), "docked": float(docked), "direction_pred": direction_pred,
            "direction_dock": direction_dock, "same_units": same_units, "candidate_id": candidate_id,
            "index": index}


def surrogate_agreement(pairs):
    """How well the surrogate's predictions track the docking results it is a proxy for.

    ``pairs`` hold ``(predicted, docked, direction_pred, direction_dock, same_units[, candidate_id])``
    or dictionaries with those keys. ``same_units`` is True when the prediction and the docking
    measurement share endpoint and units.

    * ``spearman``/``pearson`` correlate *goodness* (sign flipped for ``minimize``), so ``+1``
      always means the surrogate ranks molecules the way docking does, even if the two endpoints
      have opposite directions. They need at least three pairs and non-constant data, else ``None``.
    * ``mae``/``bias``/``rmse`` are scale-dependent and are only computed when every pair has
      ``same_units`` and equal directions; otherwise they are ``None``.
      ``bias = mean(predicted - docked)``: positive means the surrogate's score *value* is higher
      than docking's (for a ``minimize`` score such as kcal/mol, a less negative prediction).
    * ``spearman_reliable`` is False unless there are at least ``SPEARMAN_MIN_PAIRS`` (8) pairs and the
      correlation is defined: a rank correlation over a handful of molecules is mostly chance.
    * ``worst_disagreements`` lists up to five pairs: by ``|predicted - docked|`` when scales are
      comparable, otherwise (with at least three pairs) by difference in normalized rank.
    """
    parsed = [_parse_pair(pair, index) for index, pair in enumerate(pairs)]
    count = len(parsed)
    result = {"n": count, "spearman": None, "spearman_reliable": False, "pearson": None, "mae": None,
              "bias": None, "rmse": None, "scale_comparable": False, "worst_disagreements_basis": None,
              "worst_disagreements": []}
    if not count:
        return result
    good_pred = [goodness(p["predicted"], p["direction_pred"]) for p in parsed]
    good_dock = [goodness(p["docked"], p["direction_dock"]) for p in parsed]
    pearson = _pearson(good_pred, good_dock)
    spearman = _pearson(rank_normalize(good_pred), rank_normalize(good_dock))
    result["pearson"], result["spearman"] = rounded(pearson), rounded(spearman)
    result["spearman_reliable"] = spearman is not None and count >= SPEARMAN_MIN_PAIRS
    comparable = all(p["same_units"] and p["direction_pred"] == p["direction_dock"] for p in parsed)
    errors = [p["predicted"] - p["docked"] for p in parsed]
    if comparable:
        result["mae"] = _mean([abs(e) for e in errors])
        result["bias"] = _mean(errors)
        result["rmse"] = rounded(math.sqrt(sum(e * e for e in errors) / count))
    result["scale_comparable"] = comparable
    rank_gap = [None] * count
    if count >= 3:
        rank_pred, rank_dock = rank_normalize(good_pred), rank_normalize(good_dock)
        rank_gap = [abs(a - b) for a, b in zip(rank_pred, rank_dock)]
    if comparable:
        basis, keyed = "absolute_error", [(-abs(e), p) for e, p in zip(errors, parsed)]
    elif count >= 3:
        basis, keyed = "rank_difference", [(-g, p) for g, p in zip(rank_gap, parsed)]
    else:
        return result
    keyed.sort(key=lambda item: (item[0], str(item[1]["candidate_id"] or ""), item[1]["index"]))
    result["worst_disagreements_basis"] = basis
    result["worst_disagreements"] = [
        {"candidate_id": p["candidate_id"], "predicted": p["predicted"], "docked": p["docked"],
         "error": rounded(errors[p["index"]]) if comparable else None,
         "rank_difference": rounded(rank_gap[p["index"]])}
        for _, p in keyed[:WORST_DISAGREEMENTS]]
    return result


def _delta_stats(items):
    """``n``/``n_improved``/``fraction_improved``/``mean``/``median``/``best`` over items that have a delta."""
    scored = [i for i in items if i.get("delta") is not None]
    deltas = [float(i["delta"]) for i in scored]
    improved = sum(d > 0 for d in deltas)
    best = min(scored, key=lambda i: (-float(i["delta"]), str(i.get("candidate_id")))) if scored else None
    return {"n": len(deltas), "n_improved": improved, "fraction_improved": _rate(improved, len(deltas)),
            "mean": _mean(deltas), "median": _median(deltas), "best": rounded(max(deltas)) if deltas else None,
            "best_candidate_id": best.get("candidate_id") if best else None}


def parent_improvement_metrics(items):
    """Summarize child-versus-parent improvement, with each kind of baseline reported on its own.

    Each item has ``candidate_id``, ``mode``, ``delta`` (positive = child better than parent, or
    ``None`` when no parent baseline exists) and ``baseline_source`` (``docked_in_run``,
    ``dockstring_dataset`` or ``None``). The two baseline kinds are not like-for-like: an in-run baseline
    is the parent docked with this run's seed and toolchain, a dataset baseline comes from a different
    seed and toolchain and is noisier. ``by_baseline_source`` therefore gives ``n``, ``n_improved``,
    ``fraction_improved``, ``mean``, ``median`` and ``best`` for each source separately (``none`` only
    counts the molecules with no baseline), and ``sources_mixed`` says when the pooled numbers blend both.
    The pooled numbers are kept: ``fraction_improved_of_baselined`` uses only molecules that have a
    baseline as its denominator; ``n_docked`` counts every docked molecule.
    """
    items = list(items)
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("items must be dictionaries")
        if item.get("delta") is not None:
            require_finite(item["delta"], "delta")
        if item.get("baseline_source") not in (*BASELINE_SOURCES, None):
            raise ValueError("Unknown baseline_source")
    pooled = _delta_stats(items)
    per_source = {source: _delta_stats([i for i in items if i.get("baseline_source") == source])
                  for source in BASELINE_SOURCES}
    return {"n_docked": len(items), "n_with_baseline": pooled["n"], "n_improved": pooled["n_improved"],
            "fraction_improved_of_baselined": pooled["fraction_improved"],
            "mean": pooled["mean"], "median": pooled["median"], "best": pooled["best"],
            "best_candidate_id": pooled["best_candidate_id"],
            "sources_mixed": all(per_source[source]["n"] > 0 for source in BASELINE_SOURCES),
            "by_baseline_source": {**per_source,
                                   "none": {"n": sum(i.get("baseline_source") is None for i in items)}}}


def success_metrics(entries, *, direction, n_proposed, score_threshold=None,
                    require_parent_improvement=False, min_parent_improvement=0.0,
                    require_novel=True, reference_available=False, baseline_sources=None, n_attempts=None):
    """Fraction of a round's docked molecules that meet every declared criterion.

    ``entries`` are the round's successfully docked molecules as dicts with ``candidate_id``,
    ``score``, ``parent_improvement`` (delta or ``None``), ``baseline_source`` (where that delta's
    baseline came from, needed only when ``baseline_sources`` is given) and ``novel`` (bool or ``None``).
    A molecule succeeds when it satisfies all active criteria:

    * ``score_threshold``: at least that good in ``direction`` (equality passes);
    * ``require_parent_improvement``: it has a usable parent baseline and beat it by strictly more than
      ``min_parent_improvement`` (a molecule with no baseline cannot succeed). With ``baseline_sources``
      only baselines from those sources are usable, so a run can insist on in-run baselines only;
    * ``require_novel``: it is not an exact member of the reference, applied only when a reference
      is available (otherwise skipped and recorded in ``novelty_applied``).

    Success is *undefined* when neither ``score_threshold`` nor ``require_parent_improvement`` is
    set: no endpoint criterion was declared and none is invented, so no counts or rates are given.
    It is also undefined when ``require_parent_improvement`` is set and docked molecules exist but none
    has a usable baseline: every one would "fail" a test that could not be made, and a 0% success rate
    would read as a real result. ``n_without_usable_baseline`` counts the molecules that lacked one.

    Three rates, each with its denominator in ``denominators``: ``success_rate_of_docked`` divides by
    molecules with a docking score (``docked_ok``), ``success_rate_of_proposed`` by every proposal (so it
    also reflects validity, filtering and selection losses), and ``success_rate_of_slots`` by the docking
    attempts the round spent (``attempts``, given as ``n_attempts``), so failed or interrupted attempts
    that used budget count against it. ``None`` for an unknown or zero denominator.
    """
    entries = list(entries)
    if score_threshold is not None:
        require_finite(score_threshold, "score_threshold")
    if type(n_proposed) is not int or n_proposed < 0:
        raise ValueError("n_proposed must be a non-negative integer")
    if n_attempts is not None and (type(n_attempts) is not int or n_attempts < 0):
        raise ValueError("n_attempts must be None or a non-negative integer")
    if baseline_sources is not None:
        baseline_sources = tuple(baseline_sources)
        if not baseline_sources or any(s not in BASELINE_SOURCES for s in baseline_sources):
            raise ValueError("baseline_sources must be a non-empty subset of " + ", ".join(BASELINE_SOURCES))
    criteria = {"score_threshold": None if score_threshold is None else float(score_threshold),
                "require_parent_improvement": bool(require_parent_improvement),
                "min_parent_improvement": float(min_parent_improvement),
                "require_novel": bool(require_novel),
                "novelty_applied": bool(require_novel and reference_available),
                "baseline_sources": None if baseline_sources is None else list(baseline_sources),
                "direction": direction}
    defined = score_threshold is not None or require_parent_improvement
    result = {"defined": defined, "reason": None if defined else "no endpoint criterion declared",
              "criteria": criteria, "n_success": None, "denominator_docked": len(entries),
              "denominator_proposed": n_proposed,
              "denominators": {"docked_ok": len(entries), "attempts": n_attempts, "proposed": n_proposed},
              "n_without_usable_baseline": None, "success_rate_of_docked": None,
              "success_rate_of_slots": None, "success_rate_of_proposed": None, "successful_candidate_ids": []}

    def usable_delta(entry):
        delta = entry.get("parent_improvement")
        if delta is None or (baseline_sources is not None and entry.get("baseline_source") not in baseline_sources):
            return None
        return delta

    if require_parent_improvement:
        result["n_without_usable_baseline"] = sum(usable_delta(e) is None for e in entries)
        if entries and result["n_without_usable_baseline"] == len(entries):
            result.update(defined=False, reason="parent improvement is required but no docked molecule has a "
                                                "usable parent baseline")
            return result
    if not defined:
        return result
    if entries:
        check_direction(direction)
    winners = []
    for entry in entries:
        if score_threshold is not None and goodness(entry["score"], direction) < goodness(score_threshold, direction):
            continue
        if require_parent_improvement:
            delta = usable_delta(entry)
            if delta is None or not delta > min_parent_improvement:
                continue
        if criteria["novelty_applied"] and entry.get("novel") is not True:
            continue
        winners.append(entry["candidate_id"])
    winners.sort()
    result.update(n_success=len(winners), successful_candidate_ids=winners,
                  success_rate_of_docked=_rate(len(winners), len(entries)),
                  success_rate_of_slots=_rate(len(winners), n_attempts),
                  success_rate_of_proposed=_rate(len(winners), n_proposed))
    return result


def _source_mix(items, key="baseline_source"):
    """Count items per baseline source (``none`` for no baseline)."""
    mix = {source: sum(i.get(key) == source for i in items) for source in BASELINE_SOURCES}
    mix["none"] = sum(i.get(key) is None for i in items)
    return mix


def mode_scorecard(entries, *, direction, promoted_ids=(), successful_ids=None):
    """Per search mode: how many proposals were made, selected, docked and how well they did.

    ``entries`` has one dict per proposal row with ``candidate_id``, ``mode``, ``selected``,
    ``docked`` (an attempt exists), ``docked_ok`` (it produced a score), ``score``,
    ``parent_improvement`` (the latter two ``None`` unless ``docked_ok``) and optionally
    ``baseline_source``. ``n_with_baseline`` counts the mode's docked molecules that have a parent
    baseline and ``baseline_source_mix`` says where every docked molecule's baseline came from
    (``mean_parent_improvement`` blends the sources, and a dataset baseline is noisier than an in-run
    one). ``promoted_ids`` are the molecules that entered the elite archive this round.
    ``successful_ids`` is ``None`` when
    success is undefined, which makes every ``success_rate_of_docked`` ``None``; otherwise a mode's
    rate is its successes divided by its ``n_docked_ok``. The three search modes always appear;
    ``unknown`` appears only when some proposal's mode could not be recovered. ``direction`` may be
    ``None`` only when nothing has a score yet.
    """
    if direction is not None:
        check_direction(direction)
    entries = list(entries)
    promoted = set(promoted_ids)
    successful = None if successful_ids is None else set(successful_ids)
    for entry in entries:
        if entry.get("mode") not in (*MODES, UNKNOWN):
            raise ValueError("entry mode must be local, diverse, explore, or unknown")
        if entry.get("baseline_source") not in (*BASELINE_SOURCES, None):
            raise ValueError("Unknown baseline_source")
    modes = [m for m in (*MODES, UNKNOWN) if m != UNKNOWN or any(e["mode"] == UNKNOWN for e in entries)]
    card = {}
    for mode in modes:
        group = sorted((e for e in entries if e["mode"] == mode), key=lambda e: str(e.get("candidate_id")))
        scored = [e for e in group if e.get("docked_ok")]
        scores = [float(e["score"]) for e in scored]
        deltas = [float(e["parent_improvement"]) for e in scored if e.get("parent_improvement") is not None]
        ok_ids = {e["candidate_id"] for e in scored}
        card[mode] = {
            "n_proposed": len(group),
            "n_selected": sum(bool(e.get("selected")) for e in group),
            "n_docked": sum(bool(e.get("docked")) for e in group),
            "n_docked_ok": len(scored),
            "best_score": _best(scores, direction),
            "median_score": _median(scores),
            "mean_parent_improvement": _mean(deltas),
            "n_with_baseline": len(deltas),
            "baseline_source_mix": _source_mix(scored),
            "n_promoted_elite": sum(e.get("candidate_id") in promoted for e in group if e.get("docked_ok")),
            "success_rate_of_docked": None if successful is None else _rate(len(ok_ids & successful), len(scored)),
        }
    return card


def scaffold_scorecard(entries, *, direction, top_n=10):
    """The ``top_n`` generic scaffolds by best docking score: which series are working.

    ``entries`` are docked molecules with ``candidate_id``, ``smiles``, ``score``, ``mode``,
    ``generic_scaffold`` (``""`` for acyclic molecules, which have no series and are left out) and
    optionally ``parent_improvement``: ``n_with_baseline`` and ``mean_parent_improvement`` then say
    whether the series beats its parents (``None`` when none has a baseline). Ordered best score first,
    ties by scaffold string. ``direction`` may be ``None`` only when no entries are given.
    """
    if direction is not None:
        check_direction(direction)
    elif entries:
        raise ValueError("direction is required to rank scores")
    if type(top_n) is not int or top_n < 0:
        raise ValueError("top_n must be a non-negative integer")
    groups: dict[str, list[dict]] = {}
    for entry in sorted(entries, key=lambda e: e["candidate_id"]):
        if entry["generic_scaffold"]:
            groups.setdefault(entry["generic_scaffold"], []).append(entry)
    rows = []
    for scaffold, group in groups.items():
        best = min(group, key=lambda e: (-goodness(e["score"], direction), e["candidate_id"]))
        deltas = [float(e["parent_improvement"]) for e in group if e.get("parent_improvement") is not None]
        rows.append({"scaffold": scaffold, "n_docked": len(group), "best_score": float(best["score"]),
                     "best_candidate_id": best["candidate_id"], "best_smiles": best.get("smiles"),
                     "mean_score": _mean([float(e["score"]) for e in group]),
                     "n_with_baseline": len(deltas),
                     "mean_parent_improvement": _mean(deltas),
                     "modes": sorted({e["mode"] for e in group})})
    rows.sort(key=lambda r: (-goodness(r["best_score"], direction), r["scaffold"]))
    return rows[:top_n]


def _spread(values):
    return {"n": len(values), "mean": _mean(values), "min": rounded(min(values)) if values else None,
            "max": rounded(max(values)) if values else None}


def similarity_metrics(entries):
    """How close the docked molecules stay to their parent and to the starting seeds (Morgan Tanimoto).

    ``entries`` are docked molecules with ``mode`` and, each ``None`` when it cannot be defined,
    ``parent_similarity`` (to the molecule's own parent; ``None`` without a parent) and
    ``nearest_seed_similarity`` (to the most similar seed; ``None`` without seeds). For each of the two
    metrics the result gives ``n``, ``mean``, ``min`` and ``max`` overall and per search mode; ``n``
    counts only molecules that have a value, and ``n_docked_ok`` is the number of molecules considered,
    so a small ``n`` is visible instead of looking like a population. High values mean tight local
    analogs, low values mean the search left the seeds behind. The three modes always appear; ``unknown``
    appears only when some molecule's mode is unknown.
    """
    entries = list(entries)
    for entry in entries:
        if entry.get("mode") not in (*MODES, UNKNOWN):
            raise ValueError("entry mode must be local, diverse, explore, or unknown")
        for key in ("parent_similarity", "nearest_seed_similarity"):
            if entry.get(key) is not None and not 0.0 <= require_finite(entry[key], key) <= 1.0:
                raise ValueError(f"{key} must be in [0, 1]")
    modes = [m for m in (*MODES, UNKNOWN) if m != UNKNOWN or any(e["mode"] == UNKNOWN for e in entries)]
    result = {"n_docked_ok": len(entries)}
    for key in ("parent_similarity", "nearest_seed_similarity"):
        overall = [float(e[key]) for e in entries if e.get(key) is not None]
        result[key] = {"overall": _spread(overall),
                       "by_mode": {mode: _spread([float(e[key]) for e in entries
                                                  if e["mode"] == mode and e.get(key) is not None])
                                   for mode in modes}}
    return result
