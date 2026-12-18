"""Controller helpers for the planner pick_dockstring_seeds tool on plateaus."""

from __future__ import annotations

import json
from pathlib import Path

from strategy_planner.rules import PLATEAU_ROUNDS
from strategy_planner.schemas import DockstringSeedPicks
from strategy_planner.tools import (
    TOOL_NAME,
    default_plateau_pick_counts,
    default_plateau_shortlist_size,
    pick_dockstring_seeds,
)


def should_plateau_reseed(rounds_since_improvement: int, *, enabled: bool = True) -> bool:
    return bool(enabled) and int(rounds_since_improvement) >= PLATEAU_ROUNDS


def collect_prior_reseed_smiles(run_dir: Path, *, before_round_id: int) -> list[str]:
    """Gather parent/neighbor SMILES already used by prior plateau_reseed artifacts."""
    used: list[str] = []
    if before_round_id <= 1:
        return used
    for round_id in range(1, before_round_id):
        path = run_dir / f"round_{round_id:03d}" / "plateau_reseed.json"
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        parents = payload.get("parents") or {}
        for role in ("candidates", "diverse", "explore"):
            for row in parents.get(role) or []:
                if isinstance(row, dict) and row.get("smiles"):
                    used.append(row["smiles"])
        for row in payload.get("candidates") or []:
            if isinstance(row, dict) and row.get("smiles"):
                used.append(row["smiles"])
        for row in payload.get("neighbors") or []:
            if isinstance(row, dict) and row.get("smiles"):
                used.append(row["smiles"])
            elif isinstance(row, str):
                used.append(row)
    return used


def leader_cluster_ids(
    elite_smiles: list[str],
    *,
    cluster_split_path: str | Path | None,
) -> list[int]:
    """Cluster id(s) for the run-best elite (first in list) when resolvable."""
    if not elite_smiles or not cluster_split_path:
        return []
    from docking_selection.basin_index import (
        cached_cluster_split,
        cluster_id_for_smiles,
    )

    clusters = cached_cluster_split(cluster_split_path)
    if not clusters:
        return []
    cluster = cluster_id_for_smiles(elite_smiles[0], clusters)
    return [cluster] if cluster is not None else []


def invoke_pick_dockstring_seeds(
    *,
    dataset_path: str | Path | None,
    target: str,
    elite_smiles: list[str],
    exclude_smiles: list[str] | None = None,
    round_index: int = 0,
    n_candidates: int | None = None,
    n_diverse: int | None = None,
    n_explore: int | None = None,
    max_similarity_diverse: float = 0.50,
    max_similarity_explore: float = 0.35,
    pool_fraction: float = 0.10,
    max_pool: int = 2000,
    basin_index_path: str | Path | None = None,
    cluster_split_path: str | Path | None = None,
    one_per_cluster: bool = True,
    exclude_cluster_ids: list[int] | None = None,
    qed_floor: float | None = None,
    qed_pen_weight: float | None = None,
) -> DockstringSeedPicks:
    """Run the planner tool (deterministic; used by controller + rules fallback)."""
    from strategy_planner.tools import (
        DEFAULT_RESEED_QED_FLOOR,
        DEFAULT_RESEED_QED_PEN_WEIGHT,
    )

    # Default: flat shortlist for planner selection.
    if n_candidates is None and n_diverse is None and n_explore is None:
        n_candidates = default_plateau_shortlist_size()
    common = dict(
        dataset_path=dataset_path,
        target=target,
        elite_smiles=elite_smiles,
        exclude_smiles=exclude_smiles,
        round_index=round_index,
        max_similarity_diverse=max_similarity_diverse,
        max_similarity_explore=max_similarity_explore,
        pool_fraction=pool_fraction,
        max_pool=max_pool,
        basin_index_path=basin_index_path,
        cluster_split_path=cluster_split_path,
        one_per_cluster=one_per_cluster,
        exclude_cluster_ids=exclude_cluster_ids,
        qed_floor=(
            DEFAULT_RESEED_QED_FLOOR if qed_floor is None else float(qed_floor)
        ),
        qed_pen_weight=(
            DEFAULT_RESEED_QED_PEN_WEIGHT
            if qed_pen_weight is None
            else float(qed_pen_weight)
        ),
    )
    if n_candidates is not None and int(n_candidates) > 0 and n_diverse is None and n_explore is None:
        return pick_dockstring_seeds(
            n_candidates=int(n_candidates),
            **common,
        )
    if n_diverse is None or n_explore is None:
        default_d, default_e = default_plateau_pick_counts()
        n_diverse = default_d if n_diverse is None else n_diverse
        n_explore = default_e if n_explore is None else n_explore
    return pick_dockstring_seeds(
        n_diverse=int(n_diverse),
        n_explore=int(n_explore),
        n_candidates=int(n_candidates or 0),
        **common,
    )


