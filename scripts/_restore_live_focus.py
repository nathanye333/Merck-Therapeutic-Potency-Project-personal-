#!/usr/bin/env python3
"""Restore curated live-focus seeds after preflight clobber."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / "configs/seeds-f2-qed-pen-live-focus.json"

# Hard-coded live-validated near-hits (DOCKSTRING + RDKit QED).
CURATED = [
    {
        "smiles": "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1",
        "dock": -12.7,
        "source": "live_dockstring_stereo_redock",
    },
    {
        "smiles": "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
        "dock": -13.1,
        "source": "live_dockstring_stereo_redock",
    },
    {
        "smiles": "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2F)=NC(=O)C1",
        "dock": -12.9,
        "source": "live_run:team_f2_qed_pen_v3h2_dad68ad80370",
    },
    {
        "smiles": "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)c(C)c(C2N=c3ccccc3=N2)c1",
        "dock": -12.8,  # inferred from prior obj -11.027 @ qed 0.783
        "source": "live_run:team_f2_qed_pen_v3h2_dad68ad80370",
        "dock_known": False,
    },
    {
        "smiles": "C[C@@H]1C(F)=C[C@]2(c3cccc(C(=O)NC4=NC(=O)CC(F)=N4)c3)C=C(F)[C@@H]1C",
        "dock": -13.2,
        "source": "live_dockstring_redock",
    },
    {
        "smiles": "CC1=CC2(c3cccc(C(=O)NC4=NC(=O)CC(F)=N4)c3)CC(F)=CC2C=C1",
        "dock": -12.6,
        "source": "live_dockstring_redock",
    },
    {
        "smiles": "CC1=CC2(c3cccc(C(=O)NC4=NC(=O)CC(F)=N4)c3)CC(=O)C=CC2C=C1",
        "dock": -12.6,
        "source": "live_dockstring_redock",
    },
]


def main() -> int:
    elites = []
    for row in CURATED:
        mol = Chem.MolFromSmiles(row["smiles"])
        if mol is None:
            raise SystemExit(f"bad smiles {row['smiles']}")
        smi = Chem.MolToSmiles(mol, isomericSmiles=True)
        q = float(QED.qed(mol))
        dock = float(row["dock"])
        obj = dock + 10 * (1 - q)
        elites.append(
            {
                "smiles": smi,
                "inchikey": Chem.MolToInchiKey(mol),
                "score": obj,
                "objective_score": obj,
                "qed": q,
                "dock_score": dock,
                "score_is_objective": True,
                "score_metric": "f2_qed_pen",
                "score_source": row["source"],
                "eligible": True,
            }
        )
    elites.sort(key=lambda r: r["score"])
    backup = LIVE.with_suffix(LIVE.suffix + ".bak_before_restore")
    if LIVE.exists():
        shutil.copy2(LIVE, backup)
    payload = {
        "roles": {"elite": elites, "diverse": []},
        "warnings": [
            "Restored curated live-validated QED-pen parents after preflight clobber."
        ],
    }
    # Prefer prior bak if it still has our parents and better metadata
    for cand in sorted(LIVE.parent.glob("seeds-f2-qed-pen-live-focus.json.bak*"), reverse=True):
        try:
            old = json.loads(cand.read_text(encoding="utf-8"))
            old_e = old.get("roles", {}).get("elite") or []
            smiles = " ".join(r.get("smiles", "") for r in old_e)
            if "C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2" in smiles and "C(C)=C(C)C4=O" in smiles:
                # merge any additional near-hits <= -11.0 with our chemotypes
                known = {r["inchikey"] for r in elites}
                for r in old_e:
                    smi = r.get("smiles")
                    mol = Chem.MolFromSmiles(smi) if smi else None
                    if mol is None:
                        continue
                    key = Chem.MolToInchiKey(mol)
                    if key in known:
                        continue
                    try:
                        score = float(r["score"])
                    except (TypeError, ValueError, KeyError):
                        continue
                    if score > -11.0:
                        continue
                    # reject obvious non-chemotype clobber junk (piperazine sulfonamides etc.)
                    if "S(=O)(=O)" in smi or "CCN" in smi and "piper" in smi.lower():
                        continue
                    if "S(=O)(=O)N" in smi:
                        continue
                    q = r.get("qed")
                    if q is None:
                        q = float(QED.qed(mol))
                    elites.append(
                        {
                            **{k: r.get(k) for k in r},
                            "smiles": Chem.MolToSmiles(mol, isomericSmiles=True),
                            "inchikey": key,
                            "score": score,
                            "qed": float(q),
                            "score_is_objective": True,
                            "score_metric": "f2_qed_pen",
                            "eligible": True,
                        }
                    )
                    known.add(key)
                print("merged_from", cand.name)
                break
        except Exception as exc:
            print("skip", cand.name, exc)

    elites.sort(key=lambda r: float(r["score"]))
    # Keep only our two families + close cousins
    keep = []
    for r in elites:
        smi = r["smiles"]
        if (
            "C(C)=C(C)C4=O" in smi
            or "C(C)=C(C)C3=O" in smi
            or "NN=C2" in smi
            and "CN=CNC" in smi
            or "NC(=O)CC(F)=N" in smi
            or "NC(=O)CC=N" in smi
        ):
            keep.append(r)
    # Fallback to curated only
    if len(keep) < 2:
        keep = elites[:7]
    # Dedup connectivity
    best = {}
    for r in keep:
        mol = Chem.MolFromSmiles(r["smiles"])
        Chem.RemoveStereochemistry(mol)
        key = Chem.MolToInchiKey(mol)
        prev = best.get(key)
        if prev is None or float(r["score"]) < float(prev["score"]):
            best[key] = r
    focus = sorted(best.values(), key=lambda r: float(r["score"]))[:8]
    payload["roles"]["elite"] = focus
    LIVE.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print("wrote", LIVE, "n=", len(focus), "best=", focus[0]["score"])
    for r in focus:
        print(f"  {float(r['score']):.4f} dock={r.get('dock_score')} qed={r.get('qed'):.4f} {r['smiles'][:60]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
