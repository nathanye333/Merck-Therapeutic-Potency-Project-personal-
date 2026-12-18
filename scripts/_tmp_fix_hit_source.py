#!/usr/bin/env python3
import json
from pathlib import Path

hit_smiles_prefix = "CC1=NC=C2C=C[C@@]3(C=C2N1)N=C"
for path in [
    Path("configs/seeds-f2-qed-pen-live-focus.json"),
    Path("configs/seeds-f2-qed-pen.json"),
]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    for row in payload["roles"]["elite"]:
        if str(row.get("smiles", "")).startswith(hit_smiles_prefix):
            row["score_source"] = "live_dockstring_parent_sar_v5"
            print(path.name, "fixed", row["score"])
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

hit = Path("logs/f2_qed_pen_HIT.json")
d = json.loads(hit.read_text(encoding="utf-8"))
d["score_source"] = "live_dockstring_parent_sar_v5"
hit.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
print("hit log fixed")
