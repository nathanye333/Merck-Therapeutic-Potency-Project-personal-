#!/usr/bin/env python3
"""Micro QED lifts on the live -11.427 / dock=-13.6 parent.

Need QED >= 0.790 at dock=-13.6 (or dock <= -13.68 at current QED).
"""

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
OUT = ROOT / "scripts/outputs/parent_sar_v3"
PARENT = "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1"

MANUAL = [
    # stereo at the new center
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@H]2N=c3cccc(C)c3=N2)c1",
    # remove peripheral Me (raise QED) while keeping dock hope
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3ccccc3=N2)c1",
    "c1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1",
    # Me -> F / OH / OMe / NH2 on either aryl
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(F)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(O)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(OC)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(N)c3=N2)c1",
    "Fc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1",
    "Oc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1",
    "COc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1",
    "Nc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1",
    # aza on methyl-benzimidazole ring
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3ccnc(C)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cncc(C)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3nccc(C)c3=N2)c1",
    # dual Me positions that hit -13.4
    "Cc1ccc2c(c1)=N[C@@H](c1cc(C)cc(C3=N[C@]4(C=CC5=CN=CNC5=C4)NN=C3)c1)N=2",
    # F-pyrimidinone + deepen (from -11.148 lineage)
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2F)=NC(=O)[C@@H]1F",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(F)=C(C)C4=O)c2)=NC(=O)[C@@H]1F",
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
    parent_mol = Chem.MolFromSmiles(PARENT)
    parent_q = float(QED.qed(parent_mol))
    print("parent_qed", parent_q, "need>=", 0.79)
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
            queue.append({"smiles": iso, "qed": q, "role": "qed_micro_v3"})

    for smarts in (
        "[cH:1]>>[c:1]F",
        "[cH:1]>>[c:1]O",
        "[cH:1]>>[c:1]N",
        "[cH:1]>>[n:1]",
        "[CH3:1]>>[F:1]",  # unlikely; skip if fails
    ):
        try:
            rxn = AllChem.ReactionFromSmarts(smarts)
        except Exception:
            continue
        try:
            prods = rxn.RunReactants((parent_mol,))
        except Exception:
            continue
        for prod_tuple in prods:
            p = prod_tuple[0]
            try:
                Chem.SanitizeMol(p)
                smi = Chem.MolToSmiles(p, isomericSmiles=True)
                q = float(QED.qed(p))
            except Exception:
                continue
            if smi in seen or q < 0.78:
                continue
            if p.GetNumHeavyAtoms() > parent_mol.GetNumHeavyAtoms() + 1:
                continue
            seen.add(smi)
            queue.append({"smiles": smi, "qed": q, "role": "qed_micro_rxn"})

    queue.sort(key=lambda r: (-r["qed"], r["smiles"]))
    # Prefer those already at/above 0.79 QED
    prefer = [r for r in queue if r["qed"] >= 0.79]
    rest = [r for r in queue if r["qed"] < 0.79]
    queue = (prefer + rest)[:48]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "queue.json").write_text(json.dumps(queue, indent=2) + "\n")
    print("wrote", len(queue), "qed>=0.79", sum(1 for r in queue if r["qed"] >= 0.79))
    for r in queue[:15]:
        flag = "*" if r["qed"] >= 0.79 else " "
        print(f"{flag} qed={r['qed']:.4f} {r['smiles'][:65]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
