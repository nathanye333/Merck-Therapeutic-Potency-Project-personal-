#!/usr/bin/env python3
"""Compute QED for all top molecules in seeds.json (elite + diverse roles).

Example:
  python scripts/qed_top_seeds.py
  python scripts/qed_top_seeds.py --seeds-file configs/seeds.json
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from rdkit import Chem
from rdkit.Chem import QED

_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_SEEDS = _ROOT / "configs" / "seeds.json"


def _iter_molecules(seeds: dict[str, Any]) -> list[dict[str, Any]]:
    roles = seeds.get("roles") or {}
    molecules: list[dict[str, Any]] = []
    for role_name in ("elite", "diverse"):
        for mol in roles.get(role_name) or []:
            molecules.append(mol)
    return molecules


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run QED on all top molecules in seeds.json.",
    )
    parser.add_argument(
        "--seeds-file",
        type=Path,
        default=_DEFAULT_SEEDS,
        help="Path to seeds.json (default: configs/seeds.json)",
    )
    args = parser.parse_args()

    seeds = json.loads(args.seeds_file.read_text(encoding="utf-8"))
    selected = _iter_molecules(seeds)
    selected.sort(
        key=lambda m: float(m["score"]) if isinstance(m.get("score"), (int, float)) else 0.0,
    )

    if not selected:
        print("No molecules found in seeds file")
        return 0

    print(f"{'role':8} {'inchikey':40} {'score':>7} {'qed':>7}  smiles")
    print("-" * 110)
    for mol in selected:
        smiles = mol["smiles"]
        role = mol.get("role", "?")
        score = mol.get("score")
        score_str = f"{float(score):7.2f}" if isinstance(score, (int, float)) else f"{'?':>7}"
        rdkit_mol = Chem.MolFromSmiles(smiles)
        if rdkit_mol is None:
            print(f"{role:8} {mol.get('inchikey', '?'):40} {score_str} {'invalid':>7}  {smiles}")
            continue
        qed = float(QED.qed(rdkit_mol))
        print(f"{role:8} {mol.get('inchikey', '?'):40} {score_str} {qed:7.4f}  {smiles}")

    print(f"\n{len(selected)} molecule(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
