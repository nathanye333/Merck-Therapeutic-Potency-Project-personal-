#!/usr/bin/env python3
"""Follow-up SAR around the new -11.148 F-pyrimidinone parent."""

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
OUT = ROOT / "scripts/outputs/parent_sar_v2"
PARENT = "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)[C@@H]1F"

MANUAL = [
    # other stereo at the new F center
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)[C@H]1F",
    # dual: keep ring-F and add ortho-F on phenyl (known helper)
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2F)=NC(=O)[C@@H]1F",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2F)=NC(=O)[C@H]1F",
    # Cl / Me / OH / OMe at the new stereocenter instead of F
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)[C@@H]1Cl",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)[C@@H]1C",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)[C@@H]1O",
    # F on both ring carbons of pyrimidinone
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1(F)F",
    # aza + F-pyrimidinone
    "CC1=NC(NC(=O)c2ncc(F)cc2[C@]34C=CC=C3C(C)=C(C)C4=O)=NC(=O)[C@@H]1F",
    "CC1=NC(NC(=O)c2cc(F)nc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)[C@@H]1F",
    # deepen bridge: F on enone Me positions with ring-F
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(F)=C(C)C4=O)c2)=NC(=O)[C@@H]1F",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(F)C4=O)c2)=NC(=O)[C@@H]1F",
    # deep parent + F somewhere polar for QED
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1F",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)c(O)c(C2N=c3ccccc3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)c(N)c(C2N=c3ccccc3=N2)c1",
]


def with_stereo(smi: str, max_iso: int = 4) -> list[str]:
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return []
    if not Chem.FindMolChiralCenters(mol, includeUnassigned=True):
        return [Chem.MolToSmiles(mol, isomericSmiles=True)]
    opts = StereoEnumerationOptions(tryEmbedding=False, unique=True, maxIsomers=max_iso)
    out = []
    for iso in EnumerateStereoisomers(mol, options=opts):
        try:
            Chem.SanitizeMol(iso)
            out.append(Chem.MolToSmiles(iso, isomericSmiles=True))
        except Exception:
            continue
    return out or [smi]


def main() -> int:
    seen = {PARENT}
    queue = []
    for smi in MANUAL:
        for iso in with_stereo(smi):
            if iso in seen:
                continue
            mol = Chem.MolFromSmiles(iso)
            if mol is None:
                continue
            try:
                q = float(QED.qed(mol))
            except Exception:
                continue
            if q < 0.78:
                continue
            seen.add(iso)
            queue.append({"smiles": iso, "qed": q, "role": "parent_sar_v2"})
    # aromatic F/Me adds on new parent
    mol = Chem.MolFromSmiles(PARENT)
    for smarts in ("[cH:1]>>[c:1]F", "[cH:1]>>[c:1]C", "[cH:1]>>[c:1]OC"):
        rxn = AllChem.ReactionFromSmarts(smarts)
        for prod_tuple in rxn.RunReactants((mol,)):
            p = prod_tuple[0]
            try:
                Chem.SanitizeMol(p)
                smi = Chem.MolToSmiles(p, isomericSmiles=True)
            except Exception:
                continue
            if smi in seen:
                continue
            q = float(QED.qed(p))
            if q < 0.78 or p.GetNumHeavyAtoms() > mol.GetNumHeavyAtoms() + 2:
                continue
            seen.add(smi)
            queue.append({"smiles": smi, "qed": q, "role": "parent_sar_v2_rxn"})
    queue.sort(key=lambda r: (-r["qed"], r["smiles"]))
    queue = queue[:40]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "queue.json").write_text(json.dumps(queue, indent=2) + "\n")
    print("wrote", len(queue))
    for r in queue[:12]:
        print(f"qed={r['qed']:.3f} {r['smiles'][:65]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
