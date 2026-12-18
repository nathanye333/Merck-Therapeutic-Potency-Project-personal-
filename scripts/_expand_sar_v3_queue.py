#!/usr/bin/env python3
"""Append high-priority demethyl/aza/QED variants for the -13.6 parent."""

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
OUT = ROOT / "scripts/outputs/parent_sar_v3/queue.json"

EXTRA = [
    # demethyl benzimidazole (QED~0.80) — critical if dock holds
    "Cc1cccc2c1=N[C@@H](c1cc(C)cc(C3=N[C@]4(C=CC5=CN=CNC5=C4)NN=C3)c1)N=2",
    "Cc1cccc2c1=N[C@H](c1cc(C)cc(C3=N[C@]4(C=CC5=CN=CNC5=C4)NN=C3)c1)N=2",
    # remove both peripheral methyls
    "c1ccc2c(c1)=N[C@@H](c1cccc(C3=N[C@]4(C=CC5=CN=CNC5=C4)NN=C3)c1)N=2",
    "c1ccc2c(c1)=N[C@H](c1cccc(C3=N[C@]4(C=CC5=CN=CNC5=C4)NN=C3)c1)N=2",
    # Me on benzimidazole moved
    "Cc1ccc2c(c1)=N[C@@H](c1cc(C)cc(C3=N[C@]4(C=CC5=CN=CNC5=C4)NN=C3)c1)N=2",
    "Cc1cccc2c1=N[C@@H](c1ccc(C)c(C3=N[C@]4(C=CC5=CN=CNC5=C4)NN=C3)c1)N=2",
    # OH/NH2 demethyl hybrids
    "Oc1cccc2c1=N[C@@H](c1cc(C)cc(C3=N[C@]4(C=CC5=CN=CNC5=C4)NN=C3)c1)N=2",
    "Nc1cccc2c1=N[C@@H](c1cc(C)cc(C3=N[C@]4(C=CC5=CN=CNC5=C4)NN=C3)c1)N=2",
    "Fc1cccc2c1=N[C@@H](c1cc(C)cc(C3=N[C@]4(C=CC5=CN=CNC5=C4)NN=C3)c1)N=2",
    # keep -13.6 scaffold, soft aza
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3ccnc(C)c3=N2)c1",
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cncc(C)c3=N2)c1",
    "Cc1nc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1",
    # F-pyrimidinone deepen combos (qed~0.81)
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(F)C4=O)c2)=NC(=O)[C@@H]1F",
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(F)=C(C)C4=O)c2F)=NC(=O)[C@@H]1F",
    "CC1=NC(NC(=O)c2ncc(F)cc2[C@]34C=CC=C3C(C)=C(C)C4=O)=NC(=O)[C@@H]1F",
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
    queue = json.loads(OUT.read_text(encoding="utf-8")) if OUT.is_file() else []
    seen = {r["smiles"] for r in queue}
    added = 0
    for smi in EXTRA:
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
            queue.append({"smiles": iso, "qed": q, "role": "qed_micro_v3b"})
            added += 1
    queue.sort(key=lambda r: (-r["qed"], r["smiles"]))
    OUT.write_text(json.dumps(queue, indent=2) + "\n")
    print("added", added, "total", len(queue))
    for r in queue[:12]:
        flag = "*" if r["qed"] >= 0.79 else " "
        print(f"{flag} qed={r['qed']:.4f} {r['smiles'][:65]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
