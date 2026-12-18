"""Persistent diverse docking archive for plateau backtrack reseed.

Per-run archive lives under ``runs/<id>/backtrack_archive.json``. An optional
global archive (``data/f2_global_backtrack.json``) seeds empty runs and absorbs
new near-hits so prior-run diversity is not discarded on a fresh signature.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterable

from pydantic import BaseModel, ConfigDict, Field
from rdkit import Chem, DataStructs

from strategy_planner.schemas import DockstringSeedPick, EliteMolecule

DEFAULT_SCORE_THRESHOLD = -11.0
DEFAULT_MAX_SIMILARITY = 0.55
DEFAULT_MAX_SIZE = 32
DEFAULT_MAX_PER_SCAFFOLD = 1
DEFAULT_GLOBAL_MAX_SIZE = 64
ARCHIVE_FILE = "backtrack_archive.json"
DEFAULT_GLOBAL_ARCHIVE_FILE = "f2_global_backtrack.json"


class BacktrackMember(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_id: str
    smiles: str
    score: float
    first_seen_round: int = 0
    last_seen_round: int = 0
    scaffold: str | None = None
    source: str = "in_run_dock"
    # Metric provenance (optional for legacy archives).
    objective_score: float | None = None
    raw_docking_score: float | None = None
    qed: float | None = None
    metric_kind: str | None = None
    metric_weight: float | None = None


class BacktrackArchive(BaseModel):
    model_config = ConfigDict(extra="forbid")

    updated_round: int = 0
    config: dict[str, Any] = Field(default_factory=dict)
    members: list[BacktrackMember] = Field(default_factory=list)


def archive_metric_kind(archive: BacktrackArchive | None) -> str | None:
    """Return archive-level metric kind, falling back to unanimous member kinds."""
    if archive is None:
        return None
    cfg = archive.config if isinstance(archive.config, dict) else {}
    kind = cfg.get("metric_kind")
    if isinstance(kind, str) and kind.strip():
        return kind.strip()
    kinds = {
        m.metric_kind
        for m in archive.members
        if isinstance(m.metric_kind, str) and m.metric_kind.strip()
    }
    if len(kinds) == 1:
        return next(iter(kinds))
    return None


def archive_metric_compatible(
    archive: BacktrackArchive | None,
    *,
    required_kind: str | None,
    required_weight: float | None = None,
) -> bool:
    """True when archive is empty/missing or matches the campaign metric.

    Legacy archives with members but no metric metadata are incompatible with a
    required kind (avoids treating raw-F2 scores as f2_qed_pen f-units).
    """
    if archive is None or not archive.members:
        return True
    if not required_kind:
        return True
    kind = archive_metric_kind(archive)
    if kind is None or kind != required_kind:
        return False
    if required_weight is None:
        return True
    cfg = archive.config if isinstance(archive.config, dict) else {}
    weight = cfg.get("metric_weight")
    if weight is None:
        weights = {
            float(m.metric_weight)
            for m in archive.members
            if m.metric_weight is not None
        }
        if len(weights) == 1:
            weight = next(iter(weights))
    if weight is None:
        return True
    return abs(float(weight) - float(required_weight)) < 1e-9


def _fingerprinter():
    from docking_selection.fingerprints import Fingerprinter

    return Fingerprinter()


def _canonical(smiles: str, fingerprinter) -> str | None:
    try:
        mol = fingerprinter.mol(smiles)
    except ValueError:
        return None
    return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)


def _passes_threshold(score: float, threshold: float, *, direction: str = "minimize") -> bool:
    if direction == "minimize":
        return float(score) <= float(threshold)
    return float(score) >= float(threshold)


def _better(a: float, b: float, *, direction: str = "minimize") -> bool:
    if direction == "minimize":
        return float(a) < float(b)
    return float(a) > float(b)


def _max_sim_to_fps(fp, fps) -> float:
    if not fps:
        return 0.0
    return float(max(DataStructs.BulkTanimotoSimilarity(fp, fps)))


def update_backtrack_archive(
    prev: BacktrackArchive | None,
    new_docked: Iterable[dict[str, Any]],
    *,
    round_id: int,
    score_threshold: float = DEFAULT_SCORE_THRESHOLD,
    max_similarity: float = DEFAULT_MAX_SIMILARITY,
    max_per_scaffold: int = DEFAULT_MAX_PER_SCAFFOLD,
    max_size: int = DEFAULT_MAX_SIZE,
    direction: str = "minimize",
    fingerprinter=None,
    member_source: str = "in_run_dock",
) -> BacktrackArchive:
    """Admit successful docks past threshold; never drop solely because run-best improved.

    Diversity is Pareto-style on (score, fingerprint): a candidate too similar to archive
    members replaces every near-neighbor it strictly beats on score; if any near-neighbor is
    equal/better, the candidate is dominated and rejected. When full, also replace the global
    worst if the new dock is better and remains diverse vs the rest.
    """
    fp = fingerprinter or _fingerprinter()
    members = list(prev.members) if prev is not None else []
    by_smiles = {m.smiles: m for m in members}

    # Prepare new candidates (threshold + canonicalize), best-first.
    # Tuple: score, cid, smiles, scaffold, source, extras
    candidates: list[tuple[float, str, str, str | None, str, dict[str, Any]]] = []
    for row in new_docked:
        if not isinstance(row, dict):
            continue
        score = row.get("score")
        smiles = row.get("smiles") or row.get("canonical_smiles")
        cid = row.get("candidate_id")
        if score is None or not isinstance(smiles, str) or not isinstance(cid, str):
            continue
        if not _passes_threshold(float(score), score_threshold, direction=direction):
            continue
        canonical = _canonical(smiles, fp)
        if canonical is None:
            continue
        try:
            scaffold = fp.scaffold(canonical)
        except ValueError:
            scaffold = None
        src = row.get("source") if isinstance(row.get("source"), str) else member_source
        extras: dict[str, Any] = {}
        for key in (
            "objective_score",
            "raw_docking_score",
            "qed",
            "metric_kind",
            "metric_weight",
        ):
            if row.get(key) is not None:
                extras[key] = row.get(key)
        candidates.append(
            (float(score), cid, canonical, scaffold, src or member_source, extras)
        )

    if direction == "minimize":
        candidates.sort(key=lambda t: (t[0], t[1]))
    else:
        candidates.sort(key=lambda t: (-t[0], t[1]))

    def _indexes(
        current: list[BacktrackMember],
    ) -> tuple[dict[str, BacktrackMember], dict[str, object], dict[str, int]]:
        smiles_map = {m.smiles: m for m in current}
        fps: dict[str, object] = {}
        for member in current:
            try:
                fps[member.smiles] = fp.fingerprint(member.smiles)
            except ValueError:
                continue
        scaffolds: dict[str, int] = {}
        for member in current:
            if member.scaffold:
                scaffolds[member.scaffold] = scaffolds.get(member.scaffold, 0) + 1
        return smiles_map, fps, scaffolds

    by_smiles, member_fps, scaffold_counts = _indexes(members)

    metric_kind: str | None = None
    metric_weight: float | None = None
    for score, cid, canonical, scaffold, src, extras in candidates:
        existing = by_smiles.get(canonical)
        if existing is not None:
            existing.last_seen_round = int(round_id)
            if _better(score, existing.score, direction=direction):
                existing.score = score
                existing.candidate_id = cid
                for key, value in extras.items():
                    setattr(existing, key, value)
            continue

        try:
            cand_fp = fp.fingerprint(canonical)
        except ValueError:
            continue

        # Pareto vs fingerprint neighborhood: replace near-neighbors we beat; reject if
        # any near-neighbor is equal/better (dominated on score within the diversity ball).
        near_worse: list[BacktrackMember] = []
        dominated = False
        for member in members:
            mfp = member_fps.get(member.smiles)
            if mfp is None:
                continue
            sim = float(DataStructs.TanimotoSimilarity(cand_fp, mfp))
            if sim <= float(max_similarity):
                continue
            if _better(score, member.score, direction=direction):
                near_worse.append(member)
            else:
                dominated = True
                break
        if dominated:
            continue
        if near_worse:
            drop = {m.smiles for m in near_worse}
            members = [m for m in members if m.smiles not in drop]
            by_smiles, member_fps, scaffold_counts = _indexes(members)

        if scaffold and max_per_scaffold > 0 and scaffold_counts.get(scaffold, 0) >= max_per_scaffold:
            same = [m for m in members if m.scaffold == scaffold]
            if not same:
                continue
            worst_same = max(
                same,
                key=lambda m: (m.score if direction == "minimize" else -m.score, m.candidate_id),
            )
            if not _better(score, worst_same.score, direction=direction):
                continue
            members = [m for m in members if m.smiles != worst_same.smiles]
            by_smiles, member_fps, scaffold_counts = _indexes(members)

        if len(members) >= max_size:
            worst = max(
                members,
                key=lambda m: (m.score if direction == "minimize" else -m.score, m.candidate_id),
            )
            if not _better(score, worst.score, direction=direction):
                continue
            remaining_fps = [f for s, f in member_fps.items() if s != worst.smiles]
            if remaining_fps and _max_sim_to_fps(cand_fp, remaining_fps) > max_similarity:
                # Still too close to a keeper after dropping global worst → dominated.
                continue
            members = [m for m in members if m.smiles != worst.smiles]
            by_smiles, member_fps, scaffold_counts = _indexes(members)

        if metric_kind is None and isinstance(extras.get("metric_kind"), str):
            metric_kind = extras["metric_kind"]
        if metric_weight is None and extras.get("metric_weight") is not None:
            try:
                metric_weight = float(extras["metric_weight"])
            except (TypeError, ValueError):
                pass
        new_member = BacktrackMember(
            candidate_id=cid,
            smiles=canonical,
            score=score,
            first_seen_round=int(round_id),
            last_seen_round=int(round_id),
            scaffold=scaffold,
            source=src or member_source,
            objective_score=extras.get("objective_score"),
            raw_docking_score=extras.get("raw_docking_score"),
            qed=extras.get("qed"),
            metric_kind=extras.get("metric_kind"),
            metric_weight=extras.get("metric_weight"),
        )
        members.append(new_member)
        by_smiles[canonical] = new_member
        member_fps[canonical] = cand_fp
        if scaffold:
            scaffold_counts[scaffold] = scaffold_counts.get(scaffold, 0) + 1
    if direction == "minimize":
        members.sort(key=lambda m: (m.score, m.candidate_id))
    else:
        members.sort(key=lambda m: (-m.score, m.candidate_id))

    cfg: dict[str, Any] = {
        "score_threshold": float(score_threshold),
        "max_similarity": float(max_similarity),
        "max_per_scaffold": int(max_per_scaffold),
        "max_size": int(max_size),
        "direction": direction,
        "eviction": "pareto_replace_near_worse",
    }
    if metric_kind:
        cfg["metric_kind"] = metric_kind
    if metric_weight is not None:
        cfg["metric_weight"] = float(metric_weight)
    return BacktrackArchive(
        updated_round=int(round_id),
        config=cfg,
        members=members,
    )


def archive_members_as_records(
    archive: BacktrackArchive | None,
    *,
    default_source: str = "prior_run",
) -> list[dict[str, Any]]:
    if archive is None:
        return []
    rows: list[dict[str, Any]] = []
    for member in archive.members:
        row: dict[str, Any] = {
            "candidate_id": member.candidate_id,
            "smiles": member.smiles,
            "score": member.score,
            "source": member.source or default_source,
        }
        if member.objective_score is not None:
            row["objective_score"] = member.objective_score
        if member.raw_docking_score is not None:
            row["raw_docking_score"] = member.raw_docking_score
        if member.qed is not None:
            row["qed"] = member.qed
        if member.metric_kind is not None:
            row["metric_kind"] = member.metric_kind
        if member.metric_weight is not None:
            row["metric_weight"] = member.metric_weight
        rows.append(row)
    return rows


def merge_archive_members(
    base: BacktrackArchive | None,
    incoming: BacktrackArchive | None,
    *,
    round_id: int = 0,
    score_threshold: float = DEFAULT_SCORE_THRESHOLD,
    max_similarity: float = DEFAULT_MAX_SIMILARITY,
    max_per_scaffold: int = DEFAULT_MAX_PER_SCAFFOLD,
    max_size: int = DEFAULT_GLOBAL_MAX_SIZE,
    direction: str = "minimize",
    member_source: str = "prior_run",
    fingerprinter=None,
    force_source: bool = True,
) -> BacktrackArchive:
    """Union ``incoming`` into ``base`` under the usual diversity caps."""
    records = archive_members_as_records(incoming, default_source=member_source)
    if force_source:
        for row in records:
            row["source"] = member_source
    return update_backtrack_archive(
        base,
        records,
        round_id=round_id,
        score_threshold=score_threshold,
        max_similarity=max_similarity,
        max_per_scaffold=max_per_scaffold,
        max_size=max_size,
        direction=direction,
        fingerprinter=fingerprinter,
        member_source=member_source,
    )


def default_global_backtrack_path(repo_root: Path | str | None = None) -> Path:
    root = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parents[2]
    return root / "data" / DEFAULT_GLOBAL_ARCHIVE_FILE


def seed_run_archive_from_global(
    run_dir: Path | str,
    global_path: Path | str | None,
    *,
    score_threshold: float = DEFAULT_SCORE_THRESHOLD,
    max_similarity: float = DEFAULT_MAX_SIMILARITY,
    max_per_scaffold: int = DEFAULT_MAX_PER_SCAFFOLD,
    max_size: int = DEFAULT_MAX_SIZE,
    direction: str = "minimize",
    required_metric_kind: str | None = None,
    required_metric_weight: float | None = None,
) -> BacktrackArchive | None:
    """If the run archive is missing/empty, copy a diversity-capped slice of global."""
    run_dir = Path(run_dir)
    run_path = run_dir / ARCHIVE_FILE
    existing = load_backtrack_archive(run_path)
    if existing is not None and existing.members:
        return existing
    if global_path is None:
        return existing
    global_archive = load_backtrack_archive(global_path)
    if global_archive is None or not global_archive.members:
        return existing
    if not archive_metric_compatible(
        global_archive,
        required_kind=required_metric_kind,
        required_weight=required_metric_weight,
    ):
        return existing
    seeded = merge_archive_members(
        None,
        global_archive,
        round_id=0,
        score_threshold=score_threshold,
        max_similarity=max_similarity,
        max_per_scaffold=max_per_scaffold,
        max_size=max_size,
        direction=direction,
        member_source="prior_run",
    )
    # Retag all as prior_run for clarity at seed time.
    seeded = BacktrackArchive(
        updated_round=0,
        config=dict(seeded.config) | {"seeded_from_global": True},
        members=[
            m.model_copy(update={"source": "prior_run" if m.source == "in_run_dock" else m.source})
            for m in seeded.members
        ],
    )
    write_backtrack_archive(run_path, seeded)
    return seeded


def merge_run_archive_into_global(
    run_archive: BacktrackArchive | None,
    global_path: Path | str | None,
    *,
    score_threshold: float = DEFAULT_SCORE_THRESHOLD,
    max_similarity: float = DEFAULT_MAX_SIMILARITY,
    max_per_scaffold: int = DEFAULT_MAX_PER_SCAFFOLD,
    max_size: int = DEFAULT_GLOBAL_MAX_SIZE,
    direction: str = "minimize",
    round_id: int = 0,
    required_metric_kind: str | None = None,
    required_metric_weight: float | None = None,
) -> BacktrackArchive | None:
    """Absorb this run's archive members into the shared global file."""
    if global_path is None or run_archive is None or not run_archive.members:
        return load_backtrack_archive(global_path) if global_path else None
    if not archive_metric_compatible(
        run_archive,
        required_kind=required_metric_kind,
        required_weight=required_metric_weight,
    ):
        return load_backtrack_archive(global_path)
    prev = load_backtrack_archive(global_path)
    if prev is not None and prev.members and not archive_metric_compatible(
        prev,
        required_kind=required_metric_kind or archive_metric_kind(run_archive),
        required_weight=required_metric_weight,
    ):
        # Do not poison / mix units into a legacy-mismatched global archive.
        return prev
    merged = merge_archive_members(
        prev,
        run_archive,
        round_id=round_id,
        score_threshold=score_threshold,
        max_similarity=max_similarity,
        max_per_scaffold=max_per_scaffold,
        max_size=max_size,
        direction=direction,
        member_source="prior_run",
    )
    write_backtrack_archive(global_path, merged)
    return merged


