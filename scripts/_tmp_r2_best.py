import csv
import json
from pathlib import Path

run = Path("runs/team_f2_qed_pen_v3h2_dad68ad80370")
for ranking in sorted(run.glob("round_*/docking_ranking.csv")):
    rows = list(csv.DictReader(ranking.open(encoding="utf-8")))
    if not rows:
        continue
    top = sorted(rows, key=lambda r: float(r["score"]))[:5]
    print("==", ranking.parent.name)
    for r in top:
        print(round(float(r["score"]), 4), (r.get("smiles") or "")[:80])

# also bump force-dock window in controller if still <=2
text = Path("workflow_controller/controller.py").read_text(encoding="utf-8")
print("force_window_line_present", "config.round_id <= 2" in text)
