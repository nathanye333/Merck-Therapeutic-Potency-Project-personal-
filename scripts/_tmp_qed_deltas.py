#!/usr/bin/env python3
from rdkit import Chem
from rdkit.Chem import AllChem, QED

PARENT = "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1"
parent = Chem.MolFromSmiles(PARENT)
pq = float(QED.qed(parent))
print("parent", pq)
rows = []
for name, smarts in [
    ("aza", "[cH:1]>>[n:1]"),
    ("F", "[cH:1]>>[c:1]F"),
    ("OH", "[cH:1]>>[c:1]O"),
    ("NH2", "[cH:1]>>[c:1]N"),
    ("OMe", "[cH:1]>>[c:1]OC"),
    ("demethyl", "[c:1][CH3]>>[cH:1]"),
]:
    rxn = AllChem.ReactionFromSmarts(smarts)
    try:
        prods = rxn.RunReactants((parent,))
    except Exception as exc:
        print("fail", name, exc)
        continue
    for prod in prods:
        p = prod[0]
        try:
            Chem.SanitizeMol(p)
            smi = Chem.MolToSmiles(p, isomericSmiles=True)
            q = float(QED.qed(p))
        except Exception:
            continue
        rows.append((q - pq, q, name, smi))
rows.sort(reverse=True)
print("n", len(rows))
for r in rows[:30]:
    print(f"d={r[0]:+.4f} qed={r[1]:.4f} {r[2]} {r[3][:70]}")