def harvest_archives_into_global(
    archive_paths: Iterable[Path | str],
    global_path: Path | str,
    *,
    score_threshold: float = DEFAULT_SCORE_THRESHOLD,
    max_similarity: float = DEFAULT_MAX_SIMILARITY,
    max_per_scaffold: int = DEFAULT_MAX_PER_SCAFFOLD,
    max_size: int = DEFAULT_GLOBAL_MAX_SIZE,
    direction: str = "minimize",
    rebuild: bool = True,
    required_metric_kind: str | None = None,
    required_metric_weight: float | None = None,
) -> BacktrackArchive:
    """Merge many run-level archives into one global file.

    ``rebuild=True`` (default) ignores any existing global file so sources are
    retagged cleanly as ``prior_run``. When ``required_metric_kind`` is set,
    skip incoming archives that lack matching metric provenance (prevents raw
    LE scores from poisoning an f2_qed_pen global).
    """
    merged: BacktrackArchive | None = (
        None if rebuild else load_backtrack_archive(global_path)
    )
    if (
        merged is not None
        and merged.members
        and not archive_metric_compatible(
            merged,
            required_kind=required_metric_kind,
            required_weight=required_metric_weight,
        )
    ):
        merged = None
    for idx, raw in enumerate(archive_paths, start=1):
        incoming = load_backtrack_archive(raw)
        if incoming is None or not incoming.members:
            continue
        if not archive_metric_compatible(
            incoming,
            required_kind=required_metric_kind,
            required_weight=required_metric_weight,
        ):
            continue
        merged = merge_archive_members(
            merged,
            incoming,
            round_id=idx,
            score_threshold=score_threshold,
            max_similarity=max_similarity,
            max_per_scaffold=max_per_scaffold,
            max_size=max_size,
            direction=direction,
            member_source="prior_run",
        )
    cfg_extra: dict[str, Any] = {}
    if required_metric_kind:
        cfg_extra["metric_kind"] = required_metric_kind
    if required_metric_weight is not None:
        cfg_extra["metric_weight"] = float(required_metric_weight)
    if merged is None:
        merged = BacktrackArchive(
            updated_round=0,
            config={
                "score_threshold": float(score_threshold),
                "max_similarity": float(max_similarity),
                "max_per_scaffold": int(max_per_scaffold),
                "max_size": int(max_size),
                "direction": direction,
                "eviction": "replace_worst_when_full",
                **cfg_extra,
            },
            members=[],
        )
    else:
        merged = BacktrackArchive(
            updated_round=merged.updated_round,
            config=dict(merged.config) | {"global": True} | cfg_extra,
            members=[
                m.model_copy(update={"source": "prior_run"}) for m in merged.members
            ],
        )
    write_backtrack_archive(global_path, merged)
    return merged


