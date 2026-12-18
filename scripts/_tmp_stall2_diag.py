import csv
import json
from pathlib import Path

run = Path("runs/team_f2_qed_pen_v3h2_bf090c5c7271")
focus = {
    e["smiles"]
    for e in json.loads(Path("configs/seeds-f2-qed-pen-live-focus.json").read_text())[
        "roles"
    ]["elite"]
}
for ranking in sorted(run.glob("round_*/docking_ranking.csv")):
    rows = list(csv.DictReader(ranking.open(encoding="utf-8")))
    scores = [float(r["score"]) for r in rows if r.get("score")]
    hits = sum(1 for r in rows if (r.get("smiles") or "") in focus)
    print(ranking.parent.name, "n", len(scores), "best", min(scores) if scores else None, "focus_hits", hits)
    for r in sorted(rows, key=lambda x: float(x["score"]))[:2]:
        print(" ", round(float(r["score"]), 4), (r.get("smiles") or "")[:75])

# planner settings snapshot
req = json.loads((run / "round_003" / "planner_request.json").read_text())
# may nest differently
print("keys", list(req)[:20])
