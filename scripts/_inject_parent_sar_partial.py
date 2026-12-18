#!/usr/bin/env python3
"""Inject any parent_sar_v1 results that beat current live best."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED

ROOT = Path(__file__).resolve().parents[1]
RESULTS_PATHS = [
    ROOT / "scripts/outputs/parent_sar_v1/results.jsonl",
    ROOT / "scripts/outputs/parent_sar_v2/results.jsonl",
    ROOT / "scripts/outputs/parent_sar_v3/results.jsonl",
    ROOT / "scripts/outputs/parent_sar_v3b/results.jsonl",
    ROOT / "scripts/outputs/parent_sar_v4/results.jsonl",
    ROOT / "scripts/outputs/parent_sar_v5/results.jsonl",
]
LIVE = ROOT / "configs/seeds-f2-qed-pen-live-focus.json"
MAIN = ROOT / "configs/seeds-f2-qed-pen.json"


def load_rows():
    best: dict[str, dict] = {}
    for path in RESULTS_PATHS:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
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
            key = Chem.MolToInchiKey(mol)
            rec = {
                "smiles": Chem.MolToSmiles(mol, isomericSmiles=True),
                "inchikey": key,
                "dock": dock,
                "qed": q,
                "objective": obj,
                "source": path.parent.name,
            }
            prev = best.get(key)
            if prev is None or obj < prev["objective"]:
                best[key] = rec
    rows = sorted(best.values(), key=lambda x: x["objective"])
    return rows


def inject(path: Path, rows: list[dict], keep: int | None) -> tuple[float | None, int]:
    payload = json.loads(path.read_text(encoding="utf-8"))
    elites = payload["roles"]["elite"]
    by_key = {}
    for row in elites:
        mol = Chem.MolFromSmiles(row.get("smiles") or "")
        if mol is None:
            continue
        by_key[Chem.MolToInchiKey(mol)] = row
    cur_best = min((float(r["score"]) for r in elites if r.get("score") is not None), default=None)
    changed = 0
    for rec in rows:
        if cur_best is not None and rec["objective"] > cur_best - 1e-6 and rec["objective"] > -11.0:
            # still allow near-hits into main; for live require improvement or <=-11.05
            if path == LIVE and rec["objective"] > -11.05:
                continue
        existing = by_key.get(rec["inchikey"])
        entry = {
            "smiles": rec["smiles"],
            "inchikey": rec["inchikey"],
            "score": rec["objective"],
            "objective_score": rec["objective"],
            "qed": rec["qed"],
            "dock_score": rec["dock"],
            "score_is_objective": True,
            "score_metric": "f2_qed_pen",
            "score_source": "live_dockstring_parent_sar_v1",
            "eligible": True,
        }
        if existing is None:
            elites.append(entry)
            by_key[rec["inchikey"]] = entry
            changed += 1
        else:
            try:
                old = float(existing.get("score"))
            except (TypeError, ValueError):
                old = 9e9
            if rec["objective"] < old - 1e-9:
                existing.update(entry)
                changed += 1
    elites.sort(key=lambda r: float(r.get("score", 9e9)))
    # drop sulfonamide junk if any snuck in
    elites = [r for r in elites if "S(=O)(=O)" not in (r.get("smiles") or "")]
    if keep is not None:
        elites = elites[:keep]
    payload["roles"]["elite"] = elites
    backup = path.with_suffix(path.suffix + ".bak_sar_inject")
    shutil.copy2(path, backup)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    new_best = float(elites[0]["score"]) if elites else None
    print(path.name, "changed", changed, "best", new_best, "backup", backup.name)
    for r in elites[:5]:
        print(f"  {float(r['score']):.4f} {r.get('smiles','')[:60]}")
    return new_best, changed


def main() -> int:
    rows = load_rows()
    print("scored", len(rows), "best", rows[0]["objective"] if rows else None)
    for r in rows[:8]:
        mark = " HIT" if r["objective"] <= -11.5 else ""
        print(
            f"obj={r['objective']:.4f} dock={r['dock']:.3f} qed={r['qed']:.4f}{mark} "
            f"{r['smiles'][:60]}"
        )
    inject(LIVE, rows, keep=8)
    inject(MAIN, rows, keep=None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
