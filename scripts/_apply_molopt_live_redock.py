#!/usr/bin/env python3
"""Replace MolOpt oracle seed scores with live DOCKSTRING F2 + f2_qed_pen."""

from __future__ import annotations

import argparse
import json
import math
import shutil
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED

ROOT = Path(__file__).resolve().parents[1]


def inchikey(smiles: str) -> str | None:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    return Chem.MolToInchiKey(mol)


def objective(dock: float, qed: float) -> float:
    return float(dock) + 10.0 * (1.0 - float(qed))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--results",
        type=Path,
        default=ROOT / "scripts" / "outputs" / "molopt_live_redock" / "results.jsonl",
    )
    parser.add_argument(
        "--seeds",
        type=Path,
        default=ROOT / "configs" / "seeds-f2-qed-pen.json",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not args.results.is_file():
        raise SystemExit(f"missing results: {args.results}")

    live: dict[str, dict] = {}
    for line in args.results.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("score") is None:
            continue
        key = row.get("inchikey") or inchikey(row["smiles"])
        if not key:
            continue
        qed = row.get("qed")
        if qed is None:
            mol = Chem.MolFromSmiles(row["smiles"])
            qed = float(QED.qed(mol)) if mol is not None else None
        if qed is None or not math.isfinite(float(qed)):
            continue
        dock = float(row["score"])
        obj = objective(dock, float(qed))
        prev = live.get(key)
        if prev is None or obj < prev["objective"]:
            live[key] = {
                "dock": dock,
                "qed": float(qed),
                "objective": obj,
                "smiles": row["smiles"],
                "status": row.get("status"),
            }

    payload = json.loads(args.seeds.read_text(encoding="utf-8"))
    updated = 0
    hit = False
    for row in payload["roles"]["elite"]:
        key = row.get("inchikey")
        if key not in live:
            continue
        rec = live[key]
        row["score"] = rec["objective"]
        row["objective_score"] = rec["objective"]
        row["qed"] = rec["qed"]
        row["dock_score"] = rec["dock"]
        row["score_is_objective"] = True
        row["score_metric"] = "f2_qed_pen"
        row["score_source"] = "live_dockstring_redock:scripts/outputs/molopt_live_redock"
        updated += 1
        if rec["objective"] <= -11.5:
            hit = True
        print(
            f"{rec['objective']:.6f} dock={rec['dock']:.3f} qed={rec['qed']:.4f} "
            f"(was molopt) {rec['smiles'][:70]}"
        )

    print(f"updated={updated} hit_neg11_5={hit}")
    if args.dry_run or updated == 0:
        return 0

    backup = args.seeds.with_suffix(args.seeds.suffix + ".bak_live_redock")
    shutil.copy2(args.seeds, backup)
    payload.setdefault("warnings", []).append(
        f"Replaced {updated} MolOpt oracle scores with live DOCKSTRING redocks."
    )
    args.seeds.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"wrote={args.seeds} backup={backup}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
