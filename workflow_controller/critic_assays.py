"""Hash-verified local assay records linked to already retrieved training neighbors."""
from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path

from .state import digest, file_hash

PREFIX = "context:assay:"
MAX_RECORDS = 20
ASSAY_FIELDS = ("assay_chembl_id", "target_chembl_id", "assay_organism", "assay_type",
                "description", "confidence_score", "assay_parameters", "variant_sequence", "document_chembl_id")
ACTIVITY_FIELDS = ("activity_id", "molecule_chembl_id", "assay_chembl_id", "document_chembl_id",
                   "canonical_smiles", "target_chembl_id", "target_organism", "standard_type",
                   "standard_relation", "standard_value", "standard_units", "assay_description",
                   "activity_properties", "data_validity_comment", "potential_duplicate")


def evidence_id(structure_id, assay_id):
    return PREFIX + structure_id + ":" + assay_id


def discovered_links(visible):
    return {link for key, item in visible.items() if key.startswith("context:neighbors:")
            for neighbor in item.get("data", {}).get("neighbors", [])
            for link in neighbor.get("assay_evidence_ids", [])}


class AssayArchive:
    def __init__(self, snapshot_dir, dataset_dir, manifest):
        from .potency_data import read_records
        source, dataset = Path(snapshot_dir), Path(dataset_dir)
        report = json.loads((dataset / "curation_report.json").read_text())
        for filename, key in (("dataset.json", "dataset_sha256"), ("splits.json", "splits_sha256")):
            if file_hash(dataset / filename) != manifest[key] or report[key] != manifest[key]:
                raise ValueError("Assay archive dataset provenance mismatch")
        self.hashes = {}
        for filename in ("activity.json", "assay.json"):
            path = source / filename
            if path.stat().st_size > 100_000_000:
                raise ValueError("Assay archive file size limit")
            self.hashes[filename] = file_hash(path)
            if self.hashes[filename] != report["sources"][filename]:
                raise ValueError("Assay archive source hash mismatch")
        self.assays = {}
        for row in read_records(source / "assay.json"):
            key = row["assay_chembl_id"]
            if key in self.assays:
                raise ValueError("Duplicate assay identifier in archive")
            self.assays[key] = row
        self.activities = defaultdict(list)
        for row in read_records(source / "activity.json"):
            self.activities[row.get("assay_chembl_id")].append(row)
        self.standardized = {}

    def record(self, neighbor, assay_id):
        from .potency_data import standardize
        selected = []
        for activity in self.activities.get(assay_id, []):
            smiles = activity.get("canonical_smiles")
            if smiles not in self.standardized:
                try:
                    self.standardized[smiles] = standardize(smiles)
                except (ValueError, TypeError):
                    self.standardized[smiles] = None
            if self.standardized[smiles] == neighbor["smiles"]:
                selected.append(activity)
        selected.sort(key=lambda r: (str(r.get("activity_id")), digest(r)))
        assay = self.assays.get(assay_id)
        return {"structure_id": neighbor["structure_id"], "assay_id": assay_id,
                "availability": "available" if assay is not None and selected else "unavailable",
                "assay": {k: assay.get(k) for k in ASSAY_FIELDS} if assay else None,
                "activities": [{**{k: r.get(k) for k in ACTIVITY_FIELDS}, "raw_record_sha256": digest(r)}
                               for r in selected[:MAX_RECORDS]],
                "matched_record_count": len(selected), "records_omitted": max(0, len(selected) - MAX_RECORDS),
                "assay_record_sha256": digest(assay) if assay else None, "source_file_hashes": self.hashes,
                "interpretation": "Records for this training neighbor only, not candidate measurements. Includes matching source records without assuming all were retained in training. Null fields are unreported. Missing, omitted or conflicting records limit conclusions; no literature-wide absence claim."}


def add_to_context(evidence, config, potency):
    archive = AssayArchive(config["assay_snapshot_dir"], config["dataset_dir"], potency.manifest)
    added, considered = 0, set()
    for key, item in list(evidence.items.items()):
        if not key.startswith("context:neighbors:"):
            continue
        for neighbor in item["data"]["neighbors"]:
            for assay_id in (neighbor.get("experimental") or {}).get("assay_ids", []):
                ref = evidence_id(neighbor["structure_id"], assay_id)
                if ref in considered:
                    continue
                considered.add(ref)
                added += evidence.add(ref, "Hash-verified local ChEMBL activity.json and assay.json", archive.record(neighbor, assay_id))
    return {"status": "available", "linked_records_included": added, "linked_records_considered": len(considered),
            "source_file_hashes": archive.hashes, "scope": "Linked training neighbors only; fields and record counts are bounded."}
