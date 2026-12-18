"""Local, supplementary QED and SA Score annotations for saved molecular structures.

These descriptors do not change screening, docking caches, budgets, or ranking.
Historical runs can be enriched without loading their generation/docking components.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import csv
from functools import lru_cache
import io
import json
import math
from pathlib import Path
import sqlite3

from .state import encode, file_hash, run_lock, write_json, write_text


@lru_cache(maxsize=1)
def metric_provenance():
    from rdkit import rdBase
    from rdkit.Chem import QED
    from rdkit.Contrib.SA_Score import sascorer

    return {
        "rdkit_version": rdBase.rdkitVersion,
        "qed": {"method": "rdkit.Chem.QED.qed (default weights)", "range": [0, 1],
                "direction": "maximize", "source_sha256": file_hash(QED.__file__)},
        "sa_score": {"method": "RDKit SA_Score (Ertl-Schuffenhauer)", "range": [1, 10],
                     "direction": "minimize", "source_sha256": file_hash(sascorer.__file__),
                     "fragment_data_sha256": file_hash(Path(sascorer.__file__).with_name("fpscores.pkl.gz"))},
        "implementation_sha256": file_hash(Path(__file__)),
        "interpretation": "QED estimates drug-likeness; SA Score estimates synthetic accessibility. "
                          "Neither establishes activity, safety, or a viable synthesis route.",
    }


def calculate_metrics(smiles):
    from rdkit import Chem, rdBase
    from rdkit.Chem import QED
    from rdkit.Contrib.SA_Score import sascorer

    result = {"qed": None, "sa_score": None, "errors": {}}
    with rdBase.BlockLogs():
        mol = Chem.MolFromSmiles(smiles) if isinstance(smiles, str) else None
    if mol is None or not mol.GetNumHeavyAtoms():
        return {**result, "status": "failed", "errors": {"structure": "InvalidOrEmptySmiles"}}
    for name, calculator, lower, upper in (("qed", QED.qed, 0, 1),
                                           ("sa_score", sascorer.calculateScore, 1, 10)):
        try:
            value = float(calculator(mol))
            if not math.isfinite(value) or not lower <= value <= upper:
                raise ValueError("Descriptor outside its documented range")
            result[name] = value
        except Exception as exc:
            result["errors"][name] = type(exc).__name__
    result["status"] = ("completed" if not result["errors"] else
                        "failed" if result["qed"] is None and result["sa_score"] is None else "partial")
    return result


def update_metrics(db):
    """Cache annotations by stored structure and calculator provenance.

    Only the supplemental table is written. Original molecular payloads and
    scientific checkpoints remain the record of what ran at experiment time.
    """
    from .potency import ensure_schema
    ensure_schema(db)  # Empty optional tables let the readable views work before a model is configured.
    from .evaluation import ensure_schema as ensure_evaluation_schema
    ensure_evaluation_schema(db)
    provenance = encode(metric_provenance())
    db.execute("""CREATE TABLE IF NOT EXISTS molecule_metrics (
        molecule_id TEXT PRIMARY KEY,
        canonical_smiles TEXT NOT NULL,
        qed REAL CHECK(qed BETWEEN 0 AND 1),
        sa_score REAL CHECK(sa_score BETWEEN 1 AND 10),
        status TEXT NOT NULL CHECK(status IN ('completed', 'partial', 'failed')),
        errors TEXT NOT NULL,
        provenance TEXT NOT NULL
    )""")
    computed = 0
    with db:
        for cid, payload in db.execute("SELECT id,payload FROM molecules ORDER BY id").fetchall():
            smiles = json.loads(payload)["canonical_smiles"]
            previous = db.execute("SELECT canonical_smiles,provenance FROM molecule_metrics WHERE molecule_id=?",
                                  (cid,)).fetchone()
            if previous and tuple(previous) == (smiles, provenance):
                continue
            result = calculate_metrics(smiles)
            db.execute("INSERT OR REPLACE INTO molecule_metrics VALUES (?,?,?,?,?,?,?)",
                       (cid, smiles, result["qed"], result["sa_score"], result["status"],
                        encode(result["errors"]), provenance))
            computed += 1
    return computed


def export_metrics(db, directory, round_id):
    """Export saved annotations, with seed and candidate identity, without recalculation."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='molecule_metrics'").fetchone():
        return
    rows = []
    for cid, first_round, payload, smiles, qed, sa_score, status, errors, provenance in db.execute("""
        SELECT m.id,m.first_round,m.payload,d.canonical_smiles,d.qed,d.sa_score,d.status,d.errors,d.provenance
        FROM molecules m JOIN molecule_metrics d ON d.molecule_id=m.id
        WHERE m.first_round <= ? ORDER BY m.first_round,m.id
    """, (round_id,)):
        molecule = json.loads(payload)
        rows.append({"molecule_id": cid, "first_round": first_round, "role": molecule.get("role", "candidate"),
                     "proposal_id": molecule.get("proposal_id"), "canonical_smiles": smiles,
                     "qed": qed, "sa_score": sa_score, "status": status, "errors": json.loads(errors),
                     "provenance": json.loads(provenance)})
    write_json(directory / "molecule_metrics.json", rows)
    buffer = io.StringIO()
    fields = ["molecule_id", "first_round", "role", "proposal_id", "canonical_smiles", "qed", "sa_score",
              "status", "errors"]
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows({**row, "errors": encode(row["errors"])} for row in rows)
    write_text(directory / "molecule_metrics.csv", buffer.getvalue())


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path, help="Existing controller state.sqlite")
    args = parser.parse_args(argv)
    path = args.database.resolve()
    if not path.is_file():
        parser.error("The database must already exist")
    with run_lock(path.parent), closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=30)) as db:
        if not all(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
                   for name in ("molecules", "rounds")):
            parser.error("Expected a workflow controller database with molecules and rounds tables")
        computed = update_metrics(db)
        for (rid,) in db.execute("SELECT id FROM rounds ORDER BY id").fetchall():
            export_metrics(db, path.parent / f"round_{rid:03d}", rid)
        counts = dict(db.execute("SELECT status,COUNT(*) FROM molecule_metrics GROUP BY status").fetchall())
    print(json.dumps({"computed": computed, "status_counts": counts}, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
