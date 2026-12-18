"""F2-per-cluster basin index: offline artifact + runtime loaders.

One best-F2 molecule per Dockstring cluster within the top ``pool_fraction`` of
F2 scores. Used by plateau reseed so the controller does not re-join the full
260k TSVs every plateau.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
DEFAULT_POOL_FRACTION = 0.10
DEFAULT_BASIN_JSONL = "f2_cluster_basins.jsonl"
DEFAULT_BASIN_MANIFEST = "f2_cluster_basins.manifest.json"


@dataclass(frozen=True, slots=True)
class BasinEntry:
    """One cluster basin representative."""

    inchikey: str
    smiles: str
    cluster: int
    f2_score: float


@dataclass(frozen=True, slots=True)
class ClusterRecord:
    inchikey: str
    smiles: str
    cluster: int
    split: str | None = None


def file_sha256(path: Path | str, *, chunk: int = 1 << 20) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            block = handle.read(chunk)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def load_cluster_split(path: Path | str) -> dict[str, ClusterRecord]:
    """Load ``cluster_split.tsv`` keyed by inchikey (uppercased for lookup)."""
    path = Path(path)
    if not path.is_file():
        return {}
    by_key: dict[str, ClusterRecord] = {}
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t")
        for row in reader:
            if not row:
                continue
            key = (row.get("inchikey") or "").strip()
            smiles = (row.get("smiles") or "").strip()
            cluster_raw = (row.get("cluster") or "").strip()
            if not key or not smiles or not cluster_raw:
                continue
            try:
                cluster = int(cluster_raw)
            except ValueError:
                continue
            split = (row.get("split") or "").strip() or None
            record = ClusterRecord(
                inchikey=key, smiles=smiles, cluster=cluster, split=split
            )
            by_key[key.upper()] = record
    return by_key


def cluster_id_for_smiles(
    smiles: str,
    cluster_by_key: dict[str, ClusterRecord],
    *,
    fingerprinter=None,
) -> int | None:
    """Resolve cluster via FixedH / standard InChIKey against ``cluster_by_key``."""
    if not smiles or not cluster_by_key:
        return None
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    keys: list[str] = []
    try:
        keys.append(Chem.MolToInchiKey(mol))
    except Exception:
        pass
    try:
        # DOCKSTRING keys are often non-standard FixedH.
        from rdkit.Chem.inchi import MolToInchi

        inchi = MolToInchi(mol, options="-FixedH")
        if inchi:
            keys.append(Chem.InchiToInchiKey(inchi))
    except Exception:
        pass
    for key in keys:
        if not key:
            continue
        hit = cluster_by_key.get(key.upper())
        if hit is not None:
            return hit.cluster
    # Fallback: canonical SMILES match (slow path only for small maps in tests).
    try:
        canonical = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
    except Exception:
        return None
    for record in cluster_by_key.values():
        try:
            other = Chem.MolFromSmiles(record.smiles)
            if other is None:
                continue
            if Chem.MolToSmiles(other, canonical=True, isomericSmiles=True) == canonical:
                return record.cluster
        except Exception:
            continue
    return None


def _threshold_for_top_fraction(sorted_scores: list[float], fraction: float) -> float:
    """Same semantics as ``DockstringDataset.threshold_for_top_fraction``."""
    if not sorted_scores:
        raise ValueError("no scores")
    fraction = float(fraction)
    if not 0.0 < fraction <= 1.0:
        raise ValueError("fraction must be in (0, 1]")
    n = len(sorted_scores)
    k = min(n, max(1, math.ceil(round(fraction * n, 9))))
    return float(sorted_scores[k - 1])


def build_f2_cluster_basins(
    *,
    dataset_path: Path | str,
    cluster_split_path: Path | str,
    out_jsonl: Path | str,
    out_manifest: Path | str | None = None,
    pool_fraction: float = DEFAULT_POOL_FRACTION,
    target: str = "F2",
) -> list[BasinEntry]:
    """Build best-F2-per-cluster basins within the top ``pool_fraction`` of scores."""
    from docking_selection.dockstring_data import DockstringDataset

    dataset_path = Path(dataset_path)
    cluster_split_path = Path(cluster_split_path)
    out_jsonl = Path(out_jsonl)
    if out_manifest is None:
        # f2_cluster_basins.jsonl → f2_cluster_basins.manifest.json
        stem = out_jsonl.name[: -len(".jsonl")] if out_jsonl.name.endswith(".jsonl") else out_jsonl.stem
        out_manifest = out_jsonl.with_name(f"{stem}.manifest.json")
    out_manifest = Path(out_manifest)

    clusters = load_cluster_split(cluster_split_path)
    if not clusters:
        raise ValueError(f"no clusters loaded from {cluster_split_path}")

    dataset = DockstringDataset.load(dataset_path, target=target)
    threshold = dataset.threshold_for_top_fraction(pool_fraction)

    # best F2 per cluster within top fraction (ties: inchikey)
    best: dict[int, BasinEntry] = {}
    for entry in dataset.iter_best():
        if entry.score > threshold:
            break
        record = clusters.get(entry.inchikey.upper())
        if record is None:
            continue
        cluster = record.cluster
        candidate = BasinEntry(
            inchikey=entry.inchikey,
            smiles=entry.smiles,
            cluster=cluster,
            f2_score=float(entry.score),
        )
        previous = best.get(cluster)
        if previous is None:
            best[cluster] = candidate
            continue
        if candidate.f2_score < previous.f2_score or (
            candidate.f2_score == previous.f2_score
            and candidate.inchikey < previous.inchikey
        ):
            best[cluster] = candidate

    basins = sorted(best.values(), key=lambda b: (b.f2_score, b.cluster, b.inchikey))
    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with out_jsonl.open("w", encoding="utf-8") as handle:
        for basin in basins:
            handle.write(
                json.dumps(
                    {
                        "inchikey": basin.inchikey,
                        "smiles": basin.smiles,
                        "cluster": basin.cluster,
                        "f2_score": basin.f2_score,
                    },
                    sort_keys=True,
                )
                + "\n"
            )

    manifest = {
        "target": target,
        "pool_fraction": float(pool_fraction),
        "n_basins": len(basins),
        "threshold": float(threshold),
        "dataset_path": str(dataset_path),
        "cluster_split_path": str(cluster_split_path),
        "dataset_sha256": file_sha256(dataset_path),
        "cluster_split_sha256": file_sha256(cluster_split_path),
        "built_at": datetime.now(timezone.utc).isoformat(),
        "jsonl": str(out_jsonl.name),
    }
    out_manifest.write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return basins


def load_f2_cluster_basins(
    path: Path | str | None,
    *,
    manifest_path: Path | str | None = None,
    dataset_path: Path | str | None = None,
    cluster_split_path: Path | str | None = None,
    warn: bool = True,
) -> list[BasinEntry]:
    """Load basin JSONL. Missing/corrupt → empty list (never raises for I/O)."""
    if path is None:
        return []
    path = Path(path)
    if not path.is_file():
        return []
    try:
        entries: list[BasinEntry] = []
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                row = json.loads(line)
                entries.append(
                    BasinEntry(
                        inchikey=str(row["inchikey"]),
                        smiles=str(row["smiles"]),
                        cluster=int(row["cluster"]),
                        f2_score=float(row["f2_score"]),
                    )
                )
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return []

    if warn and manifest_path is not None:
        _maybe_warn_manifest(
            Path(manifest_path),
            dataset_path=dataset_path,
            cluster_split_path=cluster_split_path,
        )
    elif warn:
        sibling = path.with_suffix(".manifest.json")
        if sibling.is_file():
            _maybe_warn_manifest(
                sibling,
                dataset_path=dataset_path,
                cluster_split_path=cluster_split_path,
            )
    return entries


def _maybe_warn_manifest(
    manifest_path: Path,
    *,
    dataset_path: Path | str | None,
    cluster_split_path: Path | str | None,
) -> None:
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    for label, current, key in (
        ("dataset", dataset_path, "dataset_sha256"),
        ("cluster_split", cluster_split_path, "cluster_split_sha256"),
    ):
        if current is None or key not in payload:
            continue
        current_path = Path(current)
        if not current_path.is_file():
            continue
        try:
            actual = file_sha256(current_path)
        except OSError:
            continue
        expected = payload.get(key)
        if expected and actual != expected:
            warnings.warn(
                f"basin index {label} sha256 mismatch "
                f"(manifest {expected[:12]}… vs file {actual[:12]}…); "
                "using index anyway",
                stacklevel=3,
            )


# Process-wide cache so repeated plateaus in one run do not re-read disk.
_BASIN_CACHE: dict[str, list[BasinEntry]] = {}
_CLUSTER_CACHE: dict[str, dict[str, ClusterRecord]] = {}


def cached_basins(path: Path | str | None, **kwargs) -> list[BasinEntry]:
    if path is None:
        return []
    key = str(Path(path).resolve()) if Path(path).exists() else str(path)
    if key not in _BASIN_CACHE:
        _BASIN_CACHE[key] = load_f2_cluster_basins(path, **kwargs)
    return _BASIN_CACHE[key]


def cached_cluster_split(path: Path | str | None) -> dict[str, ClusterRecord]:
    if path is None:
        return {}
    p = Path(path)
    key = str(p.resolve()) if p.exists() else str(path)
    if key not in _CLUSTER_CACHE:
        _CLUSTER_CACHE[key] = load_cluster_split(path) if p.is_file() else {}
    return _CLUSTER_CACHE[key]


def clear_basin_caches() -> None:
    _BASIN_CACHE.clear()
    _CLUSTER_CACHE.clear()
