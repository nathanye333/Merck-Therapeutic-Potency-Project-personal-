"""Exercise Savio's real dataset staging with small offline TSV fixtures."""
import importlib.util
import json
from pathlib import Path

import pytest

from docking_selection.dockstring_data import DatasetUnavailable


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("savio_dataset_setup", ROOT / "scripts/prepare_dockstring_dataset.py")
SETUP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(SETUP)


DATASET = "inchikey\tsmiles\tF2\nkey-a\tCCO\t-9.2\nkey-b\tCCN\t-6.3\n"
CLUSTERS = "inchikey\tsmiles\tcluster\nkey-a\tCCO\t1\nkey-b\tCCN\t2\n"


def fail_network(*args, **kwargs):
    raise AssertionError("A staged local input must never need the network")


def test_invalid_forced_dataset_source_preserves_previous_output_and_cleans_stage(tmp_path):
    output = tmp_path / "data/dockstring-dataset.tsv"
    output.parent.mkdir()
    output.write_text(DATASET, encoding="utf-8")
    invalid = tmp_path / "truncated.tsv"
    invalid.write_text("inchikey\tsmiles\tF2\nkey-a\tCCO\tNaN\n", encoding="utf-8")
    with pytest.raises(DatasetUnavailable, match="no usable F2"):
        SETUP.prepare_dataset(output, source=invalid, min_rows=2, force=True)
    assert output.read_text(encoding="utf-8") == DATASET
    assert list(output.parent.glob("*.stage")) == []


def test_valid_dataset_reused_without_network_or_requiring_source(tmp_path, monkeypatch):
    output = tmp_path / "dockstring-dataset.tsv"
    output.write_text(DATASET, encoding="utf-8")
    monkeypatch.setattr(SETUP, "download_dataset", fail_network)
    report = SETUP.prepare_dataset(output, source=tmp_path / "absent.tsv", min_rows=2)
    assert report["status"] == "existing"
    assert report["rows"] == 2
    assert report["sha256"] == SETUP.inspect_dataset(output, target="F2", min_rows=2)["sha256"]


def test_invalid_existing_dataset_is_not_replaced_without_explicit_force(tmp_path, monkeypatch):
    output = tmp_path / "dockstring-dataset.tsv"
    output.write_text("<html>failed download</html>", encoding="utf-8")
    monkeypatch.setattr(SETUP, "download_dataset", fail_network)
    with pytest.raises(RuntimeError, match="existing dataset is invalid"):
        SETUP.prepare_dataset(output, min_rows=2)
    assert output.read_text(encoding="utf-8") == "<html>failed download</html>"


def test_cluster_split_rejects_bad_header_and_rows_before_replacing_existing(tmp_path):
    output = tmp_path / "cluster_split.tsv"
    output.write_text(CLUSTERS, encoding="utf-8")
    source = tmp_path / "invalid-clusters.tsv"
    for invalid in ("inchikey\tsmiles\nkey-a\tCCO\n",
                    "inchikey\tsmiles\tcluster\nkey-a\tCCO\tnot-an-integer\n",
                    "inchikey\tsmiles\tcluster\nkey-a\tCCO\t1\n"):
        source.write_text(invalid, encoding="utf-8")
        with pytest.raises(ValueError):
            SETUP.prepare_clusters(tmp_path, {}, source=source, min_rows=2, force=True)
        assert output.read_text(encoding="utf-8") == CLUSTERS
        assert list(tmp_path.glob("*.stage")) == []


def test_cluster_index_build_and_reuse_checks_source_manifest_without_network(tmp_path, monkeypatch):
    dataset = tmp_path / "dockstring-dataset.tsv"
    dataset.write_text(DATASET, encoding="utf-8")
    source = tmp_path / "source-clusters.tsv"
    source.write_text(CLUSTERS, encoding="utf-8")
    dataset_report = SETUP.inspect_dataset(dataset, target="F2", min_rows=2)
    report = SETUP.prepare_clusters(tmp_path, dataset_report, source=source, min_rows=2, force=False)
    assert report["rows"] == 2
    assert report["basins"] == 1
    basin_path = Path(report["basin_index"])
    basin_bytes = basin_path.read_bytes()
    assert json.loads(basin_bytes.decode())["inchikey"] == "key-a"
    monkeypatch.setattr(SETUP.urllib.request, "urlopen", fail_network)
    reused = SETUP.prepare_clusters(tmp_path, dataset_report, source=None, min_rows=2, force=False)
    assert reused == report
    manifest = tmp_path / "f2_cluster_basins.manifest.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["dataset_sha256"] = "wrong-source"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="existing basin index inputs differ"):
        SETUP.prepare_clusters(tmp_path, dataset_report, source=None, min_rows=2, force=False)
    assert basin_path.read_bytes() == basin_bytes


def test_forced_cluster_rebuild_without_shared_keys_preserves_all_working_artifacts(tmp_path):
    dataset = tmp_path / "dockstring-dataset.tsv"
    dataset.write_text(DATASET, encoding="utf-8")
    source = tmp_path / "source-clusters.tsv"
    source.write_text(CLUSTERS, encoding="utf-8")
    dataset_report = SETUP.inspect_dataset(dataset, target="F2", min_rows=2)
    SETUP.prepare_clusters(tmp_path, dataset_report, source=source, min_rows=2, force=False)
    artifacts = [tmp_path / name for name in ("cluster_split.tsv", "f2_cluster_basins.jsonl",
                                             "f2_cluster_basins.manifest.json")]
    before = {path: path.read_bytes() for path in artifacts}
    # The source is structurally valid but has no common keys with the dataset.
    source.write_text("inchikey\tsmiles\tcluster\nother-a\tCCO\t1\nother-b\tCCN\t2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="basin|cluster|shared"):
        SETUP.prepare_clusters(tmp_path, dataset_report, source=source, min_rows=2, force=True)
    assert {path: path.read_bytes() for path in artifacts} == before
    assert list(tmp_path.glob("*.stage")) == []


@pytest.mark.parametrize("corrupt", ["", "{broken\n", "{}\n"])
def test_corrupt_or_truncated_existing_basin_requires_explicit_rebuild(tmp_path, corrupt, monkeypatch):
    dataset = tmp_path / "dockstring-dataset.tsv"
    dataset.write_text(DATASET, encoding="utf-8")
    source = tmp_path / "source-clusters.tsv"
    source.write_text(CLUSTERS, encoding="utf-8")
    dataset_report = SETUP.inspect_dataset(dataset, target="F2", min_rows=2)
    SETUP.prepare_clusters(tmp_path, dataset_report, source=source, min_rows=2, force=False)
    basin = tmp_path / "f2_cluster_basins.jsonl"
    basin.write_text(corrupt, encoding="utf-8")
    monkeypatch.setattr(SETUP.urllib.request, "urlopen", fail_network)
    with pytest.raises(ValueError):
        SETUP.prepare_clusters(tmp_path, dataset_report, source=None, min_rows=2, force=False)
    assert basin.read_text(encoding="utf-8") == corrupt
