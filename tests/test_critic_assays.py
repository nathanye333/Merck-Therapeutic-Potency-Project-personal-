import json

import pytest

from workflow_controller import critic_assays as ca, critic_tools as ct
from workflow_controller.state import file_hash
from tests.test_critic_investigation import hop


@pytest.fixture
def archive(tmp_path):
    assay = {"assay_chembl_id": "CHEMBL_TEST", "description": "Uses S-2238", "target_chembl_id": "CHEMBL204"}
    activities = [{"activity_id": i, "canonical_smiles": "CCO", "assay_chembl_id": "CHEMBL_TEST",
                   "standard_value": str(i), "standard_units": "nM"} for i in range(1, 23)]
    activities += [{"activity_id": 99, "canonical_smiles": "CCCC", "assay_chembl_id": "CHEMBL_TEST"},
                   {"activity_id": 100, "canonical_smiles": "CCO", "assay_chembl_id": "OTHER"}]
    for name, value in (("activity", activities), ("assay", [assay]), ("dataset", []), ("splits", {})):
        (tmp_path / (name + ".json")).write_text(json.dumps(value))
    manifest = {name + "_sha256": file_hash(tmp_path / (name + ".json")) for name in ("dataset", "splits")}
    report = manifest | {"sources": {name: file_hash(tmp_path / name) for name in ("activity.json", "assay.json")}}
    (tmp_path / "curation_report.json").write_text(json.dumps(report))
    return tmp_path, manifest


def test_exact_molecule_assay_join_provenance_and_truncation(archive):
    directory, manifest = archive
    result = ca.AssayArchive(directory, directory, manifest).record({"structure_id": "s1", "smiles": "CCO"}, "CHEMBL_TEST")
    assert result["availability"] == "available"
    assert result["matched_record_count"] == 22 and result["records_omitted"] == 2
    assert len(result["activities"]) == 20
    assert all(r["canonical_smiles"] == "CCO" and r["activity_id"] not in {99, 100} for r in result["activities"])
    assert result["assay"]["assay_parameters"] is None
    assert all(len(r["raw_record_sha256"]) == 64 for r in result["activities"])
    assert result["source_file_hashes"]["activity.json"] == file_hash(directory / "activity.json")
    missing = ca.AssayArchive(directory, directory, manifest).record({"structure_id": "s1", "smiles": "CCO"}, "MISSING")
    assert missing["availability"] == "unavailable" and missing["assay"] is None and not missing["activities"]


@pytest.mark.parametrize("filename", ["activity.json", "assay.json", "dataset.json", "splits.json"])
def test_changed_sources_are_rejected(archive, filename):
    directory, manifest = archive
    (directory / filename).write_text("[] ")
    with pytest.raises(ValueError, match="mismatch"):
        ca.AssayArchive(directory, directory, manifest)


def test_assay_reference_must_be_discovered_not_guessed():
    ref = ca.evidence_id("s1", "CHEMBL_TEST")
    key = "context:neighbors:proposal_0001"
    full = {"policy": {}, key: {"data": {"neighbors": [{"assay_evidence_ids": [ref]}]}}, ref: {"data": {"secret": "source"}}}
    visible = {"policy": {}}
    report = {"round_id": 1, "molecules": [{"row_id": "proposal_0001"}]}
    decision = hop("assay_records") | {"evidence_id": ref}
    assert ref not in ct.catalog(full, visible)
    with pytest.raises(ValueError, match="not discovered"):
        ct.validate_hop(json.dumps(decision), report, visible)
    visible.update(ct.retrieve(hop("training_neighbors", "proposal_0001"), report, full))
    assert ref in ct.catalog(full, visible) and ref not in visible
    valid = ct.validate_hop(json.dumps(decision), report, visible)
    assert ct.retrieve(valid, report, full) == {ref: full[ref]}
    for invalid in (decision | {"row_id": "proposal_0001"}, hop() | {"evidence_id": ref},
                    hop("training_neighbors", "proposal_0001") | {"evidence_id": ref}):
        with pytest.raises(ValueError):
            ct.validate_hop(json.dumps(invalid), report, visible)
