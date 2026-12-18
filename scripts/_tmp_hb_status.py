import json
import sqlite3
from pathlib import Path

root = Path(__file__).resolve().parents[1]
e = sorted(
    [
        x
        for x in json.load(open(root / "configs" / "seeds-f2-qed-pen.json"))["roles"]["elite"]
        if x.get("score_is_objective")
    ],
    key=lambda x: x["score"],
)
print("seed_best", e[0]["score"])
print("top3", [round(x["score"], 4) for x in e[:3]])
runs = sorted(
    (root / "runs").glob("team_f2_qed_pen_v3h2*"),
    key=lambda p: p.stat().st_mtime,
    reverse=True,
)
print("latest", runs[0].name if runs else None)
if runs:
    con = sqlite3.connect(f"file:{runs[0] / 'state.sqlite'}?mode=ro", uri=True)
    rows = con.execute("select id,status from rounds order by id").fetchall()
    print("rounds", rows[-8:] if rows else None)
    con.close()
text = (root / "logs" / "f2_qed_pen_v3h_meta.log").read_text(errors="replace")
keys = (
    "NEW ROUND",
    "best f=F2",
    "RSI interrupt",
    "REVERT",
    "Meta stopped",
    "Meta trial",
    "soft_threshold",
    "NEW EXPERIMENT",
)
marks = [line for line in text.splitlines() if any(k in line for k in keys)]
print("--- markers ---")
print("\n".join(marks[-20:]))
print("--- tail ---")
print("\n".join(text.splitlines()[-12:]))
