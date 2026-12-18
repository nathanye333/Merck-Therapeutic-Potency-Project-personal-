import json
from pathlib import Path

from workflow_controller.adapters import RDKitChemistry

# Match campaign limits from config if present
cfg = json.loads(
    Path(
        "configs/meta_trials/team_f2_qed_pen_v3h2_meta_interrupt_trial_t03_5468d625_7006bb7d_from_interrupt_trial_t03_5468d625_restart_b5610d5f.json"
    ).read_text()
)
limits = (cfg.get("limits") or cfg.get("chemistry") or {})
print("config limits keys", limits)
# typical defaults
chem = RDKitChemistry()
print("default limits", chem.limits)
focus = json.loads(Path("configs/seeds-f2-qed-pen-live-focus.json").read_text())[
    "roles"
]["elite"]
for e in focus:
    row = chem.screen(e["smiles"])
    print(
        "elig",
        row["eligible"],
        "reasons",
        row.get("reasons") or row.get("rejection_reasons"),
        "props",
        {k: row.get("properties", {}).get(k) for k in ("MolWt", "HeavyAtomCount", "NumRotatableBonds")},
        e["smiles"][:55],
    )

import sqlite3

run = Path("runs/team_f2_qed_pen_v3h2_a568f860b67d")
con = sqlite3.connect(f"file:{run / 'state.sqlite'}?mode=ro", uri=True)
for mid, payload in con.execute("select id, payload from molecules").fetchall():
    p = json.loads(payload)
    if p.get("role") == "seed":
        print("STORED", json.dumps({
            k: p.get(k)
            for k in (
                "eligible",
                "reasons",
                "rejection_reasons",
                "properties",
                "canonical_smiles",
                "errors",
            )
        }, indent=2)[:1200])
        break
con.close()
