import csv
import json
from pathlib import Path

root = Path(__file__).resolve().parents[1]
seeds = json.loads((root / "configs" / "seeds-f2-qed-pen.json").read_text())
molopt = {
    x["inchikey"]: x
    for x in seeds["roles"]["elite"]
    if isinstance(x.get("score_source"), str) and "molopt" in x["score_source"]
}
print("molopt_elites", len(molopt))

# Scan recent docking rankings for molopt inchikeys / smiles overlap
from rdkit import Chem

def inchikey(smi: str) -> str | None:
    m = Chem.MolFromSmiles(smi)
    if m is None:
        return None
    return Chem.MolToInchiKey(m)

runs = sorted(
    (root / "runs").glob("team_f2_qed_pen_v3h2*"),
    key=lambda p: p.stat().st_mtime,
    reverse=True,
)[:4]

for run in runs:
    print("\n==", run.name)
    for ranking in sorted(run.glob("round_*/docking_ranking.csv")):
        with ranking.open(newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        scores = []
        hits = []
        for r in rows:
            smi = r.get("smiles") or r.get("canonical_smiles") or ""
            try:
                sc = float(r.get("score") or r.get("dock_score") or "nan")
            except ValueError:
                continue
            scores.append(sc)
            key = r.get("inchikey") or inchikey(smi)
            if key in molopt:
                hits.append((sc, key, smi[:60]))
        if scores:
            print(
                ranking.parent.name,
                "n",
                len(scores),
                "best",
                min(scores),
                "molopt_hits",
                len(hits),
                hits[:3],
            )

# Write redock queue for top molopt elites
queue = []
for row in sorted(molopt.values(), key=lambda x: x["score"])[:10]:
    queue.append(
        {
            "smiles": row["smiles"],
            "inchikey": row["inchikey"],
            "qed": row.get("qed"),
            "molopt_objective": row["score"],
            "score_source": row.get("score_source"),
        }
    )
out = root / "scripts" / "outputs" / "molopt_live_redock"
out.mkdir(parents=True, exist_ok=True)
(qpath := out / "queue.json").write_text(json.dumps(queue, indent=2) + "\n", encoding="utf-8")
print("\nwrote", qpath, "n=", len(queue))
for q in queue:
    print(q["molopt_objective"], q["smiles"][:70])
