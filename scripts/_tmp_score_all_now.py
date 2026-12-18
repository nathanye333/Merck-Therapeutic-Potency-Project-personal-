#!/usr/bin/env python3
import json
import sqlite3
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED

print("=== SAR ===")
best = None
hits = []
for path in sorted(Path("scripts/outputs").glob("parent_sar_v*/results.jsonl")):
    n = 0
    for line in path.read_text().splitlines():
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
        n += 1
        rec = (obj, float(r["score"]), q, r["smiles"], path.parent.name)
        if best is None or obj < best[0]:
            best = rec
        if obj <= -11.5:
            hits.append(rec)
    print(path.parent.name, "scored", n)
print("SAR_BEST", best)
print("HITS", len(hits))
for h in hits[:5]:
    print(" HIT", h)

print("=== campaign 8fbf ===")
run = Path("runs/team_f2_qed_pen_v3h2_8fbfacde2a88")
if run.exists():
    con = sqlite3.connect(f"file:{run/'state.sqlite'}?mode=ro", uri=True)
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
    print("completed", len(rows), "best", rows[0] if rows else None)
    for r in rows[:5]:
        mark = " HIT" if r[0] <= -11.5 else ""
        print(f"  {r[0]:.4f} dock={r[1]:.3f} qed={r[2]:.4f}{mark} {r[3][:55]}")
    con.close()

live = json.loads(Path("configs/seeds-f2-qed-pen-live-focus.json").read_text())[
    "roles"
]["elite"]
print("LIVE_BEST", min(float(x["score"]) for x in live))
