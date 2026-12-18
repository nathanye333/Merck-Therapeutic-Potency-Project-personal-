import json
import sqlite3
from pathlib import Path

from rdkit import Chem

run = Path("runs/team_f2_qed_pen_v3h2_e70f823c667e")
con = sqlite3.connect(f"file:{run / 'state.sqlite'}?mode=ro", uri=True)
print("starters:")
cfg = json.loads(con.execute("select config from rounds where id=1").fetchone()[0])
for s in cfg.get("seeds") or []:
    print(" ", s[:70])

seeds = {}
for mid, payload in con.execute("select id, payload from molecules"):
    p = json.loads(payload)
    if p.get("role") == "seed":
        seeds[mid] = p
        print(
            "SEED",
            p.get("eligible"),
            (p.get("canonical_smiles") or "")[:65],
        )
        pred = con.execute(
            "select status from stages where round_id=1 and name=?",
            (f"prediction:{mid}",),
        ).fetchone()
        att = con.execute(
            "select status from attempts where candidate_id=?", (mid,)
        ).fetchone()
        print("  pred", pred, "attempt", att)

# selection contains force?
sel = con.execute(
    "select payload from stages where round_id=1 and name='selection' and status='completed'"
).fetchone()
if sel:
    payload = json.loads(sel[0])
    deep = "Cc1cc(C2=N[C@]3"
    n_force = 0
    for item in payload if isinstance(payload, list) else []:
        if item.get("force_starter_dock"):
            n_force += 1
            print("FORCE", (item.get("canonical_smiles") or "")[:70])
        smi = item.get("canonical_smiles") or ""
        if deep in smi:
            print("DEEP_IN_SEL", item.get("force_starter_dock"), smi[:70])
    print("n_force", n_force, "selected", len(payload) if isinstance(payload, list) else None)
con.close()

log = Path("logs/f2_qed_pen_v3h_meta.log").read_text(errors="replace")
for line in log.splitlines():
    if "Starter force" in line or "force-dock" in line:
        print("LOG", line[:160])
