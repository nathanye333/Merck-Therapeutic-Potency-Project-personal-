import csv
import json
from pathlib import Path

root = Path(__file__).resolve().parents[1]
seeds = json.loads((root / "configs" / "seeds-f2-qed-pen.json").read_text())
elites = [x for x in seeds["roles"]["elite"] if x.get("score_is_objective")]
live = [x for x in elites if "live_dockstring_redock" in str(x.get("score_source"))]
print("elite_n", len(elites), "live_n", len(live))
print("live_top", [(round(x["score"], 4), x["smiles"][:50]) for x in sorted(live, key=lambda z: z["score"])[:5]])

keys = {x["inchikey"] for x in live}
run = sorted((root / "runs").glob("team_f2_qed_pen_v3h2_22a37d6ff1d7"), key=lambda p: p.stat().st_mtime)[-1]
print("run", run.name)
for ranking in sorted(run.glob("round_*/docking_ranking.csv")):
    rows = list(csv.DictReader(ranking.open(encoding="utf-8")))
    scores = []
    hits = 0
    for r in rows:
        try:
            sc = float(r.get("score") or "nan")
        except ValueError:
            continue
        scores.append(sc)
        if (r.get("inchikey") or "") in keys:
            hits += 1
    print(ranking.parent.name, "n", len(scores), "best", min(scores) if scores else None, "live_hits", hits)
