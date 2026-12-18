import json
import sqlite3
from pathlib import Path

from rdkit import Chem

run = Path("runs/team_f2_qed_pen_v3h2_dad68ad80370")
focus = []
for e in json.loads(Path("configs/seeds-f2-qed-pen-live-focus.json").read_text())[
    "roles"
]["elite"]:
    m = Chem.MolFromSmiles(e["smiles"])
    focus.append(Chem.MolToSmiles(m, isomericSmiles=True) if m else e["smiles"])

rep = run / "round_001" / "selection_report.json"
if rep.exists():
    data = json.loads(rep.read_text())
    print("selection_report keys", sorted(data)[:30])
    print("counts", data.get("counts"))
else:
    print("no selection_report yet")

con = sqlite3.connect(f"file:{run / 'state.sqlite'}?mode=ro", uri=True)
# seed elig
for mid, payload in con.execute("select id, payload from molecules").fetchall():
    p = json.loads(payload)
    if p.get("role") == "seed":
        print(
            "SEED",
            p.get("eligible"),
            p.get("reasons"),
            (p.get("canonical_smiles") or "")[:65],
        )

# selection stage payload?
sel = con.execute(
    "select payload from stages where round_id=1 and name='selection' and status='completed'"
).fetchone()
if sel:
    payload = json.loads(sel[0])
    print("selection payload type", type(payload), "len", len(payload) if isinstance(payload, list) else payload)
    if isinstance(payload, list):
        hits = 0
        for item in payload:
            smi = item.get("canonical_smiles") or item.get("smiles")
            force = item.get("force_starter_dock")
            if force or (smi in focus):
                hits += 1
                print("SEL", force, smi[:65] if smi else None)
        print("focus_or_force_in_selection", hits, "total", len(payload))
con.close()

log = Path("logs/f2_qed_pen_v3h_meta.log").read_text(errors="replace")
for line in log.splitlines():
    if "Starter" in line or "force-dock" in line or "force_starter" in line:
        print("LOG", line[:180])
