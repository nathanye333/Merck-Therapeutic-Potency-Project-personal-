import json
from pathlib import Path
from rdkit import Chem
from rdkit.Chem import QED

p = Path("scripts/outputs/molopt_qed_lift/results.jsonl")
if not p.exists():
    print("missing")
    raise SystemExit
rows = [json.loads(l) for l in p.read_text().splitlines() if l.strip()]
scored = []
for r in rows:
    if r.get("score") is None:
        continue
    q = r.get("qed")
    if q is None:
        m = Chem.MolFromSmiles(r["smiles"])
        q = float(QED.qed(m)) if m else None
    if q is None:
        continue
    obj = float(r["score"]) + 10 * (1 - float(q))
    scored.append((obj, float(r["score"]), float(q), r.get("role"), r["smiles"]))
scored.sort()
print("n", len(rows), "scored", len(scored))
for s in scored:
    print(f"obj={s[0]:.4f} dock={s[1]:.3f} qed={s[2]:.4f} {s[3]} {s[4][:65]}")
print("hit", any(s[0] <= -11.5 for s in scored))
