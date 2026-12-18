"""Planner tools. Currently: pick_dockstring_seeds for plateau parent shortlists."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from strategy_planner.schemas import (
    DockstringSeedPick,
    DockstringSeedPicks,
    PlannerRequest,
    PlannerResponse,
    WorkerPacket,
)

TOOL_NAME = "pick_dockstring_seeds"
DEFAULT_PLATEAU_SHORTLIST = 16
# Self-seeding: rank basin/dataset pulls by f = dock + w*(1-QED), not raw F2.
DEFAULT_RESEED_QED_FLOOR = 0.70
DEFAULT_RESEED_QED_PEN_WEIGHT = 10.0


def _qed_of_smiles(smiles: str) -> float | None:
    try:
        from rdkit.Chem import MolFromSmiles, QED

        mol = MolFromSmiles(smiles)
        if mol is None:
            return None
        value = float(QED.qed(mol))
    except Exception:
        return None
    if not (0.0 <= value <= 1.0):
        return None
    return value


def _objective_f(dock: float, qed: float | None, *, weight: float) -> float:
    """Minimize: raw dock plus QED penalty (same contract as f2_qed_pen)."""
    if qed is None:
        return float(dock) + float(weight)  # missing QED → worst-case penalty
    return float(dock) + float(weight) * (1.0 - float(qed))

# OpenAI-style schema for documentation / future native tool-calling.
TOOL_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": (
            "Return an unused DOCKSTRING F2 parent shortlist for the planner to "
            "assign to explore workers. Excludes run elites and previously "
            "used reseeds; rotates by round_index."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "n_candidates": {"type": "integer", "minimum": 0},
                "n_diverse": {"type": "integer", "minimum": 0},
                "n_explore": {"type": "integer", "minimum": 0},
                "max_similarity_diverse": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 1,
                    "default": 0.50,
                },
                "max_similarity_explore": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 1,
                    "default": 0.35,
                },
                "round_index": {"type": "integer", "minimum": 0},
            },
            "required": [],
        },
    },
}

DIVERSE_SIM = (0.25, 0.55)
EXPLORE_SIM = (0.0, 0.40)

DIVERSE_INSTRUCTION = (
    "Edit this DOCKSTRING parent toward a related but non-identical scaffold; "
    "keep a thrombin-like basic handle; medium changes; do not copy verbatim."
)
EXPLORE_INSTRUCTION = (
    "Use this DOCKSTRING parent as a loose starting point; larger scaffold jumps "
    "OK; stay druglike; do not copy verbatim or clone run elites."
)


def _canonical_set(smiles_list: list[str] | None, fingerprinter) -> set[str]:
    from rdkit import Chem

    out: set[str] = set()
    for smiles in smiles_list or []:
        if not isinstance(smiles, str) or not smiles.strip():
            continue
        try:
            mol = fingerprinter.mol(smiles)
        except ValueError:
            continue
        out.add(Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True))
    return out


def _pool_from_basin_index(
    basin_index_path: str | Path,
    *,
    fingerprinter,
    accept,
    max_pool: int,
    dataset_path: str | Path | None = None,
    cluster_split_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Fast path: load precomputed F2-per-cluster basins."""
    from docking_selection.basin_index import cached_basins
    from rdkit import Chem

    basins = cached_basins(
        basin_index_path,
        dataset_path=dataset_path,
        cluster_split_path=cluster_split_path,
    )
    pool: list[dict[str, Any]] = []
    for basin in basins:
        if len(pool) >= max_pool:
            break
        if not accept(basin.smiles):
            continue
        try:
            mol = fingerprinter.mol(basin.smiles)
        except ValueError:
            continue
        canonical = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
        pool.append({
            "canonical": canonical,
            "fp": fingerprinter.fingerprint_mol(mol),
            "score": float(basin.f2_score),
            "scaffold": fingerprinter.scaffold(canonical),
            "cluster": int(basin.cluster),
        })
    return pool


