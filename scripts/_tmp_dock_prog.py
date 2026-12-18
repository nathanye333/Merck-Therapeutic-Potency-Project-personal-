import json
import sqlite3
from pathlib import Path

run = Path("runs/team_f2_qed_pen_v3h2_dad68ad80370")
con = sqlite3.connect(f"file:{run / 'state.sqlite'}?mode=ro", uri=True)
row = con.execute(
    "select payload from stages where round_id=1 and name=?",
    ("prediction:mol_5f04b2347a62b69dad342715",),
).fetchone()
print("failed_pred", row[0] if row else None)
atts = con.execute(
    "select candidate_id, status from attempts where round_id=1"
).fetchall()
print("attempts", len(atts))
from collections import Counter

print(Counter(s for _, s in atts))
# seed attempts
seeds = {
    mid
    for mid, payload in con.execute("select id, payload from molecules")
    if json.loads(payload).get("role") == "seed"
}
for cid, status in atts:
    if cid in seeds:
        print("seed_attempt", status, cid)
con.close()
log = Path("logs/f2_qed_pen_v3h_meta.log").read_text(errors="replace")
print("---tail---")
print("\n".join(log.splitlines()[-12:]))
