#!/usr/bin/env python3
import json
from pathlib import Path

e = json.loads(Path("configs/seeds-f2-qed-pen.json").read_text())["roles"]["elite"]
obj = [x for x in e if x.get("score_is_objective")]
print("n", len(e), "obj", len(obj))
best = min((float(x["score"]) for x in obj), default=None)
print("best_obj", best)
junk = sum(1 for x in e if "S(=O)(=O)" in (x.get("smiles") or ""))
print("junk_sulfonamide", junk)
for x in sorted(obj, key=lambda r: float(r["score"]))[:8]:
    print(f"  {float(x['score']):.4f} {(x.get('smiles') or '')[:55]}")
