#!/usr/bin/env python3
import json
from pathlib import Path

for p in sorted(Path("configs").glob("seeds-f2-qed-pen-live-focus.json*")):
    try:
        e = json.loads(p.read_text(encoding="utf-8"))["roles"]["elite"]
    except Exception as ex:
        print(p.name, "ERR", ex)
        continue
    scores = sorted(
        (float(x.get("score", 9e9)), (x.get("smiles") or "")[:55]) for x in e
    )
    has_deep = any(
        "NN=C2" in (x.get("smiles") or "") and "CN=CNC" in (x.get("smiles") or "")
        for x in e
    )
    has_bal = any("C(C)=C(C)C4=O" in (x.get("smiles") or "") for x in e)
    has_junk = any("S(=O)(=O)" in (x.get("smiles") or "") for x in e)
    print(
        f"{p.name}: n={len(e)} best={scores[0][0] if scores else None} "
        f"deep={has_deep} bal={has_bal} junk={has_junk}"
    )
    for s in scores[:4]:
        print("  ", s)
