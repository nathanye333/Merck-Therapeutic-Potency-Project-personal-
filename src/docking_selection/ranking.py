"""Rank docked molecules and maintain the elite archive that seeds local search.

The archive is a pure function of the docking history: it is replayed from every completed
docking attempt, so it can always be rebuilt from the SQLite ledger and never needs its own
persistence. Replay order is fixed (best first, ties by ``candidate_id``), so the result does
not depend on the order records are supplied in.

Every comparison is direction-aware (``minimize``/``maximize``) through
``fingerprints.goodness`` and is only made between measurements that share one
(endpoint, units, direction); anything else raises ``ValueError`` rather than being coerced.
"""
from __future__ import annotations

from dataclasses import dataclass

from rdkit import DataStructs

from .fingerprints import DIRECTIONS, goodness, rank_normalize, require_finite
from .provenance import MODES, UNKNOWN

MODE_NAMES = (*MODES, UNKNOWN)
# Modes whose molecules are not parent-conditioned: an elite from one of these means a
# non-local search found a new lead, which the planner treats as a cross-mode promotion.
CROSS_MODES = ("diverse", "explore")


def _optional_text(value, name):
    if value is not None and not isinstance(value, str):
        raise ValueError(f"{name} must be a string or None")


@dataclass(frozen=True)
class DockedRecord:
    """One successfully docked molecule plus where it came from."""
    candidate_id: str
    smiles: str
    score: float
    endpoint: str
    units: str
    direction: str
    round_id: int
    mode: str = UNKNOWN
    seed_id: str | None = None
    parent_id: str | None = None
    predicted_score: float | None = None
    predicted_endpoint: str | None = None
    predicted_units: str | None = None
    predicted_direction: str | None = None

    def __post_init__(self):
        for name in ("candidate_id", "smiles", "endpoint", "units"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        require_finite(self.score, "score")
        if self.direction not in DIRECTIONS:
            raise ValueError("direction must be 'minimize' or 'maximize'")
        if type(self.round_id) is not int or self.round_id < 0:
            raise ValueError("round_id must be a non-negative integer")
        if self.mode not in MODE_NAMES:
            raise ValueError("mode must be local, diverse, explore, or unknown")
        _optional_text(self.seed_id, "seed_id")
        _optional_text(self.parent_id, "parent_id")
        if self.predicted_score is not None:
            require_finite(self.predicted_score, "predicted_score")
        for name in ("predicted_endpoint", "predicted_units"):
            _optional_text(getattr(self, name), name)
        if self.predicted_direction is not None and self.predicted_direction not in DIRECTIONS:
            raise ValueError("predicted_direction must be 'minimize' or 'maximize'")

    @property
    def measurement_key(self):
        return (self.endpoint, self.units, self.direction)

    def to_dict(self):
        return {"candidate_id": self.candidate_id, "smiles": self.smiles, "score": float(self.score),
                "endpoint": self.endpoint, "units": self.units, "direction": self.direction,
                "round_id": self.round_id, "mode": self.mode, "seed_id": self.seed_id,
                "parent_id": self.parent_id,
                "predicted_score": None if self.predicted_score is None else float(self.predicted_score),
                "predicted_endpoint": self.predicted_endpoint, "predicted_units": self.predicted_units,
                "predicted_direction": self.predicted_direction}


def validated_records(records):
    """Return ``records`` as a list after checking types, unique IDs, and a single endpoint.

    Duplicate IDs are rejected because the same molecule listed twice would make "best first,
    ties by candidate_id" ambiguous; the bridge already keeps one record per molecule.
    """
    items = list(records)
    if not all(isinstance(item, DockedRecord) for item in items):
        raise ValueError("records must be DockedRecord instances")
    if len({item.candidate_id for item in items}) != len(items):
        raise ValueError("Duplicate candidate_id in docked records")
    if len({item.measurement_key for item in items}) > 1:
        raise ValueError("Cannot rank different docking endpoints")
    return items


def order_key(record):
    """Best first; ties broken by ``candidate_id`` so the order never depends on input order."""
    return (-goodness(record.score, record.direction), record.candidate_id)


def rank_records(records):
    """Best-first ranking with a 1-based ``rank`` and a ``percentile`` (1.0 best, 0.0 worst).

    Tied scores keep distinct ranks (ordered by ``candidate_id``) but share a percentile, because
    ``rank_normalize`` gives ties their average rank.
    """
    ordered = sorted(validated_records(records), key=order_key)
    percentiles = rank_normalize([goodness(r.score, r.direction) for r in ordered])
    return [{**record.to_dict(), "rank": position, "percentile": percentile}
            for position, (record, percentile) in enumerate(zip(ordered, percentiles), 1)]


@dataclass(frozen=True)
class EliteConfig:
    """Admission rules for the elite archive."""
    max_size: int = 10
    niche_similarity: float = 0.70
    max_per_scaffold: int | None = None
    score_threshold: float | None = None

    def __post_init__(self):
        if type(self.max_size) is not int or self.max_size < 1:
            raise ValueError("max_size must be an integer >= 1")
        niche = require_finite(self.niche_similarity, "niche_similarity")
        if not 0.0 < niche <= 1.0:
            raise ValueError("niche_similarity must be in (0, 1]")
        object.__setattr__(self, "niche_similarity", niche)
        if self.max_per_scaffold is not None and (
                type(self.max_per_scaffold) is not int or self.max_per_scaffold < 1):
            raise ValueError("max_per_scaffold must be None or an integer >= 1")
        if self.score_threshold is not None:
            object.__setattr__(self, "score_threshold", require_finite(self.score_threshold, "score_threshold"))

    @property
    def threshold_declared(self):
        """Whether an absolute score bar was set.

        Without one the archive is only the diverse top-``max_size`` of everything docked so far: in a
        young run nearly every docked molecule is "elite", so being elite (and a cross-mode promotion into
        the archive) says little about quality. Reports state this rather than leave it to be inferred.
        """
        return self.score_threshold is not None

    def to_dict(self):
        return {"max_size": self.max_size, "niche_similarity": self.niche_similarity,
                "max_per_scaffold": self.max_per_scaffold, "score_threshold": self.score_threshold}


def _check_round(value, name, allow_none):
    if value is None and allow_none:
        return
    if type(value) is not int:
        raise ValueError(f"{name} must be an integer")


def build_elite_archive(records, config, fingerprinter, *, up_to_round=None):
    """Replay the docking history into an elite archive.

    Records from rounds after ``up_to_round`` are ignored. The rest are walked best-first and
    admitted if they pass, in order: the absolute ``score_threshold`` ("at least this good",
    equality passes), the niche rule (a molecule whose Tanimoto to an already-admitted, better
    elite is strictly greater than ``niche_similarity`` is dominated by it, so near-analogs of
    one lead cannot fill the archive; ``niche_similarity=1.0`` turns the rule off), and the
    generic-scaffold cap (acyclic molecules are exempt).

    Replay stops as soon as the archive holds ``max_size`` members. ``rejected`` lists only the
    records examined before that point; ``n_not_considered`` counts the worse records after it
    and they are never enumerated, because a long run's history can be large.
    """
    if not isinstance(config, EliteConfig):
        raise ValueError("config must be an EliteConfig")
    _check_round(up_to_round, "up_to_round", allow_none=True)
    items = validated_records(records)
    considered = sorted((r for r in items if up_to_round is None or r.round_id <= up_to_round),
                        key=order_key)
    members, rejected = [], []
    admitted_fps: list = []
    scaffold_counts: dict[str, int] = {}
    position = 0
    while position < len(considered) and len(members) < config.max_size:
        record = considered[position]
        position += 1
        if config.score_threshold is not None and \
                goodness(record.score, record.direction) < goodness(config.score_threshold, record.direction):
            rejected.append({"candidate_id": record.candidate_id, "reason": "below_threshold"})
            continue
        fp = None
        if config.niche_similarity < 1.0 and members:
            fp = fingerprinter.fingerprint(record.smiles)
            sims = DataStructs.BulkTanimotoSimilarity(fp, admitted_fps)
            nearest = max(sims)
            if nearest > config.niche_similarity:
                # The first index with the maximum is the better elite (members are best-first).
                dominator = members[sims.index(nearest)]["candidate_id"]
                rejected.append({"candidate_id": record.candidate_id,
                                 "reason": f"dominated_by:{dominator}@{nearest:.2f}"})
                continue
        scaffold = ""
        if config.max_per_scaffold is not None:
            scaffold = fingerprinter.scaffold(record.smiles, generic=True)
            if scaffold and scaffold_counts.get(scaffold, 0) >= config.max_per_scaffold:
                rejected.append({"candidate_id": record.candidate_id, "reason": f"scaffold_cap:{scaffold}"})
                continue
            if scaffold:
                scaffold_counts[scaffold] = scaffold_counts.get(scaffold, 0) + 1
        admitted_fps.append(fp if fp is not None else fingerprinter.fingerprint(record.smiles))
        members.append({**record.to_dict(), "rank": len(members) + 1, "admitted_round": record.round_id})
    return {"config": config.to_dict(), "up_to_round": up_to_round, "members": members,
            "rejected": rejected, "n_not_considered": len(considered) - position}


def _dominator_of(reason):
    """Candidate ID named in a ``dominated_by:<id>@<sim>`` rejection reason."""
    return reason[len("dominated_by:"):].rsplit("@", 1)[0]


def archive_transition(records, config, fingerprinter, round_id):
    """Archive before and after ``round_id`` plus what changed; returns ``(changes, before, after)``.

    ``archive_changes`` is the changes dict alone. Analysis calls this variant so the after-archive
    is replayed once and reused for the member list.
    """
    _check_round(round_id, "round_id", allow_none=False)
    items = validated_records(records)
    before = build_elite_archive(items, config, fingerprinter, up_to_round=round_id - 1)
    after = build_elite_archive(items, config, fingerprinter, up_to_round=round_id)
    before_members = {m["candidate_id"]: m for m in before["members"]}
    after_ids = [m["candidate_id"] for m in after["members"]]
    after_set = set(after_ids)
    promoted_members = [m for m in after["members"] if m["candidate_id"] not in before_members]
    promoted_ids = {m["candidate_id"] for m in promoted_members}
    after_rejections = {r["candidate_id"]: r["reason"] for r in after["rejected"]}

    def outranks(better, worse):
        return (-goodness(better["score"], better["direction"]), better["candidate_id"]) < \
            (-goodness(worse["score"], worse["direction"]), worse["candidate_id"])

    demoted, replaced = [], {m["candidate_id"]: [] for m in promoted_members}
    size_limited = []
    for member in before["members"]:
        cid = member["candidate_id"]
        if cid in after_set:
            continue
        reason = after_rejections.get(cid)
        if reason is None:
            # Never examined: the archive filled with better records before replay reached it.
            demoted.append({"candidate_id": cid, "reason": "archive_full"})
            size_limited.append(member)
        elif reason.startswith("dominated_by:"):
            dominator = _dominator_of(reason)
            if dominator in promoted_ids:
                demoted.append({"candidate_id": cid, "reason": "displaced"})
                replaced[dominator].append(cid)
            else:
                demoted.append({"candidate_id": cid, "reason": "dominated"})
        else:
            demoted.append({"candidate_id": cid, "reason": "dominated"})
            # A scaffold-cap demotion is credited to the best promoted entry that shares its scaffold.
            # That entry always outranks the member (an entry from the series that filled the cap ahead
            # of it must be better, and the first match is the best), so ``outranks`` only guards the invariant.
            scaffold = fingerprinter.scaffold(member["smiles"], generic=True)
            for entry in promoted_members:
                if scaffold and outranks(entry, member) and \
                        fingerprinter.scaffold(entry["smiles"], generic=True) == scaffold:
                    replaced[entry["candidate_id"]].append(cid)
                    break
    # Size-limit demotions are paired worst-first with the worst promoted entry that still
    # outranks them and has not yet been credited, so each entry that pushed one out is named once.
    credited: set[str] = set()
    for member in sorted(size_limited, key=lambda m: (-goodness(m["score"], m["direction"]), m["candidate_id"]),
                         reverse=True):
        candidates = [e for e in promoted_members if outranks(e, member)]
        fresh = [e for e in candidates if e["candidate_id"] not in credited] or candidates
        if fresh:
            chosen = fresh[-1]  # promoted_members is best-first, so the last is the worst
            credited.add(chosen["candidate_id"])
            replaced[chosen["candidate_id"]].append(member["candidate_id"])
    # Credits are appended best-first already (members are visited in before-archive order and size-limit
    # members are always the worst); sorting by before-archive position pins that as the output contract.
    order = {cid: index for index, cid in enumerate(before_members)}
    promoted = [{"candidate_id": m["candidate_id"], "smiles": m["smiles"], "score": m["score"],
                 "mode": m["mode"], "seed_id": m["seed_id"], "parent_id": m["parent_id"],
                 "rank_after": m["rank"],
                 "replaced": sorted(replaced[m["candidate_id"]], key=order.__getitem__),
                 "cross_mode": m["mode"] in CROSS_MODES, "origin": m["mode"],
                 # A record docked in an earlier round can re-enter when a round displaces its niche-mate;
                 # it is a change to the archive, but not something this round discovered.
                 "admitted_round": m["admitted_round"], "resurrected": m["admitted_round"] < round_id}
                for m in promoted_members]
    changes = {"before": list(before_members), "after": after_ids, "promoted": promoted,
               "demoted": demoted, "unchanged": [cid for cid in after_ids if cid in before_members]}
    return changes, before, after


def archive_changes(records, config, fingerprinter, round_id):
    """What ``round_id`` did to the elite archive.

    ``promoted`` = in the archive after the round but not before (best first); ``demoted`` = the
    reverse; a member present in both is ``unchanged`` even if its rank number moved.

    Demotion reasons: ``displaced`` (a promoted record, better and more similar than
    ``niche_similarity``, took its niche), ``dominated`` (excluded by a rule other than a promoted
    niche-mate, namely the scaffold cap), ``archive_full`` (never examined: pushed out only by the
    size limit). ``resurrected`` marks a promoted record that was docked in an earlier round. Each promoted entry's ``replaced`` lists the demoted IDs credited to it: the niche
    dominator, the best promoted entry sharing the scaffold, or, for size-limit pushes, a worst-first
    pairing with the worst promoted entry that outranks the demoted record.
    """
    return archive_transition(records, config, fingerprinter, round_id)[0]
