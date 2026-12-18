import json
from pathlib import Path
from rdkit import Chem
from rdkit.Chem import QED

path = Path("scripts/outputs/molopt_conservative_variants/results.jsonl")
rows = [json.loads(l) for l in path.read_text().splitlines() if l.strip()]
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
for row in scored[:10]:
    print(f"obj={row[0]:.4f} dock={row[1]:.3f} qed={row[2]:.4f} {row[3]} {row[4][:65]}")
print("best_obj", scored[0][0] if scored else None, "hit", any(s[0] <= -11.5 for s in scored))
