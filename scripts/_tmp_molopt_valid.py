import json
from pathlib import Path
from rdkit import Chem

root = Path(__file__).resolve().parents[1]
seeds = json.loads((root / "configs" / "seeds-f2-qed-pen.json").read_text())
molopt = [x for x in seeds["roles"]["elite"] if "molopt" in str(x.get("score_source"))]
print("n", len(molopt))
for x in sorted(molopt, key=lambda z: z["score"])[:10]:
    m = Chem.MolFromSmiles(x["smiles"])
    print("ok" if m else "BAD", round(x["score"], 3), x["smiles"][:80])

keys = {x["inchikey"] for x in molopt}
smiles_set = {x["smiles"] for x in molopt}
for run in sorted(
    (root / "runs").glob("team_f2_qed_pen_v3h2*"),
    key=lambda p: p.stat().st_mtime,
    reverse=True,
)[:3]:
    for ef in sorted(run.glob("round_*/elites.json"))[-2:]:
        data = json.loads(ef.read_text())
        members = data.get("members") or data.get("elites") or []
        if isinstance(data, list):
            members = data
        hit = 0
        for m in members:
            smi = m.get("smiles") or m.get("canonical_smiles")
            ik = m.get("inchikey")
            if ik in keys or smi in smiles_set:
                hit += 1
        print(run.name, ef.parent.name, "elite_n", len(members), "molopt_in_elite", hit)
