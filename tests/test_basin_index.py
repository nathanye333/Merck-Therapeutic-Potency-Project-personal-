"""F2-per-cluster basin index build + load."""

from __future__ import annotations

import csv
import json

from rdkit import Chem

from docking_selection.basin_index import (
    build_f2_cluster_basins,
    clear_basin_caches,
    load_cluster_split,
    load_f2_cluster_basins,
)
from strategy_planner.tools import pick_dockstring_seeds

Q_3OME = "COc1cccc(Nc2ncnc3ccccc23)c1"
IBUPROFEN = "CC(C)Cc1ccc(C(C)C(=O)O)cc1"
LIDOCAINE = "CCN(CC)CC(=O)Nc1c(C)cccc1C"
CELECOXIB = "Cc1ccc(-c2cc(C(F)(F)F)nn2-c2ccc(S(N)(=O)=O)cc2)cc1"
ASPIRIN = "CC(=O)Oc1ccccc1C(=O)O"
CAFFEINE = "Cn1c(=O)c2c(ncn2C)n(C)c1=O"


def _inchikey(smiles: str) -> str:
    return Chem.MolToInchiKey(Chem.MolFromSmiles(smiles))


def _write_dataset(path, rows):
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t")
        writer.writerow(["inchikey", "smiles", "F2"])
        for smiles, score in rows:
            writer.writerow([_inchikey(smiles), smiles, repr(score)])


def _write_clusters(path, mapping):
    """mapping: smiles -> cluster id."""
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t")
        writer.writerow(["inchikey", "smiles", "cluster", "split"])
        for smiles, cluster in mapping.items():
            writer.writerow([_inchikey(smiles), smiles, cluster, "train"])


def test_build_and_load_one_best_per_cluster(tmp_path):
    clear_basin_caches()
    # Cluster 0: Q_3OME better than ASPIRIN; cluster 1: IBUPROFEN only; cluster 2: LIDOCAINE.
    dataset = tmp_path / "dockstring-dataset.tsv"
    clusters = tmp_path / "cluster_split.tsv"
    _write_dataset(
        dataset,
        [
            (Q_3OME, -12.0),
            (ASPIRIN, -9.0),  # same cluster, worse
            (IBUPROFEN, -11.0),
            (LIDOCAINE, -10.5),
            (CELECOXIB, -10.0),
            (CAFFEINE, -8.0),
        ],
    )
    _write_clusters(
        clusters,
        {
            Q_3OME: 0,
            ASPIRIN: 0,
            IBUPROFEN: 1,
            LIDOCAINE: 2,
            CELECOXIB: 3,
            CAFFEINE: 4,
        },
    )
    out = tmp_path / "f2_cluster_basins.jsonl"
    basins = build_f2_cluster_basins(
        dataset_path=dataset,
        cluster_split_path=clusters,
        out_jsonl=out,
        pool_fraction=1.0,
    )
    by_cluster = {b.cluster: b for b in basins}
    assert set(by_cluster) == {0, 1, 2, 3, 4}
    assert by_cluster[0].smiles == Chem.MolToSmiles(
        Chem.MolFromSmiles(Q_3OME), canonical=True, isomericSmiles=True
    ) or by_cluster[0].inchikey == _inchikey(Q_3OME)
    assert by_cluster[0].f2_score == -12.0
    manifest = json.loads((tmp_path / "f2_cluster_basins.manifest.json").read_text())
    assert manifest["n_basins"] == 5
    assert manifest["pool_fraction"] == 1.0
    assert "dataset_sha256" in manifest

    loaded = load_f2_cluster_basins(out)
    assert len(loaded) == 5
    assert load_cluster_split(clusters)


def test_pick_from_basin_index_one_per_cluster(tmp_path):
    clear_basin_caches()
    dataset = tmp_path / "dockstring-dataset.tsv"
    clusters = tmp_path / "cluster_split.tsv"
    _write_dataset(
        dataset,
        [
            (Q_3OME, -12.0),
            (ASPIRIN, -11.8),  # same cluster as Q_3OME
            (IBUPROFEN, -11.0),
            (LIDOCAINE, -10.5),
            (CELECOXIB, -10.0),
            (CAFFEINE, -9.5),
        ],
    )
    _write_clusters(
        clusters,
        {
            Q_3OME: 0,
            ASPIRIN: 0,
            IBUPROFEN: 1,
            LIDOCAINE: 2,
            CELECOXIB: 3,
            CAFFEINE: 4,
        },
    )
    index = tmp_path / "basins.jsonl"
    build_f2_cluster_basins(
        dataset_path=dataset,
        cluster_split_path=clusters,
        out_jsonl=index,
        pool_fraction=1.0,
    )
    picks = pick_dockstring_seeds(
        dataset_path=dataset,
        target="F2",
        n_candidates=4,
        elite_smiles=[Q_3OME],
        basin_index_path=index,
        cluster_split_path=clusters,
        one_per_cluster=True,
        exclude_cluster_ids=[0],
        max_similarity_diverse=1.0,
        pool_fraction=1.0,
    )
    clusters_seen = [p.cluster for p in picks.candidates]
    assert None not in clusters_seen
    assert 0 not in clusters_seen  # leader cluster excluded
    assert len(clusters_seen) == len(set(clusters_seen))
    assert picks.arguments.get("pool_source") == "basin_index"


def test_pick_fallback_when_index_missing(tmp_path):
    clear_basin_caches()
    dataset = tmp_path / "dockstring-dataset.tsv"
    _write_dataset(
        dataset,
        [
            (Q_3OME, -12.0),
            (IBUPROFEN, -11.0),
            (LIDOCAINE, -10.5),
            (CELECOXIB, -10.0),
        ],
    )
    picks = pick_dockstring_seeds(
        dataset_path=dataset,
        target="F2",
        n_candidates=2,
        elite_smiles=[],
        basin_index_path=tmp_path / "missing.jsonl",
        max_similarity_diverse=1.0,
        pool_fraction=1.0,
        one_per_cluster=False,
    )
    assert len(picks.candidates) >= 1
    assert picks.arguments.get("pool_source") == "dataset"
