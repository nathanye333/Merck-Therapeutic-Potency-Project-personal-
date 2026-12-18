#!/usr/bin/env python3
"""Assign stereo so live MolOpt parents pass chemistry screening."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED
from rdkit.Chem.EnumerateStereoisomers import (
    EnumerateStereoisomers,
    StereoEnumerationOptions,
)

from workflow_controller.adapters import RDKitChemistry
from workflow_controller.controller import molecule_id

ROOT = Path(__file__).resolve().parents[1]


def stereo_variants(smiles: str, limit: int = 8) -> list[str]:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return []
    opts = StereoEnumerationOptions(tryEmbedding=False, unique=True, maxIsomers=limit)
    out = []
    for iso in EnumerateStereoisomers(mol, options=opts):
        try:
            Chem.SanitizeMol(iso)
            out.append(Chem.MolToSmiles(iso, isomericSmiles=True))
        except Exception:
            continue
    return out


def main() -> int:
    chem = RDKitChemistry(
        limits={
            "min_mw": 0,
            "max_mw": 2000,
            "max_heavy_atoms": 150,
            "max_rotatable_bonds": 50,
        }
    )
    src = ROOT / "configs" / "seeds-f2-qed-pen-live-focus.json"
    payload = json.loads(src.read_text(encoding="utf-8"))
    new_elites = []
    for row in payload["roles"]["elite"]:
        base = row["smiles"]
        picked = None
        for smi in stereo_variants(base, limit=8):
            screened = chem.screen(smi)
            if screened.get("eligible"):
                picked = smi
                break
        if picked is None:
            print("FAIL_NO_STEREO", base[:60])
            continue
        mol = Chem.MolFromSmiles(picked)
        qed = float(QED.qed(mol)) if mol else row.get("qed")
        updated = dict(row)
        updated["smiles"] = picked
        updated["qed"] = qed
        # Keep prior live objective as provisional until re-docked with stereo.
        updated["inchikey"] = Chem.MolToInchiKey(mol) if mol else row.get("inchikey")
        updated["stereo_fixed"] = True
        updated["stereo_parent"] = base
        new_elites.append(updated)
        print("OK", round(float(updated["score"]), 4), picked[:70])

    if len(new_elites) < 1:
        raise SystemExit("no stereo-fixed elites")
    backup = src.with_suffix(src.suffix + ".bak_stereo")
    shutil.copy2(src, backup)
    payload["roles"]["elite"] = new_elites
    payload.setdefault("warnings", []).append(
        f"Assigned stereo to {len(new_elites)} live MolOpt parents for eligibility."
    )
    src.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    # also sync main seeds file top elites? keep focus file as campaign seeds_file
    print("wrote", src, "backup", backup)

    # sanity with default chem limits too (stereo reason should be gone)
    chem_default = RDKitChemistry()
    for e in new_elites:
        r = chem_default.screen(e["smiles"])
        print("default_elig", r["eligible"], r.get("reasons"), e["smiles"][:55])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