def pick_backtrack_seeds(
    archive: BacktrackArchive | None,
    *,
    elite_smiles: list[str],
    exclude_smiles: list[str] | None = None,
    n: int,
    max_similarity: float = DEFAULT_MAX_SIMILARITY,
    fingerprinter=None,
) -> list[DockstringSeedPick]:
    """Select archive parents far from current elites for the plateau shortlist."""
    if archive is None or n < 1 or not archive.members:
        return []
    fp = fingerprinter or _fingerprinter()
    elite_fps = []
    elite_canon: set[str] = set()
    for smiles in elite_smiles:
        if not isinstance(smiles, str) or not smiles.strip():
            continue
        canonical = _canonical(smiles, fp)
        if canonical is None:
            continue
        elite_canon.add(canonical)
        try:
            elite_fps.append(fp.fingerprint(canonical))
        except ValueError:
            continue

    exclude: set[str] = set(elite_canon)
    for smiles in exclude_smiles or []:
        if not isinstance(smiles, str) or not smiles.strip():
            continue
        canonical = _canonical(smiles, fp)
        if canonical:
            exclude.add(canonical)

    picks: list[DockstringSeedPick] = []
    for member in archive.members:
        if len(picks) >= n:
            break
        if member.smiles in exclude:
            continue
        try:
            mem_fp = fp.fingerprint(member.smiles)
        except ValueError:
            continue
        if elite_fps and _max_sim_to_fps(mem_fp, elite_fps) > max_similarity:
            continue
        picks.append(
            DockstringSeedPick(
                seed_id=member.candidate_id,
                smiles=member.smiles,
                dock=member.score,
                scaffold=member.scaffold,
                role="candidate",
                source="in_run_backtrack",
            )
        )
        exclude.add(member.smiles)
    return picks


