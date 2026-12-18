#!/usr/bin/env python3
"""Inject high-value SAR near-hits into seeds-f2-qed-pen.json elites (objective scores)."""
from __future__ import annotations

import json
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED

ROOT = Path(__file__).resolve().parents[1]
SEEDS = ROOT / "configs" / "seeds-f2-qed-pen.json"

# Live-docked near-hits from qed_first_sar (still above soft target, useful parents)
NEAR = [
    {
        "smiles": "Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCCC3)[C@H]21",
        "score": -10.373,
        "qed": 0.737,
        "source": "sar_blend_cyclopentyl",
    },
    {
        "smiles": "Cc1cccc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCC3)[C@H]21",
        "score": -10.277,
        "qed": 0.788,
        "source": "sar_blend_dropBzF_cyclobutyl",
    },
]


def inchikey(smi: str) -> str | None:
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return None
    try:
        return Chem.MolToInchiKey(mol)
    except Exception:
        return None


def main() -> int:
    data = json.loads(SEEDS.read_text(encoding="utf-8"))
    elites = data["roles"]["elite"]
    by_ik = {}
    for e in elites:
        ik = e.get("inchikey") or inchikey(e["smiles"])
        if ik:
            by_ik[ik] = e
    added = 0
    for n in NEAR:
        cs = Chem.MolToSmiles(Chem.MolFromSmiles(n["smiles"]))
        ik = inchikey(cs)
        assert ik
        qed = float(QED.qed(Chem.MolFromSmiles(cs)))
        entry = {
            "smiles": cs,
            "inchikey": ik,
            "score": float(n["score"]),
            "score_source": n["source"],
            "score_metric": "f2_qed_pen",
            "score_is_objective": True,
            "role": "elite",
            "top_fraction": None,
            "objective_score": float(n["score"]),
            "qed": round(qed, 4),
        }
        if ik in by_ik:
            old = by_ik[ik]
            if float(old.get("score", 0)) > float(n["score"]):
                by_ik[ik] = {**old, **entry}
                added += 1
        else:
            by_ik[ik] = entry
            added += 1
    # keep objective elites sorted, then non-objective
    obj = sorted(
        [e for e in by_ik.values() if e.get("score_is_objective")],
        key=lambda e: float(e["score"]),
    )
    other = [e for e in by_ik.values() if not e.get("score_is_objective")]
    data["roles"]["elite"] = obj + other
    bak = SEEDS.with_suffix(".json.bak_inject")
    bak.write_text(SEEDS.read_text(encoding="utf-8"), encoding="utf-8")
    SEEDS.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {SEEDS} elites={len(data['roles']['elite'])} touched={added}")
    print("best", obj[0]["score"], obj[0].get("qed"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
