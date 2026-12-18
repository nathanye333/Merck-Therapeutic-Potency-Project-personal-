import json
import sqlite3
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED

run = Path("runs/team_f2_qed_pen_v3h2_e70f823c667e")
con = sqlite3.connect(f"file:{run / 'state.sqlite'}?mode=ro", uri=True)
best = None
for mid, payload in con.execute("select id, payload from molecules"):
    p = json.loads(payload)
    if p.get("role") != "seed":
        continue
    smi = p.get("canonical_smiles")
    att = con.execute(
        "select status, payload from attempts where candidate_id=?", (mid,)
    ).fetchone()
    if not att:
        print("no_attempt", smi[:60])
        continue
    status, ap = att
    ap = json.loads(ap) if ap else {}
    meas = ap.get("measurement") or {}
    score = meas.get("score")
    m = Chem.MolFromSmiles(smi) if smi else None
    q = float(QED.qed(m)) if m else None
    obj = (float(score) + 10 * (1 - q)) if score is not None and q is not None else None
    print(f"status={status} dock={score} qed={q} obj={obj} {smi[:65]}")
    if obj is not None and (best is None or obj < best[0]):
        best = (obj, score, q, smi)

# all completed attempts ranked
rows = []
for cid, status, payload in con.execute(
    "select candidate_id, status, payload from attempts where round_id=1 and status='completed'"
):
    p = json.loads(payload)
    score = (p.get("measurement") or {}).get("score")
    if score is None:
        continue
    smi = p.get("canonical_smiles")
    m = Chem.MolFromSmiles(smi) if smi else None
    q = float(QED.qed(m)) if m else None
    if q is None:
        continue
    obj = float(score) + 10 * (1 - q)
    rows.append((obj, float(score), q, smi))
rows.sort()
print("completed", len(rows), "best_obj", rows[0] if rows else None)
for r in rows[:8]:
    print(f"  obj={r[0]:.4f} dock={r[1]:.3f} qed={r[2]:.4f} {r[3][:65]}")
con.close()
print("seed_best_pair", best)
