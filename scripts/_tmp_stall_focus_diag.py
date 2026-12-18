import csv
import json
import sqlite3
from pathlib import Path

root = Path(__file__).resolve().parents[1]
focus = json.loads((root / "configs" / "seeds-f2-qed-pen-live-focus.json").read_text())
focus_smiles = {e["smiles"] for e in focus["roles"]["elite"]}
focus_keys = {e["inchikey"] for e in focus["roles"]["elite"]}
print("focus_n", len(focus_smiles))

run = root / "runs" / "team_f2_qed_pen_v3h2_ed8751638b78"
print("run", run.name)
# starter seeds from round 1 config
con = sqlite3.connect(f"file:{run / 'state.sqlite'}?mode=ro", uri=True)
cfg = json.loads(con.execute("select config from rounds where id=1").fetchone()[0])
seeds = cfg.get("seeds") or []
print("round1_seeds_n", len(seeds))
print("focus_in_starters", sum(1 for s in seeds if s in focus_smiles))
# docking rankings
for ranking in sorted(run.glob("round_*/docking_ranking.csv")):
    rows = list(csv.DictReader(ranking.open(encoding="utf-8")))
    scores = [float(r["score"]) for r in rows if r.get("score")]
    hits = sum(1 for r in rows if (r.get("inchikey") or "") in focus_keys or (r.get("smiles") or "") in focus_smiles)
    print(ranking.parent.name, "n", len(scores), "best", min(scores) if scores else None, "focus_hits", hits)
    if rows:
        top = sorted(rows, key=lambda r: float(r["score"]))[:3]
        for r in top:
            print(" ", round(float(r["score"]), 4), (r.get("smiles") or "")[:70])
# planner elites if present
for path in sorted(run.glob("round_*/planner_request.json"))[-2:]:
    req = json.loads(path.read_text())
    elites = req.get("elites") or req.get("elite_pool") or []
    print(path.parent.name, "planner_elites", len(elites))
    for e in elites[:8]:
        smi = e.get("smiles") or ""
        print(" ", e.get("dock"), "focus" if smi in focus_smiles else "other", smi[:60])
con.close()
