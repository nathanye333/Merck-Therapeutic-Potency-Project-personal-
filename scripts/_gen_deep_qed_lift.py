#!/usr/bin/env python3
"""QED-lift edits on the live dock=-13.1 parent (need QED>=0.84 for f<=-11.5)."""

from __future__ import annotations

import json
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import AllChem, QED
from rdkit.Chem.EnumerateStereoisomers import (
    EnumerateStereoisomers,
    StereoEnumerationOptions,
)

ROOT = Path(__file__).resolve().parents[1]
DEEP = "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1"
BAL = "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1"

# Manual candidates aimed at +QED with minimal scaffold change
MANUAL = [
    # demethylated deep
    "c1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
    # OH / OMe / NH2 on deep phenyl instead of Me
    "Oc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
    "COc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
    "Nc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
    # balanced: F->H already tried; try F->OH / OMe / NH2
    "CC1=NC(NC(=O)c2cc(O)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1",
    "CC1=NC(NC(=O)c2cc(OC)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1",
    "CC1=NC(NC(=O)c2cc(N)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1",
]


def with_stereo(smi: str) -> list[str]:
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return []
    if not Chem.FindMolChiralCenters(mol, includeUnassigned=True):
        return [Chem.MolToSmiles(mol, isomericSmiles=True)]
    opts = StereoEnumerationOptions(tryEmbedding=False, unique=True, maxIsomers=4)
    out = []
    for iso in EnumerateStereoisomers(mol, options=opts):
        try:
            Chem.SanitizeMol(iso)
            out.append(Chem.MolToSmiles(iso, isomericSmiles=True))
        except Exception:
            continue
    return out or [smi]


def main() -> int:
    parent_qed = {
        DEEP: float(QED.qed(Chem.MolFromSmiles(DEEP))),
        BAL: float(QED.qed(Chem.MolFromSmiles(BAL))),
    }
    queue = []
    seen = set()
    for smi in [DEEP, BAL, *MANUAL]:
        for iso in with_stereo(smi):
            if iso in seen:
                continue
            mol = Chem.MolFromSmiles(iso)
            if mol is None:
                continue
            try:
                Chem.SanitizeMol(mol)
                q = float(QED.qed(mol))
            except Exception:
                continue
            if q < 0.78:
                continue
            seen.add(iso)
            queue.append({"smiles": iso, "qed": q, "role": "qed_lift_v2"})
    out = ROOT / "scripts/outputs/molopt_qed_lift_v2"
    out.mkdir(parents=True, exist_ok=True)
    (out / "queue.json").write_text(json.dumps(queue, indent=2) + "\n")
    print("parent_qed", parent_qed)
    print("wrote", len(queue))
    for row in sorted(queue, key=lambda r: -r["qed"])[:12]:
        print(f"qed={row['qed']:.3f} {row['smiles'][:70]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
