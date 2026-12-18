import json
import sqlite3
from pathlib import Path

run = Path("runs/team_f2_qed_pen_v3h2_dad68ad80370")
con = sqlite3.connect(f"file:{run / 'state.sqlite'}?mode=ro", uri=True)

seeds = []
for mid, payload in con.execute("select id, payload from molecules").fetchall():
    p = json.loads(payload)
    if p.get("role") == "seed":
        seeds.append((mid, p.get("canonical_smiles"), p.get("eligible")))
        print("seed_id", mid, "elig", p.get("eligible"))

# prediction stages for those ids
for mid, smi, elig in seeds:
    row = con.execute(
        "select status, substr(payload,1,200) from stages where round_id=1 and name=?",
        (f"prediction:{mid}",),
    ).fetchone()
    print("pred", mid[:16], row)

# docking attempts for seed ids
for mid, smi, elig in seeds:
    row = con.execute(
        "select status from attempts where candidate_id=?", (mid,)
    ).fetchone()
    print("attempt", mid[:16], row)

# any stage names with force
names = con.execute(
    "select name, status from stages where round_id=1 order by name"
).fetchall()
for n, s in names:
    if "force" in n or n in {"selection", "screening", "generation"}:
        print("stage", n, s)

# events mentioning Starter
ev = con.execute(
    "select kind, substr(payload,1,180) from events where round_id=1 order by id"
).fetchall()
for kind, payload in ev:
    if "Starter" in (payload or "") or "force" in (payload or "").lower():
        print("event", kind, payload)

con.close()

# Confirm code on disk has inject
text = Path("workflow_controller/controller.py").read_text(encoding="utf-8")
print("has_force_starter_dock", "force_starter_dock" in text)
print("has_inject_comment", "Force-dock undocked starter" in text or "force-dock undocked starter" in text.lower())
