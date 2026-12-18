#!/usr/bin/env python3
from __future__ import annotations

import json
import shutil
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "scripts/outputs/molopt_qed_lift_v2/results.jsonl"
LIVE = ROOT / "configs/seeds-f2-qed-pen-live-focus.json"
MAIN = ROOT / "configs/seeds-f2-qed-pen.json"


def main() -> int:
    rows = []
    for line in RESULTS.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        r = json.loads(line)
        if r.get("score") is None:
            continue
        mol = Chem.MolFromSmiles(r["smiles"])
        if mol is None:
            continue
        q = float(QED.qed(mol))
        dock = float(r["score"])
        obj = dock + 10 * (1 - q)
        rows.append(
            {
                "smiles": Chem.MolToSmiles(mol, isomericSmiles=True),
                "inchikey": Chem.MolToInchiKey(mol),
                "dock": dock,
                "qed": q,
                "objective": obj,
                "status": r.get("status"),
            }
        )
    rows.sort(key=lambda x: x["objective"])
    print("scored", len(rows))
    for r in rows:
        mark = " HIT" if r["objective"] <= -11.5 else ""
        print(
            f"obj={r['objective']:.4f} dock={r['dock']:.3f} qed={r['qed']:.4f} "
            f"{r['status']}{mark} {r['smiles'][:65]}"
        )
    hit = [r for r in rows if r["objective"] <= -11.5]
    print("hit_count", len(hit), "best", rows[0]["objective"] if rows else None)

    # Inject any improvement over current live best into both seed files.
    for seeds_path in (LIVE, MAIN):
        payload = json.loads(seeds_path.read_text(encoding="utf-8"))
        elites = payload["roles"]["elite"]
        by_key = {}
        for row in elites:
            smi = row.get("smiles")
            mol = Chem.MolFromSmiles(smi) if smi else None
            if mol is None:
                continue
            by_key[Chem.MolToInchiKey(mol)] = row
        updated = 0
        inserted = 0
        for rec in rows:
            if rec["objective"] > -10.7:
                continue
            existing = by_key.get(rec["inchikey"])
            if existing is not None:
                try:
                    old = float(existing.get("score"))
                except (TypeError, ValueError):
                    old = 9e9
                if rec["objective"] >= old - 1e-9:
                    continue
                existing.update(
                    {
                        "smiles": rec["smiles"],
                        "score": rec["objective"],
                        "objective_score": rec["objective"],
                        "qed": rec["qed"],
                        "dock_score": rec["dock"],
                        "score_is_objective": True,
                        "score_metric": "f2_qed_pen",
                        "score_source": "live_dockstring_qed_lift_v2",
                        "inchikey": rec["inchikey"],
                        "eligible": True,
                    }
                )
                updated += 1
            else:
                elites.append(
                    {
                        "smiles": rec["smiles"],
                        "inchikey": rec["inchikey"],
                        "score": rec["objective"],
                        "objective_score": rec["objective"],
                        "qed": rec["qed"],
                        "dock_score": rec["dock"],
                        "score_is_objective": True,
                        "score_metric": "f2_qed_pen",
                        "score_source": "live_dockstring_qed_lift_v2",
                        "eligible": True,
                    }
                )
                inserted += 1
        elites.sort(key=lambda r: float(r.get("score", 9e9)))
        if seeds_path == LIVE:
            # keep live-focus compact
            payload["roles"]["elite"] = elites[:10]
        else:
            payload["roles"]["elite"] = elites
        backup = seeds_path.with_suffix(seeds_path.suffix + ".bak_qed_lift_v2")
        shutil.copy2(seeds_path, backup)
        payload.setdefault("warnings", []).append(
            f"qed_lift_v2 inject updated={updated} inserted={inserted}"
        )
        seeds_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        print(seeds_path.name, "updated", updated, "inserted", inserted, "backup", backup.name)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
