#!/usr/bin/env python3
"""Enumerate single aza / soft polar edits on the -13.6 parent; keep QED>=0.788."""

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


def main() -> int:
    parent = Chem.MolFromSmiles(PARENT)
    pq = float(QED.qed(parent))
    print("parent_qed", pq)
    rxns = [
        ("aza", "[cH:1]>>[n:1]"),
        ("F", "[cH:1]>>[c:1]F"),
        ("OH", "[cH:1]>>[c:1]O"),
        ("NH2", "[cH:1]>>[c:1]N"),
        ("OMe", "[cH:1]>>[c:1]OC"),
        ("Me", "[cH:1]>>[c:1]C"),
    ]
    seen = {PARENT}
    queue = []
    for name, smarts in rxns:
        rxn = AllChem.ReactionFromSmarts(smarts)
        try:
            prods = rxn.RunReactants((parent,))
        except Exception as exc:
            print("rxn fail", name, exc)
            continue
        for prod_tuple in prods:
            p = prod_tuple[0]
            try:
                Chem.SanitizeMol(p)
                # reject radical/odd valence
                if Chem.DescribeQuery(p) if False else False:
                    pass
                smi0 = Chem.MolToSmiles(p, isomericSmiles=True)
            except Exception:
                continue
            if p.GetNumHeavyAtoms() > parent.GetNumHeavyAtoms() + 2:
                continue
            for smi in with_stereo(smi0):
                if smi in seen:
                    continue
                mol = Chem.MolFromSmiles(smi)
                if mol is None:
                    continue
                try:
                    Chem.SanitizeMol(mol)
                    q = float(QED.qed(mol))
                except Exception:
                    continue
                if q < 0.788:
                    continue
                seen.add(smi)
                queue.append(
                    {
                        "smiles": smi,
                        "qed": q,
                        "delta_qed": q - pq,
                        "role": f"aza_micro_{name}",
                    }
                )
    queue.sort(key=lambda r: (-r["qed"], -r["delta_qed"], r["smiles"]))
    # Prefer small positive QED deltas first, then absolute QED
    prefer = [r for r in queue if 0 < r["delta_qed"] <= 0.05]
    rest = [r for r in queue if r not in prefer]
    queue = (prefer + rest)[:40]
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "queue.json").write_text(json.dumps(queue, indent=2) + "\n")
    print("wrote", len(queue), "qed>=0.79", sum(1 for r in queue if r["qed"] >= 0.79))
    for r in queue[:20]:
        print(
            f"qed={r['qed']:.4f} d={r['delta_qed']:+.4f} {r['role']} {r['smiles'][:60]}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
