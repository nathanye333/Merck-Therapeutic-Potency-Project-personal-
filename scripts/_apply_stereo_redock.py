#!/usr/bin/env python3
import json
import shutil
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED

ROOT = Path(__file__).resolve().parents[1]
results_path = ROOT / "scripts/outputs/molopt_stereo_redock/results.jsonl"
rows = [json.loads(l) for l in results_path.read_text().splitlines() if l.strip()]
live: dict[str, dict] = {}
for r in rows:
    if r.get("score") is None:
        continue
    m = Chem.MolFromSmiles(r["smiles"])
    if m is None:
        continue
    key = Chem.MolToInchiKey(m)
    q = r.get("qed")
    if q is None:
        q = float(QED.qed(m))
    dock = float(r["score"])
    obj = dock + 10 * (1 - float(q))
    prev = live.get(key)
    if prev is None or obj < prev["objective"]:
        live[key] = {
            "dock": dock,
            "qed": float(q),
            "objective": obj,
            "smiles": r["smiles"],
            "status": r.get("status"),
        }

print("scored", len(live))
for rec in sorted(live.values(), key=lambda x: x["objective"]):
    print(
        f"obj={rec['objective']:.4f} dock={rec['dock']:.3f} qed={rec['qed']:.4f} "
        f"{rec['status']} {rec['smiles'][:65]}"
    )
hit = any(r["objective"] <= -11.5 for r in live.values())
best = min((r["objective"] for r in live.values()), default=None)
print("hit_neg11_5", hit, "best", best)

seeds_path = ROOT / "configs/seeds-f2-qed-pen-live-focus.json"
payload = json.loads(seeds_path.read_text(encoding="utf-8"))
updated = 0
for row in payload["roles"]["elite"]:
    m = Chem.MolFromSmiles(row["smiles"])
    if m is None:
        continue
    key = Chem.MolToInchiKey(m)
    if key not in live:
        continue
    rec = live[key]
    row["score"] = rec["objective"]
    row["objective_score"] = rec["objective"]
    row["qed"] = rec["qed"]
    row["dock_score"] = rec["dock"]
    row["score_is_objective"] = True
    row["score_metric"] = "f2_qed_pen"
    row["score_source"] = (
        "live_dockstring_stereo_redock:scripts/outputs/molopt_stereo_redock"
    )
    updated += 1

backup = seeds_path.with_suffix(seeds_path.suffix + ".bak_stereo_scores")
shutil.copy2(seeds_path, backup)
payload.setdefault("warnings", []).append(
    f"Updated {updated} stereo-fixed elites with live redock scores."
)
seeds_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
print("updated_seeds", updated, "backup", backup)
