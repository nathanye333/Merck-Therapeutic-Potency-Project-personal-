"""Auditable, conservative human thrombin IC50 curation and leakage-safe splits.

Input snapshots are local ChEMBL activity/assay JSON and optional BindingDB audit
records. No network requests, generated labels, or docking scores are used.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
import hashlib
import json
import math
from pathlib import Path
import re
import statistics

from rdkit import Chem, rdBase
from rdkit.Chem import rdFingerprintGenerator
from rdkit.Chem.MolStandardize import rdMolStandardize
from rdkit.Chem.Scaffolds import MurckoScaffold

from .state import file_hash, write_json

PREPROCESSING = {
    "version": 1, "rdkit": rdBase.rdkitVersion,
    "steps": ["Cleanup", "FragmentParent", "Uncharger", "SanitizeMol", "canonical_isomeric_smiles"],
    "tautomer_canonicalization": False,
    "fingerprint": {"radius": 2, "fpSize": 2048, "includeChirality": True},
}


def standardize(smiles):
    with rdBase.BlockLogs():
        mol = Chem.MolFromSmiles(smiles) if isinstance(smiles, str) else None
        if mol is None or not mol.GetNumHeavyAtoms():
            raise ValueError("invalid_structure")
        mol = rdMolStandardize.Cleanup(mol)
        mol = rdMolStandardize.FragmentParent(mol)
        mol = rdMolStandardize.Uncharger().uncharge(mol)
        Chem.SanitizeMol(mol)
        if not mol.GetNumHeavyAtoms():
            raise ValueError("empty_parent")
        return Chem.MolToSmiles(mol, isomericSmiles=True)


def fingerprint(smiles):
    return rdFingerprintGenerator.GetMorganGenerator(**PREPROCESSING["fingerprint"]).GetFingerprint(
        Chem.MolFromSmiles(smiles))


def pic50(value, units="nM", relation="="):
    if relation != "=" or units != "nM" or isinstance(value, bool):
        raise ValueError("requires_exact_ic50_nm")
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("requires_positive_finite_ic50")
    return 9.0 - math.log10(value)


def assay_exclusion(activity, assay):
    """Fail closed on missing target evidence and matrix/endpoint ambiguity.

    Explicit 'unknown origin' overrides the target's human mapping. Expression in
    cells is allowed; cell-based activity assays are not. Allosteric assays with
    competitor additives are withheld for the initial general enzyme model.
    """
    if activity.get("target_chembl_id") != "CHEMBL204" or assay.get("target_chembl_id") != "CHEMBL204":
        return "wrong_or_missing_target"
    if assay.get("confidence_score") != 9 or assay.get("assay_organism") != "Homo sapiens":
        return "target_identity_review_required"
    if activity.get("assay_type") != "B" or assay.get("assay_type") != "B":
        return "not_binding_assay"
    desc = (assay.get("description") or "").lower()
    if not desc:
        return "missing_assay_description"
    if "unknown origin" in desc:
        return "unknown_enzyme_origin"
    if activity.get("assay_variant_mutation") or assay.get("variant_sequence") or "mutant" in desc:
        return "variant_enzyme"
    if re.search(r"platelet|cell[- ]based|clot|fibrinogen|ecarin|plasma|generation|competitor|heparin", desc):
        return "matrix_or_mechanism_review_required"
    if not re.search(r"thrombin|fiia|factor\s*(?:2a|iia)", desc):
        return "endpoint_description_review_required"
    return None


def read_records(path):
    data = json.loads(Path(path).read_text())
    return data["records"] if isinstance(data, dict) else data


def curate(activities, assays, max_replicate_span=1.0):
    assay_map = {a["assay_chembl_id"]: a for a in assays}
    audit, grouped = [], defaultdict(list)
    seen = set()
    for activity in activities:
        aid = activity.get("assay_chembl_id")
        record = {"activity_id": activity.get("activity_id"), "molecule_id": activity.get("molecule_chembl_id"),
                  "assay_id": aid, "document_id": activity.get("document_chembl_id"),
                  "assay_description": activity.get("assay_description"), "status": "excluded"}
        reason = assay_exclusion(activity, assay_map.get(aid, {}))
        if activity.get("standard_type") != "IC50":
            reason = "not_ic50"
        elif activity.get("potential_duplicate"):
            reason = "source_duplicate_flag"
        elif activity.get("data_validity_comment") not in (None, "Manually validated"):
            reason = "source_validity_flag"
        if not reason:
            try:
                y = pic50(activity.get("standard_value"), activity.get("standard_units"),
                          activity.get("standard_relation"))
                smi = standardize(activity.get("canonical_smiles"))
                # Keep enantiomers in one split even though their labels remain distinct.
                mol = Chem.MolFromSmiles(smi)
                if any(atom.GetAtomicNum() not in {1, 5, 6, 7, 8, 9, 14, 15, 16, 17, 35, 53}
                       for atom in mol.GetAtoms()) or mol.GetNumHeavyAtoms() > 80:
                    raise ValueError("outside_small_molecule_scope")
                record.update(smiles=smi, pic50=y, ic50_nm=float(activity["standard_value"]))
                key = (smi, aid, y)
                if key in seen:
                    reason = "duplicate_structure_assay_value"
                else:
                    seen.add(key)
                    record["status"] = "retained_record"
                    grouped[smi].append(record)
            except (ValueError, TypeError, RuntimeError) as exc:
                reason = str(exc) if isinstance(exc, ValueError) else "invalid_value_or_structure"
        record["reason"] = reason
        audit.append(record)
    rows = []
    for smi, records in sorted(grouped.items()):
        ys = [r["pic50"] for r in records]
        if max(ys) - min(ys) > max_replicate_span:
            for r in records:
                r.update(status="excluded", reason="conflicting_structure_measurements")
            continue
        # Equal weight per assay, so extensively replicated assays cannot dominate.
        per_assay = defaultdict(list)
        for r in records:
            per_assay[r["assay_id"]].append(r["pic50"])
        rows.append({"structure_id": hashlib.sha256(smi.encode()).hexdigest()[:24], "smiles": smi,
                     "pic50": statistics.median(statistics.median(v) for v in per_assay.values()),
                     "replicate_span": max(ys) - min(ys), "record_count": len(records),
                     "assay_ids": sorted(per_assay),
                     "document_ids": sorted({r["document_id"] or r["assay_id"] for r in records}),
                     "source_ids": sorted({r["molecule_id"] for r in records}),
                     "scaffold": MurckoScaffold.MurckoScaffoldSmiles(smiles=smi, includeChirality=False) or "ACYCLIC"})
    return rows, audit


def group_split(rows, key="scaffold", seed=20261012):
    """Greedy 70/15/15 grouping, independent of labels; source components stay intact."""
    groups = defaultdict(list)
    if key == "document_ids":
        parent = list(range(len(rows)))
        def root(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        documents = {}
        for i, row in enumerate(rows):
            for doc in row[key]:
                if doc in documents:
                    parent[root(i)] = root(documents[doc])
                documents[doc] = i
        for i in range(len(rows)):
            groups[str(root(i))].append(i)
    else:
        for i, row in enumerate(rows):
            groups[row[key]].append(i)
    if len(groups) < 3:
        raise ValueError("At least three independent groups required")
    order = sorted(groups, key=lambda g: (-len(groups[g]), hashlib.sha256(f"{seed}:{g}".encode()).hexdigest()))
    parts, targets = [[], [], []], [len(rows) * f for f in (0.7, 0.15, 0.15)]
    for g in order:
        chosen = max(range(3), key=lambda j: targets[j] - len(parts[j]))
        parts[chosen].extend(groups[g])
    if any(not p for p in parts):
        raise ValueError("Groups cannot produce three nonempty partitions")
    return {name: sorted(part) for name, part in zip(("train", "validation", "test"), parts)}


def build_dataset(snapshot_dir, output_dir):
    source, out = Path(snapshot_dir), Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    if (out / "dataset.json").exists():
        raise FileExistsError("Use a new dataset directory; snapshots are immutable")
    activity_path = source / "activity.json"
    rows, audit = curate(read_records(activity_path), read_records(source / "assay.json"))
    if len(rows) < 50:
        raise ValueError("Too few curated structures for this evaluation protocol")
    splits = {"scaffold": group_split(rows), "publication": group_split(rows, "document_ids")}
    write_json(out / "dataset.json", rows)
    write_json(out / "record_audit.json", audit)
    write_json(out / "splits.json", splits)
    with (out / "training_data.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["structure_id", "smiles", "pic50", "split"])
        writer.writeheader()
        for split, indices in splits["scaffold"].items():
            writer.writerows({k: row[k] for k in ("structure_id", "smiles", "pic50")} | {"split": split}
                            for row in (rows[i] for i in indices))
    pending_path = source / "bindingdb_exact_ic50_candidates.json"
    pending = read_records(pending_path) if pending_path.exists() else []
    # BindingDB's queried endpoint does not expose sufficient assay metadata to
    # admit its extra structures. Preserve every record for subsequent review.
    write_json(out / "bindingdb_review_queue.json", pending)
    report = {"endpoint": "human_thrombin_pic50", "direction": "maximize", "units": "-log10(M)",
              "source_records": len(audit), "curated_structures": len(rows),
              "retained_records": sum(r["status"] == "retained_record" for r in audit),
              "exclusions": dict(Counter(r["reason"] for r in audit if r["reason"])),
              "bindingdb_records_awaiting_assay_review": len(pending),
              "max_replicate_span": 1.0, "aggregation": "median of per-assay median pIC50; mixed assay conditions remain",
              "preprocessing": PREPROCESSING,
              "split_sizes": {kind: {k: len(v) for k, v in split.items()} for kind, split in splits.items()},
              "sources": {p.name: file_hash(p) for p in (activity_path, source / "assay.json", pending_path) if p.exists()},
              "dataset_sha256": file_hash(out / "dataset.json"), "splits_sha256": file_hash(out / "splits.json"),
              "code_sha256": file_hash(__file__), "limitations": [
                  "Public assay conditions vary; predictions are not assay-specific clinical potency.",
                  "Confidence-8 mappings and BindingDB-only records require additional source review."]}
    write_json(out / "curation_report.json", report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshots", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    print(json.dumps(build_dataset(args.snapshots, args.output), indent=2))


if __name__ == "__main__":
    main()
