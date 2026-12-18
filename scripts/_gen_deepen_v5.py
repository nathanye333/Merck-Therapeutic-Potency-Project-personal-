#!/usr/bin/env python3
"""Grow/halo deepen edits on the -13.6 parent aiming for dock <= -13.7."""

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
OUT = ROOT / "scripts/outputs/parent_sar_v5"
PARENT = "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1"

MANUAL = [
    # Et / iPr / Cl / CF3 / Br at benzimidazole Me site
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(CC)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C(C)C)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(Cl)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(Br)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C(F)(F)F)c3=N2)c1",
    # second Me on benzimidazole ring
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3c(C)cccc3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cc(C)ccc3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3ccc(C)cc3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1C",
    # Me on fused pyrimidine side
    "Cc1cc(C2=N[C@]3(C=CC4=C(C)N=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=C(C)NC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1",
    # F-pyrimidinone deepen (known -13.0 @0.815 → need -13.35 for -11.5)
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2Cl)=NC(=O)[C@@H]1F",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2C)=NC(=O)[C@@H]1F",
    "CC1=NC(NC(=O)c2cc(F)c(Cl)c([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)[C@@H]1F",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)[C@@H]1Cl",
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
    parent = Chem.MolFromSmiles(PARENT)
    seen = {PARENT}
    queue = []
    # reaction grow Me/F/Cl on aromatic CH
    for name, smarts in [
        ("Me", "[cH:1]>>[c:1]C"),
        ("F", "[cH:1]>>[c:1]F"),
        ("Cl", "[cH:1]>>[c:1]Cl"),
        ("Et", "[cH:1]>>[c:1]CC"),
    ]:
        rxn = AllChem.ReactionFromSmarts(smarts)
        for prod in rxn.RunReactants((parent,)):
            p = prod[0]
            try:
                Chem.SanitizeMol(p)
                smi0 = Chem.MolToSmiles(p, isomericSmiles=True)
            except Exception:
                continue
            if p.GetNumHeavyAtoms() > parent.GetNumHeavyAtoms() + 2:
                continue
            for smi in with_stereo(smi0, max_iso=2):
                if smi in seen:
                    continue
                mol = Chem.MolFromSmiles(smi)
                if mol is None:
                    continue
                try:
                    q = float(QED.qed(mol))
                except Exception:
                    continue
                if q < 0.74:
                    continue
                seen.add(smi)
                queue.append({"smiles": smi, "qed": q, "role": f"deepen_{name}"})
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
            if q < 0.74:
                continue
            seen.add(iso)
            queue.append({"smiles": iso, "qed": q, "role": "deepen_manual"})
    queue.sort(key=lambda r: (-r["qed"], r["smiles"]))
    queue = queue[:48]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "queue.json").write_text(json.dumps(queue, indent=2) + "\n")
    print("wrote", len(queue))
    for r in queue[:15]:
        print(f"qed={r['qed']:.4f} {r['role']} {r['smiles'][:65]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
