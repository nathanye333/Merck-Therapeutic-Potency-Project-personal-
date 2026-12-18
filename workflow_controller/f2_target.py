"""Verify F2 campaign targets against successful docking attempts."""
from __future__ import annotations

import json
import math
import sqlite3

from rdkit import Chem
from rdkit.Chem import Descriptors, Lipinski, QED


def verify_f2_target(run_dir, round_id, target, *, qed_pen, qed_weight=10.0):
    """Return a verified measured hit, including Underlimit eligibility."""
    db_path = (run_dir / "state.sqlite").absolute()
    with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
        rows = db.execute(
            "SELECT candidate_id, payload FROM attempts WHERE round_id=? AND status='completed'",
            (round_id,),
        ).fetchall()
    hits = []
    for candidate_id, raw in rows:
        row = json.loads(raw)
        measurement = row.get("measurement") or {}
        dock = measurement.get("score")
        if (row.get("is_synthetic") or measurement.get("direction") != "minimize"
                or not isinstance(dock, (int, float)) or not math.isfinite(dock) or dock > target):
            continue
        mol = Chem.MolFromSmiles(row.get("canonical_smiles") or "")
        if mol is None or not mol.GetNumAtoms():
            continue
        qed = float(QED.qed(mol)) if qed_pen else None
        if not qed_pen and not (
            200 <= Descriptors.MolWt(mol) <= 500
            and mol.GetNumHeavyAtoms() <= 36
            and Lipinski.NumRotatableBonds(mol) <= 8
        ):
            continue
        score = dock + qed_weight * (1.0 - qed) if qed_pen else dock
        if score <= target:
            hits.append({
                "run_id": run_dir.name, "round_id": round_id, "candidate_id": candidate_id,
                "objective": score, "target": target, "raw_docking": dock, "qed": qed,
            })
    return min(hits, key=lambda row: (row["objective"], row["candidate_id"]), default=None)