def picks_to_artifact(
    picks: DockstringSeedPicks,
    *,
    rounds_since_improvement: int,
    status: str = "ok",
    error_type: str | None = None,
) -> dict:
    all_picks = picks.all_picks()
    resolved = status
    if status == "ok" and not all_picks:
        resolved = "empty"
    sources: dict[str, int] = {}
    for pick in all_picks:
        key = pick.source or "unknown"
        sources[key] = sources.get(key, 0) + 1
    return {
        "tool": TOOL_NAME,
        "status": resolved,
        "error_type": error_type,
        "rounds_since_improvement": rounds_since_improvement,
        "arguments": picks.arguments,
        "candidates": [p.model_dump() for p in all_picks],
        "parents": {
            "candidates": [p.model_dump() for p in picks.candidates],
            "diverse": [p.model_dump() for p in picks.diverse],
            "explore": [p.model_dump() for p in picks.explore],
        },
        "sources": sources,
        "n": len(all_picks),
    }


def build_plateau_reseed_picks(
    *,
    run_dir: Path,
    dataset_path: str | Path | None,
    target: str,
    elite_smiles: list[str],
    exclude_smiles: list[str] | None = None,
    round_index: int = 0,
    n_candidates: int = 16,
    max_similarity: float = 0.55,
    basin_index_path: str | Path | None = None,
    cluster_split_path: str | Path | None = None,
    one_per_cluster: bool = True,
    exclude_cluster_ids: list[int] | None = None,
    backtrack_enabled: bool = True,
    backtrack_prefer: bool = True,
    backtrack_max_similarity: float | None = None,
    backtrack_max_fraction: float = 0.5,
    qed_floor: float | None = None,
    qed_pen_weight: float | None = None,
) -> DockstringSeedPicks:
    """Archive-first shortlist with a dockstring floor; remainder from basins/catalog.

    ``backtrack_max_fraction`` caps how many shortlist slots the in-run archive may
    fill (default 0.5) so cold dockstring/basin reseeds are never crowded out when
    the archive is large. If dockstring returns fewer than requested, leftover
    slots may still be filled from the archive.
    """
    from strategy_planner.backtrack_archive import (
        ARCHIVE_FILE,
        load_backtrack_archive,
        merge_reseed_picks,
        pick_backtrack_seeds,
    )
    from strategy_planner.schemas import DockstringSeedPicks as PicksModel

    n = max(0, int(n_candidates))
    exclude = list(exclude_smiles or [])
    frac = float(backtrack_max_fraction)
    if frac < 0 or frac > 1:
        raise ValueError("backtrack_max_fraction must be in [0, 1]")
    # Cap archive slots; always reserve the rest for dockstring when frac < 1.
    max_backtrack = n if frac >= 1.0 else min(n, int(n * frac))
    # When n is small, int(n*0.5) can be 0 — still allow at least 1 archive pick
    # if n >= 2 and fraction > 0, else 0.
    if 0 < frac < 1.0 and n >= 2 and max_backtrack == 0:
        max_backtrack = 1
    min_dockstring = max(0, n - max_backtrack)

    backtrack: list = []
    if backtrack_enabled and backtrack_prefer and max_backtrack > 0:
        archive = load_backtrack_archive(Path(run_dir) / ARCHIVE_FILE)
        backtrack = pick_backtrack_seeds(
            archive,
            elite_smiles=elite_smiles,
            exclude_smiles=exclude,
            n=max_backtrack,
            max_similarity=float(
                backtrack_max_similarity
                if backtrack_max_similarity is not None
                else max_similarity
            ),
        )
    need = max(min_dockstring, n - len(backtrack))
    dockstring_picks: list = []
    dockstring_args: dict = {}
    if need > 0:
        dock_exclude = exclude + [p.smiles for p in backtrack]
        dock = invoke_pick_dockstring_seeds(
            dataset_path=dataset_path,
            target=target,
            elite_smiles=elite_smiles,
            exclude_smiles=dock_exclude,
            round_index=round_index,
            n_candidates=need,
            max_similarity_diverse=max_similarity,
            max_similarity_explore=min(max_similarity, 0.35),
            basin_index_path=basin_index_path,
            cluster_split_path=cluster_split_path,
            one_per_cluster=one_per_cluster,
            exclude_cluster_ids=exclude_cluster_ids,
            qed_floor=qed_floor,
            qed_pen_weight=qed_pen_weight,
        )
        dockstring_picks = dock.all_picks()
        dockstring_args = dict(dock.arguments or {})

    # Do not top up leftover slots from the archive: reserved dockstring floor
    # stays empty rather than collapsing back to archive-only.
    merged = merge_reseed_picks(backtrack, dockstring_picks, n=n)
    return PicksModel(
        tool=TOOL_NAME,
        arguments={
            **dockstring_args,
            "n_candidates": n,
            "n_backtrack": len([p for p in merged if p.source == "in_run_backtrack"]),
            "n_dockstring": len([
                p for p in merged if p.source != "in_run_backtrack"
            ]),
            "backtrack_prefer": bool(backtrack_prefer),
            "backtrack_max_fraction": frac,
            "max_backtrack_slots": max_backtrack,
            "min_dockstring_slots": min_dockstring,
        },
        candidates=merged,
    )


