"""Choose which ChemProp-scored molecules deserve a docking slot.

Docking is the scarce resource: a fixed run budget, and a failed attempt still spends a slot.
The surrogate (ChemProp) is a cheap, noisy ranker, so ranking by its score alone would (a) fill
every slot with near-duplicates of one series, (b) starve the diverse/explore molecules whose
predictions are least trustworthy and which can only become elite seeds once they are docked,
and (c) spend slots on molecules that are already known or that DOCKSTRING will reject.

``PortfolioSelector`` therefore picks greedily, one slot at a time, by a weighted mean of

* **potency**: rank-normalized predicted score, direction-aware (``minimize``/``maximize``);
* **diversity**: one minus the largest Tanimoto similarity to what is already selected (and, for
  diverse/explore molecules, to everything docked in earlier rounds);
* **novelty**: one minus the largest similarity to a reference set (diverse/explore only; a
  local-search child is *supposed* to resemble its known parent),

under hard caps (pairwise similarity; per-scaffold count for the modes listed in
``scaffold_cap_modes``, which by default leaves local-search children out because several
children of one parent *are* the local-search product), hard exclusions (known reference
members, molecules DOCKSTRING would reject), and optional per-mode quotas. The scores are
computational proxies; nothing here claims experimental potency.

The algorithm is deterministic: ties are broken by ``candidate_id`` and no randomness is used.
With ``w_potency=1`` and every other feature off it reduces to the controller's reference
``DiverseSelector`` (best-first greedy under a similarity cap).
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
from numbers import Integral, Real
from pathlib import Path

from rdkit import DataStructs

from .dockability import DockabilityChecker, normalized_source_bytes
from .fingerprints import Fingerprinter, FingerprintSpec, check_direction, goodness, rank_normalize
from .provenance import MODES, UNKNOWN, mode_for, provenance_lookup
from .reference_set import ReferenceSet

BACKEND = "portfolio_selector_v1"
REASON_PREFIX = "portfolio_v1"
ALL_MODES = MODES + (UNKNOWN,)
_SOURCE_FILES = ("selector.py", "dockability.py", "fingerprints.py", "provenance.py")
_TIE_DIGITS = 12


def _real(value, name, *, low=None, low_open=False, high=None):
    """Finite real number (bool rejected) within optional bounds, as ``float``."""
    if isinstance(value, bool) or not isinstance(value, Real) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    value = float(value)
    if low is not None and (value <= low if low_open else value < low):
        raise ValueError(f"{name} must be {'>' if low_open else '>='} {low:g}")
    if high is not None and value > high:
        raise ValueError(f"{name} must be <= {high:g}")
    return value


def _mode_tuple(value, name):
    if not isinstance(value, (tuple, list)) or any(not isinstance(m, str) for m in value):
        raise ValueError(f"{name} must be a list of mode names")
    if any(m not in ALL_MODES for m in value) or len(set(value)) != len(value):
        raise ValueError(f"{name} must hold distinct names from local, diverse, explore, unknown")
    return tuple(value)


@dataclass(frozen=True)
class SelectionConfig:
    """Selection weights, hard caps, per-mode quotas, and exclusion switches (validated on creation).

    ``max_per_scaffold`` caps how many selected molecules may share one generic scaffold, but only
    for candidates whose mode is in ``scaffold_cap_modes``. Local-search children are left out by
    default: they are generated as analogs of one known parent, so they share its scaffold by
    design, and capping them would let only ``max_per_scaffold`` of a parent's children ever be
    docked even with spare slots. The count a capped candidate is held to still includes every
    selected molecule of the scaffold, whatever its mode, so a diverse molecule is blocked once
    local children already hold the scaffold. ``("local", "diverse", "explore", "unknown")``
    caps every mode.
    """
    w_potency: float = 0.60
    w_diversity: float = 0.25
    w_novelty: float = 0.15
    max_similarity: float = 0.85
    max_per_scaffold: int | None = 2
    mode_allocation: dict[str, float] | None = None
    novelty_modes: tuple[str, ...] = ("diverse", "explore", "unknown")
    history_diversity_modes: tuple[str, ...] = ("diverse", "explore", "unknown")
    exclude_reference_members: bool = True
    require_dockable: bool = True
    scaffold_cap_modes: tuple[str, ...] = ("diverse", "explore", "unknown")
    # Reserve a fraction of dock slots to bypass scaffold_cap (ε-greedy / within-lineage).
    # Ranked by ChemProp goodness among similarity-feasible, scaffold-capped candidates.
    epsilon: float = 0.0
    epsilon_pool: str = "scaffold_cap"
    # Per-mode predicted-objective gate before quotas. ``{"explore": 0.5}`` keeps only the
    # top half of that mode's pool by ChemProp goodness; unused seats reallocate to local.
    mode_quality_top_fraction: dict[str, float] | None = None

    def __post_init__(self):
        set_ = object.__setattr__
        for name in ("w_potency", "w_diversity", "w_novelty"):
            set_(self, name, _real(getattr(self, name), name, low=0.0))
        if self.w_potency + self.w_diversity <= 0:
            raise ValueError("w_potency + w_diversity must be positive")
        set_(self, "max_similarity", _real(self.max_similarity, "max_similarity", low=0.0, low_open=True, high=1.0))
        set_(self, "epsilon", _real(self.epsilon, "epsilon", low=0.0, high=1.0))
        if self.epsilon_pool not in {"scaffold_cap"}:
            raise ValueError("epsilon_pool must be 'scaffold_cap'")
        cap = self.max_per_scaffold
        if cap is not None and (isinstance(cap, bool) or not isinstance(cap, Integral) or cap < 1):
            raise ValueError("max_per_scaffold must be None or an integer >= 1")
        if cap is not None:
            set_(self, "max_per_scaffold", int(cap))
        allocation = self.mode_allocation
        if allocation is not None:
            if not isinstance(allocation, dict) or not allocation:
                raise ValueError("mode_allocation must be None or a non-empty mapping")
            if any(m not in MODES for m in allocation):
                raise ValueError("mode_allocation keys must be local, diverse, or explore")
            set_(self, "mode_allocation", {m: _real(allocation[m], f"mode_allocation[{m}]", low=0.0, low_open=True)
                                           for m in sorted(allocation)})
        set_(self, "novelty_modes", _mode_tuple(self.novelty_modes, "novelty_modes"))
        set_(self, "history_diversity_modes", _mode_tuple(self.history_diversity_modes, "history_diversity_modes"))
        set_(self, "scaffold_cap_modes", _mode_tuple(self.scaffold_cap_modes, "scaffold_cap_modes"))
        quality = self.mode_quality_top_fraction
        if quality is not None:
            if not isinstance(quality, dict) or not quality:
                raise ValueError("mode_quality_top_fraction must be None or a non-empty mapping")
            if any(m not in MODES for m in quality):
                raise ValueError("mode_quality_top_fraction keys must be local, diverse, or explore")
            set_(self, "mode_quality_top_fraction", {
                m: _real(quality[m], f"mode_quality_top_fraction[{m}]", low=0.0, low_open=True, high=1.0)
                for m in sorted(quality)
            })
        for name in ("exclude_reference_members", "require_dockable"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"{name} must be a boolean")

    def to_dict(self):
        return {"w_potency": self.w_potency, "w_diversity": self.w_diversity, "w_novelty": self.w_novelty,
                "max_similarity": self.max_similarity, "max_per_scaffold": self.max_per_scaffold,
                "scaffold_cap_modes": list(self.scaffold_cap_modes),
                "mode_allocation": None if self.mode_allocation is None else dict(sorted(self.mode_allocation.items())),
                "novelty_modes": list(self.novelty_modes),
                "history_diversity_modes": list(self.history_diversity_modes),
                "exclude_reference_members": self.exclude_reference_members,
                "require_dockable": self.require_dockable,
                "epsilon": self.epsilon,
                "epsilon_pool": self.epsilon_pool,
                "mode_quality_top_fraction": (
                    None if self.mode_quality_top_fraction is None
                    else dict(sorted(self.mode_quality_top_fraction.items()))
                )}

    @classmethod
    def from_dict(cls, data):
        """Inverse of ``to_dict``; unknown keys are an error rather than silently ignored."""
        if not isinstance(data, dict):
            raise ValueError("SelectionConfig.from_dict needs a mapping")
        if set(data) - set(cls.__dataclass_fields__):
            raise ValueError("Unknown selection configuration fields")
        return cls(**data)


class _Item:
    """One candidate annotated for selection (internal, mutable)."""
    __slots__ = ("cid", "smiles", "score", "mode", "scaffold", "fp", "goodness", "potency", "novelty",
                 "history_sim", "selected_sim", "nearest_slot", "competed", "slot", "utility", "pool_rank",
                 "epsilon_pick")

    def __init__(self, cid, smiles, score, mode, scaffold, fp, good):
        self.cid, self.smiles, self.score, self.mode, self.scaffold, self.fp, self.goodness = (
            cid, smiles, score, mode, scaffold, fp, good)
        self.potency = self.novelty = self.utility = self.slot = self.nearest_slot = self.pool_rank = None
        self.history_sim = self.selected_sim = 0.0
        self.competed = False
        self.epsilon_pick = False


def _fmt_sim(value):
    return "n/a" if value is None else f"{value:.2f}"


def _rounded(value):
    return None if value is None else round(float(value), _TIE_DIGITS)


def allocate_quotas(weights, total):
    """Integer quotas summing to ``total`` by largest remainder.

    Remainder ties go to the larger allocation weight, then to the mode name. Remainders are
    compared after rounding so that float noise cannot decide a tie that is exact on paper.
    Weights are scaled by the largest one first, so any finite positive weights work: a sum or
    a product with ``total`` of very large weights would otherwise overflow to infinity (and
    NaN), and a weight too small relative to the largest one simply earns no slot.
    """
    if (not weights or any(not (math.isfinite(w) and w > 0) for w in weights.values()) or isinstance(total, bool)
            or not isinstance(total, Integral) or total < 0):
        raise ValueError("allocate_quotas needs positive finite weights and a non-negative integer total")
    top = max(weights.values())
    shares = {m: w / top for m, w in weights.items()}  # in [0, 1]; the largest weight is exactly 1
    norm = sum(shares.values())
    exact = {m: round(total * share / norm, _TIE_DIGITS) for m, share in shares.items()}
    quotas = {m: math.floor(x) for m, x in exact.items()}
    order = sorted(weights, key=lambda m: (-round(exact[m] - quotas[m], _TIE_DIGITS), -weights[m], m))
    for mode in order[:max(0, total - sum(quotas.values()))]:
        quotas[mode] += 1
    return quotas


class PortfolioSelector:
    """Potency + diversity + novelty selection with per-mode quotas; implements the controller ``Selector``.

    ``uses_context = True`` makes the controller pass the round context as a third argument; the
    optional context supplies search-mode provenance (``generation``) and earlier docking
    attempts (``attempts``) and is never required. ``select_detailed`` also returns a JSON-safe
    report of every decision for the Critic; ``last_report`` keeps the most recent one.

    Quota semantics: with ``mode_allocation`` set, the slot budget is split over the allocated
    modes that actually have candidates (largest remainder). Quotas are entitlements, not
    guarantees: a slot whose mode has no feasible candidate left (similarity or scaffold caps)
    spills to the best feasible candidate of any mode. Modes absent from the allocation, and
    ``unknown`` (no recorded provenance), receive slots only through such spills.

    The report's ``blocked_by`` says why an unselected pool member stayed out, judged against the
    final selection: ``similar_to:<id>@<sim>`` (Tanimoto above ``max_similarity`` to that selected
    molecule, the most similar one), ``scaffold_cap:<scaffold>`` (the candidate's mode is in
    ``scaffold_cap_modes`` and ``max_per_scaffold`` selected molecules, of any mode, already hold its
    scaffold), ``outranked`` (it was feasible and competed for at least one slot but never had the
    best utility), or ``limit_reached`` (it never competed: with quotas, every slot went to other
    modes first, and with ``limit == 0`` there were no slots). ``context_used`` is true whenever a
    context mapping was supplied. ``warnings`` lists, in a fixed order, conditions that make the
    configured quotas weaker than they look: provenance was unavailable (no context) or some pool
    candidates have no recorded mode and so only receive spill slots.
    """
    uses_context = True

    def __init__(self, fingerprint=None, config=None, reference=None, dockability=None):
        if fingerprint is None or isinstance(fingerprint, FingerprintSpec):
            spec = fingerprint or FingerprintSpec()
        elif isinstance(fingerprint, dict):
            try:
                spec = FingerprintSpec.from_settings(fingerprint)
            except KeyError as exc:
                raise ValueError("fingerprint settings need radius, bits, and include_chirality") from exc
        else:
            raise ValueError("fingerprint must be a FingerprintSpec, a settings dict, or None")
        if isinstance(config, dict):
            config = SelectionConfig.from_dict(config)
        if config is not None and not isinstance(config, SelectionConfig):
            raise ValueError("config must be a SelectionConfig or None")
        if reference is not None and not isinstance(reference, ReferenceSet):
            raise ValueError("reference must be a ReferenceSet or None")
        if dockability is not None and not isinstance(dockability, DockabilityChecker):
            raise ValueError("dockability must be a DockabilityChecker or None")
        if reference is not None and reference.fingerprinter.spec != spec:
            # Similarity caps and novelty would otherwise be measured on different bit spaces.
            raise ValueError("The reference set and the selector must use the same fingerprint settings")
        self.config = config or SelectionConfig()
        self.fingerprinter = Fingerprinter(spec)
        self.reference = reference
        self.dockability = (dockability or DockabilityChecker()) if self.config.require_dockable else None
        self.last_report: dict | None = None
        folder = Path(__file__).parent
        digest = hashlib.sha256()
        for name in _SOURCE_FILES:  # line endings normalized: a CRLF checkout and an LF one must agree
            digest.update(normalized_source_bytes(folder / name))
        self._source_sha256 = digest.hexdigest()

    @property
    def signature(self):
        """Everything that changes which molecules are selected, for the run manifest and cache keys."""
        return {"backend": BACKEND, "config": self.config.to_dict(), "fingerprint": self.fingerprinter.signature(),
                "reference": None if self.reference is None else self.reference.signature(),
                "dockability": None if self.dockability is None else self.dockability.signature,
                "source_sha256": self._source_sha256}

    def select(self, candidates, limit, context=None):
        return self.select_detailed(candidates, limit, context)[0]

    def select_detailed(self, candidates, limit, context=None):
        self.last_report = None
        selection, report = self._run(candidates, limit, context)
        self.last_report = report
        return selection, report

    # validation
    def _validate(self, candidates, limit, context):
        if isinstance(limit, bool) or not isinstance(limit, Integral) or limit < 0:
            raise ValueError("limit must be a non-negative integer")
        if not isinstance(candidates, list):
            raise ValueError("candidates must be a list")
        if context is not None and not isinstance(context, dict):
            raise ValueError("context must be a mapping or None")
        seen, endpoints, rows = set(), set(), []
        for row in candidates:
            if not isinstance(row, dict):
                raise ValueError("Each candidate must be a mapping")
            cid, smiles, prediction = row.get("candidate_id"), row.get("canonical_smiles"), row.get("prediction")
            if not isinstance(cid, str) or not cid:
                raise ValueError("Each candidate needs a candidate_id")
            if cid in seen:
                raise ValueError("Duplicate candidate_id")
            seen.add(cid)
            if not isinstance(smiles, str) or not smiles:
                raise ValueError("Each candidate needs a canonical_smiles")
            if (not isinstance(prediction, dict) or not all(isinstance(prediction.get(k), str)
                                                            for k in ("endpoint", "units", "direction"))):
                raise ValueError("Each candidate needs a prediction with score, endpoint, units, and direction")
            check_direction(prediction["direction"])
            score = _real(prediction.get("score"), "prediction score")
            endpoints.add((prediction["endpoint"], prediction["units"], prediction["direction"]))
            rows.append((row, cid, smiles, score, prediction))
        if len(endpoints) > 1:
            raise ValueError("Cannot rank different prediction endpoints")
        return rows, (next(iter(endpoints)) if endpoints else None)

    def _history(self, context):
        """Fingerprints of molecules docked in earlier rounds (advisory: unusable entries are skipped)."""
        attempts = (context or {}).get("attempts")
        if attempts is None:
            return []
        if not isinstance(attempts, list):
            raise ValueError("context attempts must be a list")
        smiles = {a["canonical_smiles"] for a in attempts
                  if isinstance(a, dict) and a.get("status") == "completed"
                  and isinstance(a.get("canonical_smiles"), str)}
        fps = []
        for item in sorted(smiles):
            try:
                fps.append(self.fingerprinter.fingerprint(item))
            except ValueError:
                continue
        return fps

    # selection
    def _run(self, candidates, limit, context):
        config = self.config
        rows, endpoint = self._validate(candidates, limit, context)
        lookup = provenance_lookup((context or {}).get("generation"))
        items = []
        excluded: list[dict] = []
        for row, cid, smiles, score, prediction in rows:
            try:
                fp = self.fingerprinter.fingerprint(smiles)
                scaffold = self.fingerprinter.scaffold(smiles, generic=True)
            except Exception:
                # Tool/SELFIES junk can parse as a Mol but fail Murcko/valence later;
                # skip instead of killing the whole round.
                excluded.append({"candidate_id": cid, "reasons": ["invalid_smiles"]})
                continue
            items.append(_Item(cid, smiles, score, mode_for(row, lookup), scaffold, fp,
                               goodness(score, prediction["direction"])))
        items.sort(key=lambda i: i.cid)
        mode_counts = {m: sum(i.mode == m for i in items) for m in ALL_MODES}

        pool = []
        for item in items:
            reasons = []
            if config.exclude_reference_members and self.reference is not None and item.smiles in self.reference:
                reasons.append("reference_member")
            if self.dockability is not None:
                outcome = self.dockability.check(item.smiles)
                if not outcome.ok:
                    reasons.append("not_dockable:" + "+".join(outcome.reasons))
            if reasons:
                excluded.append({"candidate_id": item.cid, "reasons": reasons})
            else:
                pool.append(item)

        pool.sort(key=lambda i: (-i.goodness, i.cid))
        for rank, (item, value) in enumerate(zip(pool, rank_normalize([i.goodness for i in pool])), start=1):
            item.pool_rank, item.potency = rank, value
        use_reference = self.reference is not None and len(self.reference) > 0
        if use_reference:
            for item in pool:
                item.novelty = self.reference.novelty(item.smiles)
        history = self._history(context)
        if history:
            for item in pool:
                if item.mode in config.history_diversity_modes:
                    item.history_sim = max(DataStructs.BulkTanimotoSimilarity(item.fp, history))

        n_eps = 0
        if config.epsilon > 0 and limit > 0 and config.max_per_scaffold is not None:
            n_eps = min(limit, max(1, int(round(config.epsilon * limit))))
        main_limit = limit - n_eps

        quotas = None
        if config.mode_allocation is not None:
            present = {m: w for m, w in config.mode_allocation.items() if any(i.mode == m for i in pool)}
            quotas = allocate_quotas(present, min(main_limit, len(pool))) if present else {}
        remaining = dict(quotas or {})
        quality_info = self._apply_mode_quality_gate(pool, remaining)
        quality_ok = quality_info.pop("ok_ids", None) if quality_info else None

        selected = self._greedy(pool, main_limit, remaining, quality_ok=quality_ok)
        selected, epsilon_info = self._epsilon_fill(pool, selected, n_eps, limit)
        blocked = self._blocked(pool, selected)
        warnings = self._warnings(pool, context)
        report = self._report(
            items, pool, selected, excluded, mode_counts, quotas, limit, context, blocked, warnings,
            epsilon_info=epsilon_info,
        )
        if quality_info:
            report = {**report, "mode_quality_gate": quality_info}
        return [{"candidate_id": i.cid, "reason": self._reason(i, len(pool), limit, endpoint)} for i in selected], report

    def _utility(self, item):
        config = self.config
        numerator = denominator = 0.0
        if config.w_potency > 0:
            numerator, denominator = numerator + config.w_potency * item.potency, denominator + config.w_potency
        if config.w_diversity > 0:
            closest = max(item.selected_sim, item.history_sim)  # history_sim is 0.0 for modes that ignore history
            numerator, denominator = numerator + config.w_diversity * (1.0 - closest), denominator + config.w_diversity
        if config.w_novelty > 0 and item.novelty is not None and item.mode in config.novelty_modes:
            numerator, denominator = numerator + config.w_novelty * item.novelty, denominator + config.w_novelty
        return numerator / denominator

    def _over_scaffold_cap(self, item, scaffold_counts):
        """Whether ``item`` is held to the scaffold cap and its scaffold is already full.

        ``scaffold_counts`` counts selected molecules of every mode; only the candidate's own mode decides
        whether the cap binds it. Acyclic molecules (empty scaffold) are never capped.
        """
        cap = self.config.max_per_scaffold
        return (cap is not None and bool(item.scaffold) and item.mode in self.config.scaffold_cap_modes
                and scaffold_counts.get(item.scaffold, 0) >= cap)

    def _feasible(self, item, scaffold_counts):
        return item.selected_sim <= self.config.max_similarity and not self._over_scaffold_cap(item, scaffold_counts)

    def _apply_mode_quality_gate(self, pool, remaining):
        """Drop weak mode-quota candidates; reallocate emptied quotas to local.

        Returns a report dict (possibly empty). Mutates ``remaining`` in place.
        ``ok_ids`` is the set of candidate IDs that may fill gated mode seats.
        """
        fracs = self.config.mode_quality_top_fraction
        if not fracs:
            return {}
        by_mode: dict[str, list] = {}
        for item in pool:
            by_mode.setdefault(item.mode, []).append(item)
        ok_ids: set[str] = {i.cid for i in pool}
        gated_out: dict[str, list[str]] = {}
        thresholds: dict[str, float] = {}
        reallocated = {}
        for mode, frac in fracs.items():
            members = by_mode.get(mode) or []
            if not members:
                continue
            ranked = sorted(members, key=lambda i: (-i.goodness, i.cid))
            # Top-fraction keep count (at least one when the mode has any candidates).
            keep_n = max(1, int(len(ranked) * float(frac) + 1e-12))
            keep = {i.cid for i in ranked[:keep_n]}
            thresholds[mode] = float(ranked[keep_n - 1].goodness)
            dropped = [i.cid for i in ranked[keep_n:]]
            if dropped:
                gated_out[mode] = dropped
                ok_ids -= set(dropped)
            # If nothing competitive remains for this mode's quota, give seats to local.
            if mode in remaining and remaining[mode] > 0 and not any(i.cid in keep for i in members):
                spare = remaining.pop(mode)
                reallocated[mode] = spare
                remaining["local"] = remaining.get("local", 0) + spare
            elif mode in remaining and keep_n < remaining[mode]:
                # Soft shrink: do not force more gated seats than competitive candidates.
                spare = remaining[mode] - keep_n
                remaining[mode] = keep_n
                if spare > 0:
                    reallocated[mode] = reallocated.get(mode, 0) + spare
                    remaining["local"] = remaining.get("local", 0) + spare
        return {
            "top_fraction": dict(fracs),
            "thresholds_goodness": thresholds,
            "gated_out": gated_out,
            "reallocated_to_local": reallocated,
            "ok_ids": ok_ids,
        }

    def _greedy(self, pool, limit, remaining, quality_ok=None):
        """Fill slots one at a time; ``remaining`` (mode -> unfilled quota) is updated in place."""
        allocation = self.config.mode_allocation or {}
        pool_fps = [i.fp for i in pool]
        selected, scaffold_counts = [], {}
        while len(selected) < limit:
            feasible = [i for i in pool if i.slot is None and self._feasible(i, scaffold_counts)]
            if not feasible:
                break
            choices, serving = feasible, None
            for mode in sorted((m for m, left in remaining.items() if left > 0),
                               key=lambda m: (-remaining[m], -allocation.get(m, 0.0), m)):
                in_mode = [
                    i for i in feasible
                    if i.mode == mode and (quality_ok is None or i.cid in quality_ok)
                ]
                if in_mode:
                    choices, serving = in_mode, mode
                    break
            # When no gated mode seat remains, never force gated-out weak explores
            # into leftover slots — leave the seat empty / already reallocated.
            if serving is None and quality_ok is not None:
                gated_modes = set(self.config.mode_quality_top_fraction or {})
                preferred = [
                    i for i in feasible
                    if i.mode not in gated_modes or i.cid in quality_ok
                ]
                if not preferred:
                    break
                choices = preferred
            utilities = {}
            for item in choices:
                item.competed = True
                utilities[item.cid] = _rounded(self._utility(item))
            best = min(choices, key=lambda i: (-utilities[i.cid], i.cid))
            best.slot, best.utility = len(selected) + 1, utilities[best.cid]
            selected.append(best)
            if best.scaffold:
                scaffold_counts[best.scaffold] = scaffold_counts.get(best.scaffold, 0) + 1
            if serving is not None:
                remaining[serving] -= 1
            for item, sim in zip(pool, DataStructs.BulkTanimotoSimilarity(best.fp, pool_fps)):
                if item.slot is None and sim > item.selected_sim:  # strict: ties keep the earlier slot as "nearest"
                    item.selected_sim, item.nearest_slot = sim, best.slot
        return selected

    def _scaffold_counts(self, selected):
        counts = {}
        for item in selected:
            if item.scaffold:
                counts[item.scaffold] = counts.get(item.scaffold, 0) + 1
        return counts

    def _epsilon_fill(self, pool, selected, n_eps, total_limit):
        """Fill reserved slots by bypassing scaffold_cap (ChemProp-ranked).

        Still respects ``max_similarity``. If no scaffold-capped candidates remain, falls back to
        one normal feasible greedy step per leftover slot so dock budget is not wasted.
        """
        info = {
            "n_requested": int(n_eps),
            "n_filled": 0,
            "n_scaffold_cap": 0,
            "n_fallback": 0,
            "pool": self.config.epsilon_pool,
            "picks": [],
        }
        if n_eps <= 0:
            return selected, info
        pool_fps = [i.fp for i in pool]
        for _ in range(n_eps):
            if len(selected) >= total_limit:
                break
            counts = self._scaffold_counts(selected)
            capped = [
                i for i in pool
                if i.slot is None
                and i.selected_sim <= self.config.max_similarity
                and self._over_scaffold_cap(i, counts)
            ]
            fallback = False
            if capped:
                best = min(capped, key=lambda i: (-i.goodness, i.cid))
                info["n_scaffold_cap"] += 1
            else:
                feasible = [
                    i for i in pool
                    if i.slot is None and self._feasible(i, counts)
                ]
                if not feasible:
                    break
                utilities = {i.cid: _rounded(self._utility(i)) for i in feasible}
                for i in feasible:
                    i.competed = True
                best = min(feasible, key=lambda i: (-utilities[i.cid], i.cid))
                best.utility = utilities[best.cid]
                fallback = True
                info["n_fallback"] += 1
            best.slot = len(selected) + 1
            best.epsilon_pick = True
            if best.utility is None:
                best.utility = _rounded(self._utility(best))
            selected.append(best)
            info["picks"].append(
                {"candidate_id": best.cid, "via": "fallback" if fallback else "scaffold_cap",
                 "predicted": best.score, "scaffold": best.scaffold}
            )
            info["n_filled"] += 1
            for item, sim in zip(pool, DataStructs.BulkTanimotoSimilarity(best.fp, pool_fps)):
                if item.slot is None and sim > item.selected_sim:
                    item.selected_sim, item.nearest_slot = sim, best.slot
        return selected, info

    def _blocked(self, pool, selected):
        """Why each unselected pool member stayed out, judged against the final selection."""
        counts = {}
        for item in selected:
            counts[item.scaffold] = counts.get(item.scaffold, 0) + 1
        blocked = {}
        for item in pool:
            if item.slot is not None:
                continue
            if item.selected_sim > self.config.max_similarity:
                blocked[item.cid] = f"similar_to:{selected[item.nearest_slot - 1].cid}@{item.selected_sim:.2f}"
            elif self._over_scaffold_cap(item, counts):
                blocked[item.cid] = f"scaffold_cap:{item.scaffold}"
            else:
                blocked[item.cid] = "outranked" if item.competed else "limit_reached"
        return blocked

    def _reason(self, item, pool_size, limit, endpoint):
        # selected_sim is the largest similarity to molecules chosen *before* this one.
        nearest = None if item.slot == 1 else item.selected_sim
        eps = " | epsilon=scaffold_cap" if item.epsilon_pick else ""
        return (f"{REASON_PREFIX} | mode={item.mode} | predicted={item.score:.3f} {endpoint[1]} "
                f"(pool rank {item.pool_rank}/{pool_size}) | utility={item.utility:.3f} | "
                f"novelty={_fmt_sim(item.novelty)} | nearest_selected={_fmt_sim(nearest)} | "
                f"slot={item.slot}/{limit}{eps}")

    def _warnings(self, pool, context):
        """Why the configured mode quotas may not do what they say (empty when nothing is wrong)."""
        warnings = []
        if self.config.mode_allocation is None:
            return warnings
        if context is None:
            warnings.append("mode_allocation is configured but no context was supplied, so search-mode provenance "
                            "was unavailable: modes come from each proposal's parent_id alone (local when it has "
                            "one, otherwise unknown)")
        unknown = sum(item.mode == UNKNOWN for item in pool)
        if unknown:
            warnings.append(f"mode_allocation is configured but {unknown} of {len(pool)} pool candidates have "
                            f"mode 'unknown' (no provenance): the quotas cannot be applied to them and they only "
                            f"receive spill slots")
        return warnings

    def _report(self, items, pool, selected, excluded, mode_counts, quotas, limit, context, blocked, warnings,
                epsilon_info=None):
        return {
            "schema_version": 1, "backend": BACKEND, "config": self.config.to_dict(), "limit": int(limit),
            "context_used": context is not None,
            "counts": {"candidates": len(items), "excluded": len(excluded), "pool": len(pool), "selected": len(selected)},
            "quotas": None if quotas is None else {m: quotas[m] for m in ALL_MODES if m in quotas},
            "modes": {m: n for m, n in mode_counts.items() if n},
            "epsilon": epsilon_info or {"n_requested": 0, "n_filled": 0, "picks": []},
            "excluded": excluded, "warnings": warnings,
            "ranked": [{"candidate_id": i.cid, "mode": i.mode, "predicted": i.score, "pool_rank": i.pool_rank,
                        "potency_term": _rounded(i.potency), "novelty": _rounded(i.novelty), "scaffold": i.scaffold,
                        "selected": i.slot is not None, "slot": i.slot, "utility": i.utility,
                        "epsilon_pick": bool(i.epsilon_pick),
                        "blocked_by": blocked.get(i.cid)} for i in pool],
            "selected": [i.cid for i in selected]}