def archive_as_elite_molecules(archive: BacktrackArchive | None) -> list[EliteMolecule]:
    """Convert archive members to EliteMolecule for niche preferred_parents."""
    if archive is None:
        return []
    return [
        EliteMolecule(
            seed_id=m.candidate_id,
            smiles=m.smiles,
            dock=m.score,
            scaffold_id=m.scaffold,
            short_label="backtrack",
        )
        for m in archive.members
    ]


def _enrich_member_qed_raw(member: BacktrackMember) -> BacktrackMember:
    """Fill null QED / raw docking from SMILES + objective when possible."""
    qed = member.qed
    raw = member.raw_docking_score
    if qed is None and isinstance(member.smiles, str) and member.smiles:
        try:
            from rdkit.Chem import MolFromSmiles, QED

            mol = MolFromSmiles(member.smiles)
            if mol is not None:
                qed = float(QED.qed(mol))
        except Exception:
            qed = None
    if (
        raw is None
        and qed is not None
        and member.score is not None
        and (member.metric_kind == "f2_qed_pen" or member.objective_score is not None)
    ):
        try:
            weight = float(member.metric_weight) if member.metric_weight is not None else 10.0
            obj = float(
                member.objective_score if member.objective_score is not None else member.score
            )
            raw = obj - weight * (1.0 - float(qed))
        except (TypeError, ValueError):
            raw = None
    if qed is member.qed and raw is member.raw_docking_score:
        return member
    return member.model_copy(update={"qed": qed, "raw_docking_score": raw})


