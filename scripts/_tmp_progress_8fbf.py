#!/usr/bin/env python3
import json
import sqlite3
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED

run = Path("runs/team_f2_qed_pen_v3h2_8fbfacde2a88")
print("exists", run.exists())
if not run.exists():
    raise SystemExit(0)
db = run / "state.sqlite"
con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
n_att = con.execute("select count(*) from attempts").fetchone()[0]
n_ok = con.execute("select count(*) from attempts where status='completed'").fetchone()[0]
print("attempts", n_att, "completed", n_ok)
rows = []
for cid, status, payload in con.execute(
    "select candidate_id, status, payload from attempts where status='completed'"
):
    p = json.loads(payload)
    score = (p.get("measurement") or {}).get("score")
    smi = p.get("canonical_smiles")
    if score is None or not smi:
        continue
    m = Chem.MolFromSmiles(smi)
    if m is None:
        continue
    q = float(QED.qed(m))
    obj = float(score) + 10 * (1 - q)
    rows.append((obj, float(score), q, smi))
rows.sort()
print("best", rows[0] if rows else None)
for r in rows[:8]:
    mark = " HIT" if r[0] <= -11.5 else ""
    print(f"  obj={r[0]:.4f} dock={r[1]:.3f} qed={r[2]:.4f}{mark} {r[3][:60]}")
print("hit", any(r[0] <= -11.5 for r in rows))
con.close()

sar = Path("scripts/outputs/parent_sar_v1/results.jsonl")
if sar.exists():
    srows = []
    for line in sar.read_text().splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("score") is None:
            continue
        m = Chem.MolFromSmiles(r["smiles"])
        if m is None:
            continue
        q = float(QED.qed(m))
        obj = float(r["score"]) + 10 * (1 - q)
        srows.append((obj, float(r["score"]), q, r["smiles"]))
    srows.sort()
    print("sar_scored", len(srows), "best", srows[0] if srows else None)
    for r in srows[:6]:
        mark = " HIT" if r[0] <= -11.5 else ""
        print(f"  sar obj={r[0]:.4f} dock={r[1]:.3f} qed={r[2]:.4f}{mark} {r[3][:55]}")
    print("sar_hit", any(r[0] <= -11.5 for r in srows))
