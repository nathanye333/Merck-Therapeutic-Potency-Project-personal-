import json
import sqlite3
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED

run = Path("runs/team_f2_qed_pen_v3h2_dad68ad80370")
con = sqlite3.connect(f"file:{run / 'state.sqlite'}?mode=ro", uri=True)
seeds = {}
for mid, payload in con.execute("select id, payload from molecules"):
    p = json.loads(payload)
    if p.get("role") == "seed":
        seeds[mid] = p.get("canonical_smiles")

for mid, smi in seeds.items():
    att = con.execute(
        "select status, payload from attempts where candidate_id=?", (mid,)
    ).fetchone()
    if not att:
        print("no_attempt", smi[:60])
        continue
    status, payload = att
    p = json.loads(payload) if payload else {}
    meas = (p.get("measurement") or {}) if isinstance(p, dict) else {}
    # sometimes nested
    if not meas and isinstance(p.get("docking"), dict):
        meas = p["docking"].get("measurement") or {}
    score = meas.get("score")
    q = None
    m = Chem.MolFromSmiles(smi) if smi else None
    if m is not None:
        q = float(QED.qed(m))
    obj = (float(score) + 10 * (1 - q)) if score is not None and q is not None else None
    print(
        f"status={status} dock={score} qed={q} obj={obj} {smi[:65] if smi else None}"
    )
con.close()
