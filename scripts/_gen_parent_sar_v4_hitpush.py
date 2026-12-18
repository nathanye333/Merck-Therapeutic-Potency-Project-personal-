#!/usr/bin/env python3
"""Hit-push around dock=-13.6 / f=-11.427 parent.

Target: QED>=0.79 at dock<=-13.5, or dock<=-13.7 at QED~0.783.
"""

from __future__ import annotations

import json
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED
from rdkit.Chem.EnumerateStereoisomers import (
    EnumerateStereoisomers,
    StereoEnumerationOptions,
)

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "scripts/outputs/parent_sar_v4"

# saturated hit parent
SAT = "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1"
# aromatic analog (Me on benzimidazole) — may keep potency with higher QED
AROM = "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3cccc(C)c3=N2)c1"

MANUAL = [
    AROM,
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccc(C)cc3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3cc(C)ccc3=N2)c1",
    # F instead of Me on benzimidazole (aromatic)
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3cccc(F)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccc(F)cc3=N2)c1",
    # OH/NH2 aromatic
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3cccc(O)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3cccc(N)c3=N2)c1",
    # saturated: F instead of Me
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(F)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3ccc(F)cc3=N2)c1",
    "Fc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1",
    # saturated: Et instead of Me (may deepen)
    "CCc1cccc2c1=N[C@@H](c1cc(C)cc(C3=N[C@]4(C=CC5=CN=CNC5=C4)NN=C3)c1)N=2",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(CC)c3=N2)c1",
    # dual Me aromatic (known -13.4 sat → try arom)
    "Cc1cc(C)c2c(c1)=NC(c1cc(C)cc(C3=N[C@]4(C=CC5=CN=CNC5=C4)NN=C3)c1)=N2",
    # Cl
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(Cl)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3cccc(Cl)c3=N2)c1",
    # F-pyrimidinone deepen
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(F)=C(C)C4=O)c2F)=NC(=O)[C@@H]1F",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(F)C4=O)c2F)=NC(=O)[C@@H]1F",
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
    for label, smi in (("SAT", SAT), ("AROM", AROM)):
        mol = Chem.MolFromSmiles(smi)
        print(label, "qed", float(QED.qed(mol)), smi)
    seen = {SAT}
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
            queue.append({"smiles": iso, "qed": q, "role": "hitpush_v4"})
    queue.sort(key=lambda r: (-r["qed"], r["smiles"]))
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "queue.json").write_text(json.dumps(queue, indent=2) + "\n")
    print("wrote", len(queue))
    for r in queue[:20]:
        flag = "*" if r["qed"] >= 0.79 else " "
        print(f"{flag} qed={r['qed']:.4f} {r['smiles'][:65]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
