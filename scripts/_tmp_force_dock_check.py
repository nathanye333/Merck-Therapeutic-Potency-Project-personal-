import csv
import json
from pathlib import Path

run = Path("runs/team_f2_qed_pen_v3h2_a568f860b67d")
focus = {
    e["smiles"]: e["score"]
    for e in json.loads(Path("configs/seeds-f2-qed-pen-live-focus.json").read_text())[
        "roles"
    ]["elite"]
}
print("focus", len(focus))
for ranking in sorted(run.glob("round_*/docking_ranking.csv")):
    rows = list(csv.DictReader(ranking.open(encoding="utf-8")))
    scores = [float(r["score"]) for r in rows if r.get("score")]
    hits = []
    for r in rows:
        smi = r.get("smiles") or r.get("canonical_smiles") or ""
        if smi in focus:
            hits.append((float(r["score"]), smi[:60]))
    print(
        ranking.parent.name,
        "n",
        len(scores),
        "best",
        min(scores) if scores else None,
        "focus_hits",
        len(hits),
        hits[:5],
    )
    for r in sorted(rows, key=lambda x: float(x["score"]))[:3]:
        print(" ", round(float(r["score"]), 4), (r.get("smiles") or "")[:70])

# selection report round 1
rep = run / "round_001" / "selection_report.json"
if rep.exists():
    data = json.loads(rep.read_text())
    print("selection keys", list(data)[:20])
log = Path("logs/f2_qed_pen_v3h_meta.log").read_text(errors="replace")
for line in log.splitlines():
    if "force" in line.lower() or "Starter" in line:
        print("LOG", line[:160])
