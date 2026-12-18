#!/usr/bin/env python3
"""Render documented oversize → shrink → Me-grow HIT lineage for the poster."""

from __future__ import annotations

from pathlib import Path

from rdkit import Chem
from rdkit.Chem import Descriptors, Draw, Lipinski, rdBase

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "scripts" / "outputs" / "grow_shrink_lineage_hq.png"

# Documented path (data/HIT_inlimit_le14.json + tests/test_enum_edits.py):
# oversize −13.7 (MW>500) → strip F → in-limit −13.6 → add Me → HIT (−14.0 @ seed5)
STEPS = [
    {
        "label": "1. Over limit\n(dock −13.7)",
        "smiles": "Cc1ccc(-c2nnc3sc(-c4cc(C5=CC=CC=CC5)cc5cc(F)c(F)c(F)c45)nn23)c(O)c1",
        "score": -13.7,
        "note": "extra F pushes MW over 500",
    },
    {
        "label": "2. Shrink under limit\n(dock −13.6)",
        "smiles": "Cc1ccc(-c2nnc3sc(-c4cc(C5=CC=CC=CC5)cc5cc(F)c(F)cc45)nn23)c(O)c1",
        "score": -13.6,
        "note": "strip one F → MW/HA OK",
    },
    {
        "label": "3. Regrow Me in-limit\n(HIT dock −14.0)",
        "smiles": "Cc1ccc(-c2nnc3sc(-c4cc(C5=CC=CC=CC5)cc5cc(F)c(F)c(C)c45)nn23)c(O)c1",
        "score": -14.0,
        "note": "Me grow keeps limits; better dock",
    },
]

MAX_MW = 500.0
MAX_HA = 36
MAX_ROT = 8


def props(mol: Chem.Mol) -> dict:
    return {
        "mw": Descriptors.MolWt(mol),
        "ha": mol.GetNumHeavyAtoms(),
        "rot": Lipinski.NumRotatableBonds(mol),
    }


def in_limit(p: dict) -> bool:
    return p["mw"] <= MAX_MW and p["ha"] <= MAX_HA and p["rot"] <= MAX_ROT


def main() -> None:
    print("RDKit", rdBase.rdkitVersion)
    mols = []
    legends = []
    for step in STEPS:
        mol = Chem.MolFromSmiles(step["smiles"])
        if mol is None:
            raise SystemExit(f"bad SMILES: {step['smiles']}")
        p = props(mol)
        ok = in_limit(p)
        legends.append(
            f"{step['label']}\n"
            f"MW={p['mw']:.1f}  HA={p['ha']}  "
            f"{'IN' if ok else 'OVER'} limit"
        )
        mols.append(mol)
        print(
            step["label"].replace("\n", " | "),
            f"MW={p['mw']:.2f}",
            f"HA={p['ha']}",
            "IN" if ok else "OVER",
            step["smiles"][:60],
        )

    img = Draw.MolsToGridImage(
        mols,
        molsPerRow=3,
        subImgSize=(420, 360),
        legends=legends,
        useSVG=False,
    )
    OUT.parent.mkdir(parents=True, exist_ok=True)
    img.save(OUT)
    print("wrote", OUT)


if __name__ == "__main__":
    main()
