#!/usr/bin/env python3
"""Tight single-edit SAR around the two live -11.107 parents."""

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
OUT = ROOT / "scripts/outputs/parent_sar_v1"

BAL = "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1"
DEEP = "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1"

# Explicit near-parent edits aimed at +QED or deeper dock
MANUAL = [
    # balanced: move F, add second F positions already tried; try N-aza on phenyl
    "CC1=NC(NC(=O)c2cc(F)nc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1",
    "CC1=NC(NC(=O)c2ncc(F)cc2[C@]34C=CC=C3C(C)=C(C)C4=O)=NC(=O)C1",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)n2)=NC(=O)C1",
    # balanced: replace ring Me with H / Et / F
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C=C(C)C4=O)c2)=NC(=O)C1",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=CC4=O)c2)=NC(=O)C1",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(F)=C(C)C4=O)c2)=NC(=O)C1",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(F)C4=O)c2)=NC(=O)C1",
    # balanced pyrimidinone: drop Me / add F on that ring
    "O=C1CC=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=N1",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1F",
    # deep: Me->F already -10.26; try Me->Cl, CN, CHF2
    "Clc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
    "N#Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
    "FC(F)c1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
    # deep: aza on benzimidazole-like ring
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3cccnc3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3cnccc3=N2)c1",
    # deep: aza on the fused pyrimidine
    "Cc1cc(C2=N[C@]3(C=CC4=CN=NN4C=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=NC=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
]


def with_stereo(smi: str, max_iso: int = 2) -> list[str]:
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


def rxn_variants(parent: str) -> list[str]:
    """Small RDKit reaction enumeration: add F / Me / OMe on aromatic CH."""
    mol = Chem.MolFromSmiles(parent)
    if mol is None:
        return []
    reactions = [
        AllChem.ReactionFromSmarts("[cH:1]>>[c:1]F"),
        AllChem.ReactionFromSmarts("[cH:1]>>[c:1]C"),
        AllChem.ReactionFromSmarts("[cH:1]>>[c:1]OC"),
        AllChem.ReactionFromSmarts("[cH:1]>>[c:1]N"),
        AllChem.ReactionFromSmarts("[cH:1]>>[n:1]"),
    ]
    out = []
    for rxn in reactions:
        try:
            prods = rxn.RunReactants((mol,))
        except Exception:
            continue
        for prod_tuple in prods:
            p = prod_tuple[0]
            try:
                Chem.SanitizeMol(p)
                out.append(Chem.MolToSmiles(p, isomericSmiles=True))
            except Exception:
                continue
    return out


def main() -> int:
    parents = {BAL, DEEP}
    seen = set()
    queue = []
    for smi in [BAL, DEEP, *MANUAL]:
        for iso in with_stereo(smi):
            if iso in seen or iso in parents:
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
            queue.append({"smiles": iso, "qed": q, "role": "parent_sar_manual"})
    for parent in (BAL, DEEP):
        for smi in rxn_variants(parent):
            for iso in with_stereo(smi, max_iso=2):
                if iso in seen or iso in parents:
                    continue
                mol = Chem.MolFromSmiles(iso)
                if mol is None:
                    continue
                try:
                    q = float(QED.qed(mol))
                    # keep near parent size
                    if mol.GetNumHeavyAtoms() > Chem.MolFromSmiles(parent).GetNumHeavyAtoms() + 2:
                        continue
                except Exception:
                    continue
                if q < 0.78:
                    continue
                seen.add(iso)
                queue.append({"smiles": iso, "qed": q, "role": "parent_sar_rxn", "parent": parent})
    # Prefer higher QED first, cap for dock budget
    queue.sort(key=lambda r: (-r["qed"], r["smiles"]))
    queue = queue[:48]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "queue.json").write_text(json.dumps(queue, indent=2) + "\n")
    print("wrote", len(queue), OUT / "queue.json")
    for row in queue[:12]:
        print(f"qed={row['qed']:.3f} {row['role']} {row['smiles'][:65]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
