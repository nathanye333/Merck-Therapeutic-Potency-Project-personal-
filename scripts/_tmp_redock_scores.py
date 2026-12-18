import json
from pathlib import Path
from rdkit import Chem
from rdkit.Chem import QED

rows = []
path = Path("scripts/outputs/molopt_live_redock/results.jsonl")
for line in path.read_text().splitlines():
    if line.strip():
        rows.append(json.loads(line))
scored = [x for x in rows if x.get("score") is not None]
for r in sorted(scored, key=lambda z: z["score"]):
    q = r.get("qed")
    if q is None:
        m = Chem.MolFromSmiles(r["smiles"])
        q = float(QED.qed(m)) if m else float("nan")
    obj = float(r["score"]) + 10 * (1 - float(q))
    print(
        f"obj={obj:.4f} dock={r['score']:.3f} qed={q:.4f} "
        f"status={r.get('status')} {r['smiles'][:65]}"
    )
print("n", len(rows), "scored", len(scored))
hit = any(
    (float(r["score"]) + 10 * (1 - float(r.get("qed") or QED.qed(Chem.MolFromSmiles(r["smiles"])))))
    <= -11.5
    for r in scored
)
print("hit_neg11_5", hit)