def _pool_from_dataset(
    dataset_path: str | Path | None,
    *,
    target: str,
    fingerprinter,
    accept,
    pool_fraction: float,
    max_pool: int,
    cluster_split_path: str | Path | None = None,
    one_per_cluster: bool = False,
) -> list[dict[str, Any]]:
    """Slow path: live DOCKSTRING pool, optionally annotated with clusters."""
    from docking_selection.basin_index import cached_cluster_split
    from docking_selection.dockstring_data import (
        DatasetUnavailable,
        DockstringDataset,
        default_dataset_path,
    )
    from rdkit import Chem

    try:
        path = Path(dataset_path) if dataset_path else default_dataset_path()
    except DatasetUnavailable:
        return []
    if not path.is_file():
        return []

    dataset = DockstringDataset.load(path, target=target)
    threshold = dataset.threshold_for_top_fraction(pool_fraction)
    clusters = cached_cluster_split(cluster_split_path) if cluster_split_path else {}
    pool: list[dict[str, Any]] = []
    seen_clusters: set[int] = set()
    for entry in dataset.iter_best():
        if entry.score > threshold or len(pool) >= max_pool:
            break
        if not accept(entry.smiles):
            continue
        cluster_id = None
        if clusters:
            record = clusters.get(entry.inchikey.upper())
            if record is not None:
                cluster_id = int(record.cluster)
        if one_per_cluster and cluster_id is not None:
            if cluster_id in seen_clusters:
                continue
            seen_clusters.add(cluster_id)
        try:
            mol = fingerprinter.mol(entry.smiles)
        except ValueError:
            continue
        canonical = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
        pool.append({
            "canonical": canonical,
            "fp": fingerprinter.fingerprint_mol(mol),
            "score": float(entry.score),
            "scaffold": fingerprinter.scaffold(canonical),
            "cluster": cluster_id,
        })
    return pool


