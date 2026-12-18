#!/usr/bin/env python3
"""QED-lift edits on the live dock~-13.1 parent (need QED~0.84 for f~-11.5)."""

from __future__ import annotations

import json
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import AllChem, QED

ROOT = Path(__file__).resolve().parents[1]
# live dock -13.1 / qed 0.8007 / f -11.107
DEEP = "Cc1cc(C2=NC3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1"
# live dock -12.7 / qed 0.8407 / f -11.107
BALANCED = "CC1=NC(NC(=O)c2cc(F)cc(C34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1"

RXNS = [
    # remove aromatic F
    AllChem.ReactionFromSmarts("[c:1][F]>>[cH:1]"),
    # F -> OH / OMe / NH2 (polar QED-friendly)
    AllChem.ReactionFromSmarts("[c:1][F]>>[c:1]O"),
    AllChem.ReactionFromSmarts("[c:1][F]>>[c:1]OC"),
    AllChem.ReactionFromSmarts("[c:1][F]>>[c:1]N"),
    # Me -> H (sometimes helps QED)
    AllChem.ReactionFromSmarts("[c:1][CH3]>>[cH:1]"),
    # add amide-ish polarity on phenyl CH
    AllChem.ReactionFromSmarts("[cH:1]>>[c:1]N"),
    AllChem.ReactionFromSmarts("[cH:1]>>[c:1]O"),
]


def expand(smiles: str, limit: int = 20) -> list[dict]:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return []
    base_qed = float(QED.qed(mol))
    out = [{"smiles": smiles, "role": "parent", "parent": smiles, "qed": base_qed}]
    seen = {Chem.MolToSmiles(mol)}
    for rxn in RXNS:
        try:
            prods = rxn.RunReactants((mol,))
        except Exception:
            continue
        for prod_tuple in prods:
            for prod in prod_tuple:
                try:
                    Chem.SanitizeMol(prod)
                    smi = Chem.MolToSmiles(prod)
                    q = float(QED.qed(prod))
                except Exception:
                    continue
                if smi in seen or q < 0.78:
                    continue
                # Prefer QED lifts vs parent
                if q + 1e-6 < base_qed and q < 0.82:
                    continue
                seen.add(smi)
                out.append(
                    {
                        "smiles": smi,
                        "role": "qed_lift",
                        "parent": smiles,
                        "qed": q,
                        "delta_qed": q - base_qed,
                    }
                )
                if len(out) >= limit + 1:
                    return out
    return out


def main() -> int:
    queue = []
    for parent in (DEEP, BALANCED):
        queue.extend(expand(parent, limit=16))
    seen = set()
    dedup = []
    for row in sorted(queue, key=lambda r: (-float(r.get("qed", 0)), r["smiles"])):
        if row["smiles"] in seen:
            continue
        seen.add(row["smiles"])
        dedup.append(row)
    out = ROOT / "scripts" / "outputs" / "molopt_qed_lift"
    out.mkdir(parents=True, exist_ok=True)
    (out / "queue.json").write_text(json.dumps(dedup, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(dedup)}")
    for row in dedup[:12]:
        print(
            f"{row['role']:8} qed={row.get('qed', 0):.3f} "
            f"d={row.get('delta_qed', 0):+.3f} {row['smiles'][:65]}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
