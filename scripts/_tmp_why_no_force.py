import json
import sqlite3
from pathlib import Path

run = Path("runs/team_f2_qed_pen_v3h2_a568f860b67d")
focus = json.loads(Path("configs/seeds-f2-qed-pen-live-focus.json").read_text())[
    "roles"
]["elite"]
focus_smi = [e["smiles"] for e in focus]

con = sqlite3.connect(f"file:{run / 'state.sqlite'}?mode=ro", uri=True)
# molecules
mols = con.execute("select id, first_round, payload from molecules").fetchall()
print("molecules", len(mols))
for mid, fr, payload in mols:
    p = json.loads(payload)
    smi = p.get("canonical_smiles") or p.get("smiles")
    role = p.get("role")
    if role == "seed" or (smi in focus_smi):
        print("MOL", mid[:12], "round", fr, "role", role, "elig", p.get("eligible"), smi[:60])

# stages mentioning prediction for seeds / selection
stages = con.execute(
    "select round_id, name, status from stages where name like '%selection%' or name like 'prediction:%' or name like '%force%' or name='screening' order by round_id, name"
).fetchall()
print("n_stages_sample", len(stages))
for s in stages[:30]:
    if s[0] == 1 and ("selection" in s[1] or s[1] == "screening"):
        print("ST", s)

# attempts round 1
atts = con.execute(
    "select candidate_id, status, payload from attempts where round_id=1"
).fetchall()
print("attempts_r1", len(atts))
for cid, status, payload in atts[:15]:
    p = json.loads(payload) if payload else {}
    print("ATT", status, cid[:12], (p.get("canonical_smiles") or "")[:50])

# round 1 config seeds
cfg = json.loads(con.execute("select config from rounds where id=1").fetchone()[0])
print("config_seeds_n", len(cfg.get("seeds") or []))
for s in (cfg.get("seeds") or [])[:5]:
    print(" ", s[:70])
con.close()

# log lines around round 1 selection
log = Path("logs/f2_qed_pen_v3h_meta.log").read_text(errors="replace")
for i, line in enumerate(log.splitlines()):
    if "a568f860b67d" in line and "Round 1" in line:
        chunk = log.splitlines()[i : i + 80]
        for c in chunk:
            if any(
                k in c
                for k in (
                    "Selection",
                    "Docking",
                    "Starter",
                    "force",
                    "Scoring",
                    "error",
                    "Error",
                    "completed_with",
                )
            ):
                print("L", c[:160])
        break