def load_backtrack_archive(path: Path | str | None) -> BacktrackArchive | None:
    if path is None:
        return None
    path = Path(path)
    if not path.is_file():
        return None
    try:
        archive = BacktrackArchive.model_validate(
            json.loads(path.read_text(encoding="utf-8"))
        )
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    # Backfill null QED/raw so Pareto / SAR consumers are not blind.
    enriched = [_enrich_member_qed_raw(m) for m in archive.members]
    if enriched != list(archive.members):
        archive = archive.model_copy(update={"members": enriched})
    return archive


def write_backtrack_archive(path: Path | str, archive: BacktrackArchive) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(archive.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def records_from_analysis_ranking(analysis: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract docked ranking rows for archive admission.

    Ranking ``score`` is already in campaign units (f for f2_qed_pen). Persist
    metric provenance so global archives cannot silently mix raw F2 with f.
    """
    metric = analysis.get("optimization_metric") or {}
    metric_kind = metric.get("kind") if isinstance(metric, dict) else None
    metric_weight = metric.get("weight") if isinstance(metric, dict) else None
    rows: list[dict[str, Any]] = []
    for entry in analysis.get("ranking") or []:
        if not isinstance(entry, dict):
            continue
        if entry.get("score") is None or not entry.get("smiles"):
            continue
        score = entry.get("score")
        row: dict[str, Any] = {
            "candidate_id": entry.get("candidate_id"),
            "smiles": entry.get("smiles"),
            "score": score,
        }
        if isinstance(metric_kind, str) and metric_kind:
            row["metric_kind"] = metric_kind
            if metric_kind == "f2_qed_pen":
                row["objective_score"] = score
            if metric_weight is not None:
                try:
                    row["metric_weight"] = float(metric_weight)
                except (TypeError, ValueError):
                    pass
        raw = entry.get("raw_docking_score")
        if raw is None:
            raw = entry.get("docking_score")
        qed = entry.get("qed")
        if qed is None and isinstance(entry.get("smiles"), str):
            try:
                from rdkit.Chem import MolFromSmiles, QED

                mol = MolFromSmiles(entry["smiles"])
                if mol is not None:
                    qed = float(QED.qed(mol))
            except Exception:
                qed = None
        if (
            raw is None
            and metric_kind == "f2_qed_pen"
            and qed is not None
            and isinstance(score, (int, float))
        ):
            # Recover raw F2 from f = raw + weight*(1-QED) when ranking omitted it.
            try:
                w = float(metric_weight) if metric_weight is not None else 10.0
                raw = float(score) - w * (1.0 - float(qed))
            except (TypeError, ValueError):
                raw = None
        if raw is not None:
            row["raw_docking_score"] = raw
        if qed is not None:
            row["qed"] = qed
        rows.append(row)
    return rows


def merge_reseed_picks(
    backtrack: list[DockstringSeedPick],
    dockstring: list[DockstringSeedPick],
    *,
    n: int,
) -> list[DockstringSeedPick]:
    """Archive-first shortlist; fill remaining slots from dockstring picks."""
    seen: set[str] = set()
    merged: list[DockstringSeedPick] = []
    for pick in list(backtrack) + list(dockstring):
        if len(merged) >= n:
            break
        if pick.smiles in seen:
            continue
        seen.add(pick.smiles)
        merged.append(pick)
    return merged
