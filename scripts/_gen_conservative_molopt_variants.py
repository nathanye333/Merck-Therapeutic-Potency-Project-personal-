#!/usr/bin/env python3
"""Conservative halo/aza/me variants of live MolOpt parents for offline dock."""

from __future__ import annotations

import json
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import AllChem, QED

ROOT = Path(__file__).resolve().parents[1]
PARENTS = [
    "CC1=NC(NC(=O)c2cc(F)cc(C34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1",
    "Cc1cc(C2=NC3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
    "CC1=CC2(c3cccc(C(=O)NC4=NC(=O)CC(F)=N4)c3)CC(F)=CC2C=C1",
]

# SMARTS-ish reactions via ReplaceSubstructs patterns
RXNS = [
    AllChem.ReactionFromSmarts("[cH:1]>>[c:1]F"),
    AllChem.ReactionFromSmarts("[cH:1]>>[c:1]Cl"),
    AllChem.ReactionFromSmarts("[cH:1]>>[c:1]C"),
    AllChem.ReactionFromSmarts("[c:1]F>>[c:1]Cl"),
    AllChem.ReactionFromSmarts("[c:1]Cl>>[c:1]F"),
    AllChem.ReactionFromSmarts("[nH:1]>>[o:1]"),  # rare; filtered by QED/validity
]


def variants(smiles: str, limit: int = 12) -> list[str]:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return []
    out = []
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
                except Exception:
                    continue
                if smi in seen:
                    continue
                seen.add(smi)
                qed = float(QED.qed(prod))
                if qed < 0.75:
                    continue
                out.append(smi)
                if len(out) >= limit:
                    return out
    return out


def main() -> int:
    queue = []
    for parent in PARENTS:
        queue.append({"smiles": parent, "role": "parent", "parent": parent})
        for smi in variants(parent, limit=10):
            queue.append({"smiles": smi, "role": "variant", "parent": parent})
    # dedupe
    seen = set()
    dedup = []
    for row in queue:
        if row["smiles"] in seen:
            continue
        seen.add(row["smiles"])
        dedup.append(row)
    out = ROOT / "scripts" / "outputs" / "molopt_conservative_variants"
    out.mkdir(parents=True, exist_ok=True)
    (out / "queue.json").write_text(json.dumps(dedup, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {len(dedup)} to {out / 'queue.json'}")
    for row in dedup[:15]:
        print(row["role"], row["smiles"][:70])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
