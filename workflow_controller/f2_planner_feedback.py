"""Measured F2 feedback for the planner, with a bounded QED-pen action board."""

import csv
import json
from collections import defaultdict
from statistics import mean

from rdkit import Chem
from rdkit.Chem import QED


def _csv_rows(path):
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            return list(csv.DictReader(handle))
    except OSError:
        return []


def measured_f2_feedback(run_dir, rid):
    measured = []
    for round_id in range(max(1, rid - 5), rid):
        directory = run_dir / f"round_{round_id:03d}"
        if not (directory / "docking_analysis.json").is_file():
            continue
        candidates = {
            row["candidate_id"]: row for row in _csv_rows(directory / "candidates.csv")
            if row.get("docking_score")
        }
        for row in _csv_rows(directory / "docking_results.csv"):
            if row.get("status") != "completed":
                continue
            try:
                docking = float(json.loads(row["measurement"])["score"])
                mol = Chem.MolFromSmiles(row["canonical_smiles"])
                if mol is None:
                    continue
                qed = QED.qed(mol)
            except (KeyError, TypeError, ValueError, RuntimeError):
                continue
            candidate = candidates.get(row["candidate_id"], {})
            try:
                predicted = float(candidate["predicted_score"])
            except (KeyError, TypeError, ValueError):
                predicted = None
            if candidate.get("prediction_endpoint") == "F2_qed_pen":
                predicted = None
            measured.append({
                "round": round_id, "raw_f2": docking, "qed": qed,
                "error": None if predicted is None else predicted - docking,
                "source": candidate.get("generation_source") or "unknown",
                "parent": candidate.get("parent_id"),
            })
    if not measured:
        return {}

    def summarize(rows):
        errors = [r["error"] for r in rows if r["error"] is not None]
        return {
            "docked": len(rows), "best_raw_f2": round(min(r["raw_f2"] for r in rows), 3),
            "mean_qed": round(mean(r["qed"] for r in rows), 3),
            "raw_f2_le_minus_12": sum(r["raw_f2"] <= -12 for r in rows),
            "paired_predictions": len(errors),
            "mean_predicted_minus_raw_f2": round(mean(errors), 3) if errors else None,
        }

    by_source, by_parent = defaultdict(list), defaultdict(list)
    for row in measured:
        by_source[row["source"]].append(row)
        if row["parent"]:
            by_parent[row["parent"]].append(row)

    def summarize_groups(groups):
        return {
            key: summarize(rows) for key, rows in sorted(
                groups.items(), key=lambda item: (min(r["raw_f2"] for r in item[1]), item[0]),
            )[:6]
        }

    tail = [r for r in measured if r["raw_f2"] <= -11.5]
    return {
        "rounds": sorted({r["round"] for r in measured}),
        "overall": summarize(measured),
        "raw_f2_le_minus_11_5": summarize(tail) if tail else None,
        "by_generator": summarize_groups(by_source),
        "by_parent_id": summarize_groups(by_parent),
    }


def measured_potency_parents(attempts, *, retired, rid, best, metric, fingerprinter):
    """Offer distinct run-measured scaffolds with raw potency and objective headroom."""
    if best is None:
        return []
    ranked = []
    for attempt in attempts:
        if (attempt["round_id"] >= rid or attempt.get("status") != "completed"
                or attempt.get("is_synthetic") or attempt["candidate_id"] in retired):
            continue
        raw = (attempt.get("measurement") or {}).get("score")
        smiles = attempt.get("canonical_smiles")
        if raw is not None and raw <= best + 1.0 and smiles:
            ranked.append((raw, attempt["candidate_id"], smiles))
    parents = {}
    for raw, cid, smiles in sorted(ranked):
        qed = metric.qed_of(smiles)
        score = metric.from_docking(raw, qed=qed)
        if qed < 0.70 or score > best + 1.0:
            continue
        family = fingerprinter.scaffold(smiles, generic=True)
        if family:
            parents.setdefault(family, {
                "candidate_id": cid, "smiles": smiles, "score": score, "family": family,
                "raw_f2": raw, "qed": qed, "trial_round": None,
            })
        if len(parents) == 6:
            break
    return list(parents.values())