def pick_dockstring_seeds(
    *,
    dataset_path: str | Path | None,
    target: str,
    n_diverse: int = 0,
    n_explore: int = 0,
    n_candidates: int = 0,
    elite_smiles: list[str],
    exclude_smiles: list[str] | None = None,
    round_index: int = 0,
    max_similarity_diverse: float = 0.50,
    max_similarity_explore: float = 0.35,
    mutual_max_similarity: float = 0.55,
    pool_fraction: float = 0.10,
    max_pool: int = 2000,
    basin_index_path: str | Path | None = None,
    cluster_split_path: str | Path | None = None,
    one_per_cluster: bool = True,
    exclude_cluster_ids: list[int] | None = None,
    qed_floor: float = DEFAULT_RESEED_QED_FLOOR,
    qed_pen_weight: float = DEFAULT_RESEED_QED_PEN_WEIGHT,
) -> DockstringSeedPicks:
    """Select unused, mutually diverse DOCKSTRING parents as a planner shortlist.

    Prefer ``n_candidates`` (flat shortlist). Legacy ``n_diverse`` / ``n_explore``
    still produce role-split lists and also fill ``candidates``.

    When ``basin_index_path`` is present, use the F2-per-cluster basin index
    (fast path). Otherwise fall back to a live dataset join.

    Ranking uses ``f = dock + qed_pen_weight*(1-QED)`` with a QED floor so
    self-seeding pulls druglike basins, not greasy raw-F2 elites.

    Returns empty lists when the dataset/index is unavailable or filters leave nothing.
    Soft on I/O and RDKit errors — never raises for missing runtime data.
    """
    empty = DockstringSeedPicks(
        tool=TOOL_NAME,
        arguments={
            "n_candidates": n_candidates,
            "n_diverse": n_diverse,
            "n_explore": n_explore,
            "round_index": round_index,
            "max_similarity_diverse": max_similarity_diverse,
            "max_similarity_explore": max_similarity_explore,
            "one_per_cluster": one_per_cluster,
            "qed_floor": qed_floor,
            "qed_pen_weight": qed_pen_weight,
        },
    )
    if n_diverse < 0 or n_explore < 0 or n_candidates < 0:
        raise ValueError("n_diverse, n_explore, and n_candidates must be >= 0")
    total_need = n_candidates if n_candidates > 0 else (n_diverse + n_explore)
    if total_need < 1:
        return empty
    for name, value in (
        ("max_similarity_diverse", max_similarity_diverse),
        ("max_similarity_explore", max_similarity_explore),
        ("mutual_max_similarity", mutual_max_similarity),
        ("pool_fraction", pool_fraction),
    ):
        if not 0.0 <= float(value) <= 1.0:
            raise ValueError(f"{name} must be in [0, 1]")

    from docking_selection.dockstring_data import (
        DatasetUnavailable,
        default_seed_filter,
    )
    from docking_selection.fingerprints import Fingerprinter, max_similarity as max_sim

    try:
        fingerprinter = Fingerprinter()
        accept = default_seed_filter()
        pool: list[dict[str, Any]] = []
        source = "dataset"
        if basin_index_path and Path(basin_index_path).is_file():
            pool = _pool_from_basin_index(
                basin_index_path,
                fingerprinter=fingerprinter,
                accept=accept,
                max_pool=max_pool,
                dataset_path=dataset_path,
                cluster_split_path=cluster_split_path,
            )
            source = "basin_index"
        if not pool:
            pool = _pool_from_dataset(
                dataset_path,
                target=target,
                fingerprinter=fingerprinter,
                accept=accept,
                pool_fraction=pool_fraction,
                max_pool=max_pool,
                cluster_split_path=cluster_split_path,
                one_per_cluster=one_per_cluster,
            )
            source = "dataset"
    except (OSError, ValueError, DatasetUnavailable):
        return empty

    if not pool:
        return empty

    blocked = _canonical_set(list(elite_smiles or []) + list(exclude_smiles or []), fingerprinter)
    elite_fps = []
    for smiles in elite_smiles or []:
        try:
            mol = fingerprinter.mol(smiles)
        except ValueError:
            continue
        elite_fps.append(fingerprinter.fingerprint_mol(mol))

    excluded_clusters = {int(c) for c in (exclude_cluster_ids or [])}

    qed_floor_v = float(qed_floor)
    qed_w = float(qed_pen_weight)

    # Candidates: unused, druglike, with max Tanimoto to elites (for ranking / role gates).
    pool_candidates: list[tuple[dict[str, Any], float]] = []
    for item in pool:
        if item["canonical"] in blocked:
            continue
        cluster_id = item.get("cluster")
        if cluster_id is not None and int(cluster_id) in excluded_clusters:
            continue
        qed = _qed_of_smiles(item["canonical"])
        if qed is None or qed < qed_floor_v:
            continue
        item = dict(item)
        item["qed"] = float(qed)
        item["objective"] = _objective_f(float(item["score"]), qed, weight=qed_w)
        elite_sim = max_sim(item["fp"], elite_fps) if elite_fps else 0.0
        if elite_sim <= max_similarity_diverse:
            pool_candidates.append((item, float(elite_sim)))

    if not pool_candidates:
        return empty

    def _greedy(need: int, max_elite_sim: float, role: str, chosen_fps: list, used: set[str],
                role_offset: int, used_clusters: set[int]):
        picks: list[DockstringSeedPick] = []
        # Prefer farther-from-elite for explore; nearer (but still under cap) for diverse;
        # candidates: prefer stronger objective f, then farther from elites.
        if role == "candidate":
            ranked = sorted(
                pool_candidates,
                key=lambda pair: (
                    float(pair[0].get("objective", pair[0]["score"])),
                    pair[1],
                ),
            )
        else:
            ranked = sorted(
                pool_candidates,
                key=lambda pair: (
                    pair[1] if role == "explore" else -pair[1],
                    float(pair[0].get("objective", pair[0]["score"])),
                ),
            )
        # Rotate after ranking so successive rounds do not always take the same head.
        if ranked and role_offset:
            shift = role_offset % len(ranked)
            ranked = ranked[shift:] + ranked[:shift]
        prefix = "cand" if role == "candidate" else role
        for item, elite_sim in ranked:
            if len(picks) >= need:
                break
            if item["canonical"] in used or elite_sim > max_elite_sim:
                continue
            cluster_id = item.get("cluster")
            if one_per_cluster and cluster_id is not None and int(cluster_id) in used_clusters:
                continue
            if chosen_fps and max_sim(item["fp"], chosen_fps) > mutual_max_similarity:
                continue
            used.add(item["canonical"])
            chosen_fps.append(item["fp"])
            if cluster_id is not None:
                used_clusters.add(int(cluster_id))
            picks.append(
                DockstringSeedPick(
                    seed_id=f"reseed_{prefix}_{len(picks) + 1:02d}",
                    smiles=item["canonical"],
                    dock=item["score"],
                    scaffold=item["scaffold"],
                    role=role,  # type: ignore[arg-type]
                    source=f"dockstring_{TOOL_NAME}_{role}",
                    cluster=int(cluster_id) if cluster_id is not None else None,
                )
            )
        return picks

    used: set[str] = set()
    chosen_fps: list = []
    used_clusters: set[int] = set()
    base_offset = int(round_index) * max(total_need, 1)
    common_args = {
        "n_candidates": n_candidates,
        "n_diverse": n_diverse,
        "n_explore": n_explore,
        "round_index": round_index,
        "max_similarity_diverse": max_similarity_diverse,
        "max_similarity_explore": max_similarity_explore,
        "mutual_max_similarity": mutual_max_similarity,
        "pool_fraction": pool_fraction,
        "exclude_count": len(blocked),
        "candidate_count": len(pool_candidates),
        "one_per_cluster": one_per_cluster,
        "exclude_cluster_ids": sorted(excluded_clusters),
        "pool_source": source,
        "qed_floor": qed_floor_v,
        "qed_pen_weight": qed_w,
    }

    if n_candidates > 0:
        candidates = _greedy(
            n_candidates,
            max_similarity_diverse,
            "candidate",
            chosen_fps,
            used,
            base_offset,
            used_clusters,
        )
        return DockstringSeedPicks(
            tool=TOOL_NAME,
            arguments=common_args,
            candidates=candidates,
        )

    diverse = _greedy(
        n_diverse, max_similarity_diverse, "diverse", chosen_fps, used, base_offset,
        used_clusters,
    )
    explore = _greedy(
        n_explore, max_similarity_explore, "explore", chosen_fps, used, base_offset + n_diverse,
        used_clusters,
    )
    # Also expose a flat shortlist so the planner can choose across roles.
    flat = [
        p.model_copy(update={"role": "candidate"})
        for p in (diverse + explore)
    ]

    return DockstringSeedPicks(
        tool=TOOL_NAME,
        arguments=common_args,
        candidates=flat,
        diverse=diverse,
        explore=explore,
    )