def failed_reseed_artifact(
    *,
    rounds_since_improvement: int,
    error_type: str,
) -> dict:
    return {
        "tool": TOOL_NAME,
        "status": "failed",
        "error_type": error_type,
        "rounds_since_improvement": rounds_since_improvement,
        "arguments": {},
        "candidates": [],
        "parents": {"candidates": [], "diverse": [], "explore": []},
        "n": 0,
    }


# ---------------------------------------------------------------------------
# Backward-compatible helpers (tests / older neighbor-only path)
# ---------------------------------------------------------------------------


def filter_far_from_elites(
    candidates: list[dict],
    elite_smiles: list[str],
    *,
    max_similarity: float = 0.55,
    fingerprinter=None,
) -> list[dict]:
    """Keep candidates whose Tanimoto to every elite is ``<= max_similarity``."""
    from docking_selection.fingerprints import Fingerprinter, max_similarity as max_sim
    from rdkit import Chem

    if max_similarity < 0 or max_similarity > 1:
        raise ValueError("max_similarity must be in [0, 1]")
    fp = fingerprinter or Fingerprinter()
    elite_fps = []
    elite_canonical: set[str] = set()
    for smiles in elite_smiles:
        if not isinstance(smiles, str) or not smiles.strip():
            continue
        try:
            mol = fp.mol(smiles)
        except ValueError:
            continue
        elite_canonical.add(Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True))
        elite_fps.append(fp.fingerprint_mol(mol))
    kept: list[dict] = []
    for row in candidates:
        smiles = row.get("smiles")
        if not isinstance(smiles, str) or not smiles.strip():
            continue
        try:
            mol = fp.mol(smiles)
        except ValueError:
            continue
        canonical = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
        if canonical in elite_canonical:
            continue
        if elite_fps:
            cand_fp = fp.fingerprint_mol(mol)
            if max_sim(cand_fp, elite_fps) > max_similarity:
                continue
        kept.append({**row, "smiles": canonical})
    return kept


def plateau_reseed_neighbors(
    *,
    dataset_path: str | Path | None,
    target: str,
    elite_smiles: list[str],
    n: int = 6,
    max_similarity: float = 0.55,
    top_fraction: float = 0.01,
    diverse_fraction: float = 0.10,
    exclude_smiles: list[str] | None = None,
    round_index: int = 0,
) -> list[dict]:
    """Compatibility wrapper: return flat neighbor dicts from the parent tool."""
    del top_fraction, diverse_fraction  # selection now uses pool_fraction inside the tool
    if n < 1:
        return []
    n_diverse = max(1, n // 2)
    n_explore = max(0, n - n_diverse)
    picks = pick_dockstring_seeds(
        dataset_path=dataset_path,
        target=target,
        n_diverse=n_diverse,
        n_explore=n_explore,
        elite_smiles=elite_smiles,
        exclude_smiles=exclude_smiles,
        round_index=round_index,
        max_similarity_diverse=max_similarity,
        max_similarity_explore=min(max_similarity, 0.35),
    )
    rows: list[dict] = []
    for pick in list(picks.diverse) + list(picks.explore):
        rows.append({
            "smiles": pick.smiles,
            "dock": pick.dock,
            "source": pick.source,
            "tanimoto": None,
            "seed_id": pick.seed_id,
            "role": pick.role,
        })
    return rows[:n]