def default_plateau_shortlist_size() -> int:
    return DEFAULT_PLATEAU_SHORTLIST


def default_plateau_pick_counts() -> tuple[int, int]:
    """Legacy role-split counts. Diverse is unused (0); explore from plateau mix."""
    from strategy_planner.rules import PLATEAU_MIX

    return 0, PLATEAU_MIX.explore


def assign_reseed_parents(
    response: PlannerResponse,
    picks: DockstringSeedPicks | None,
) -> PlannerResponse:
    """Fill null explore parents from the shortlist; never overwrite choices.

    Diverse workers are no longer scheduled (niche-local SAR uses mode=local).
    Legacy mode=diverse packets are still filled if present for older artifacts.
    """
    if response.stop or not picks or not response.workers:
        return response
    queue = list(picks.all_picks())
    used_smiles = {
        w.smiles for w in response.workers if w.smiles and w.mode in {"diverse", "explore"}
    }
    updated: list[WorkerPacket] = []
    for worker in response.workers:
        if worker.mode in {"diverse", "explore"} and not worker.smiles and queue:
            pick = None
            while queue:
                candidate = queue.pop(0)
                if candidate.smiles in used_smiles:
                    continue
                pick = candidate
                break
            if pick is None:
                updated.append(worker)
                continue
            used_smiles.add(pick.smiles)
            sim = DIVERSE_SIM if worker.mode == "diverse" else EXPLORE_SIM
            instruction = (
                DIVERSE_INSTRUCTION if worker.mode == "diverse" else EXPLORE_INSTRUCTION
            )
            updated.append(
                worker.model_copy(
                    update={
                        "seed_id": pick.seed_id,
                        "smiles": pick.smiles,
                        "dock": pick.dock,
                        "sim_to_parent": sim,
                        "instruction": instruction,
                    }
                )
            )
        else:
            updated.append(worker)
    meta = dict(response.meta)
    all_picks = picks.all_picks()
    meta["tool_calls"] = list(meta.get("tool_calls") or []) + [
        {
            "name": TOOL_NAME,
            "arguments": picks.arguments,
            "n_candidates": len(all_picks),
            "n_diverse": len(picks.diverse),
            "n_explore": len(picks.explore),
        }
    ]
    return response.model_copy(update={"workers": updated, "meta": meta})


def attach_picks_to_request(
    request: PlannerRequest,
    picks: DockstringSeedPicks,
) -> PlannerRequest:
    return request.model_copy(update={"dockstring_seed_picks": picks})
