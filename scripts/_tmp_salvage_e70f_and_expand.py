#!/usr/bin/env python3
"""Salvage e70f docks + expand live-focus with best live seeds; build QED-target queue."""

from __future__ import annotations

import json
import math
import shutil
import sqlite3
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED
from rdkit.Chem.EnumerateStereoisomers import (
    EnumerateStereoisomers,
    StereoEnumerationOptions,
)

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT / "configs/seeds-f2-qed-pen-live-focus.json"
MAIN = ROOT / "configs/seeds-f2-qed-pen.json"
RUN = ROOT / "runs/team_f2_qed_pen_v3h2_e70f823c667e/state.sqlite"
OUT = ROOT / "scripts/outputs/molopt_qed_lift_v2"


def inchikey(smi: str) -> str | None:
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return None
    return Chem.MolToInchiKey(mol)


def obj(dock: float, qed: float) -> float:
    return float(dock) + 10.0 * (1.0 - float(qed))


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
    # --- salvage e70f completed docks ---
    e70f: dict[str, dict] = {}
    if RUN.is_file():
        con = sqlite3.connect(f"file:{RUN}?mode=ro", uri=True)
        for cid, status, payload in con.execute(
            "select candidate_id, status, payload from attempts where status='completed'"
        ):
            p = json.loads(payload)
            score = (p.get("measurement") or {}).get("score")
            smi = p.get("canonical_smiles")
            if score is None or not smi:
                continue
            mol = Chem.MolFromSmiles(smi)
            if mol is None:
                continue
            q = float(QED.qed(mol))
            key = Chem.MolToInchiKey(mol)
            o = obj(float(score), q)
            prev = e70f.get(key)
            if prev is None or o < prev["objective"]:
                e70f[key] = {
                    "smiles": Chem.MolToSmiles(mol, isomericSmiles=True),
                    "dock": float(score),
                    "qed": q,
                    "objective": o,
                    "inchikey": key,
                    "source": "e70f823c667e",
                }
        con.close()
    print("e70f unique", len(e70f))
    for rec in sorted(e70f.values(), key=lambda r: r["objective"])[:10]:
        print(
            f"  e70f obj={rec['objective']:.4f} dock={rec['dock']:.3f} "
            f"qed={rec['qed']:.4f} {rec['smiles'][:60]}"
        )

    live = json.loads(LIVE.read_text(encoding="utf-8"))
    main = json.loads(MAIN.read_text(encoding="utf-8"))

    pool: dict[str, dict] = {}
    for src_name, payload in (("live", live), ("main", main)):
        for row in payload["roles"]["elite"]:
            smi = row.get("smiles") or row.get("canonical_smiles")
            if not smi:
                continue
            key = row.get("inchikey") or inchikey(smi)
            if not key:
                continue
            try:
                score = float(row["score"])
            except (TypeError, ValueError, KeyError):
                continue
            q = row.get("qed")
            if q is None:
                mol = Chem.MolFromSmiles(smi)
                q = float(QED.qed(mol)) if mol else None
            dock = row.get("dock_score")
            rec = {
                "smiles": smi,
                "inchikey": key,
                "score": score,
                "qed": float(q) if q is not None else None,
                "dock_score": float(dock) if dock is not None else None,
                "score_is_objective": bool(row.get("score_is_objective")),
                "score_metric": row.get("score_metric") or "f2_qed_pen",
                "score_source": row.get("score_source") or src_name,
                "eligible": True,
            }
            prev = pool.get(key)
            if prev is None or score < prev["score"]:
                pool[key] = rec

    for key, rec in e70f.items():
        if key in pool and pool[key]["score"] <= rec["objective"]:
            continue
        pool[key] = {
            "smiles": rec["smiles"],
            "inchikey": key,
            "score": rec["objective"],
            "qed": rec["qed"],
            "dock_score": rec["dock"],
            "score_is_objective": True,
            "score_metric": "f2_qed_pen",
            "score_source": f"live_run:team_f2_qed_pen_v3h2_{rec['source']}",
            "eligible": True,
        }

    ranked = sorted(pool.values(), key=lambda r: r["score"])
    # Keep a tight live-focus: top live-validated near hits (obj<=-10.7) up to 10
    focus = [r for r in ranked if r["score"] <= -10.7][:10]
    if not any(r["score"] <= -11.107 for r in focus):
        focus = ranked[:10]
    print("focus_n", len(focus), "best", focus[0]["score"] if focus else None)
    for r in focus:
        print(
            f"  focus {r['score']:.4f} dock={r.get('dock_score')} "
            f"qed={r.get('qed')} {r['smiles'][:55]}"
        )

    backup = LIVE.with_suffix(LIVE.suffix + ".bak_e70f_expand")
    shutil.copy2(LIVE, backup)
    live["roles"]["elite"] = focus
    live.setdefault("warnings", []).append(
        f"Expanded live-focus from e70f salvage + main live seeds; n={len(focus)}."
    )
    LIVE.write_text(json.dumps(live, indent=2) + "\n", encoding="utf-8")
    print("wrote", LIVE, "backup", backup)

    # Queue: stereo of promising high-QED MolOpt / near-misses not yet at -11.5
    # Need either dock~-13.1@QED>=0.84 or dock~-12.7@QED>=0.88
    candidates = [
        # high-QED balanced family
        "CC1=C(C)C2=CC=CC2(c2cccc(C(=O)NC3=NC(=O)CC=N3)c2)C1=O",
        "CC1=CC2(c3cccc(C(=O)NC4=NC(=O)CC(F)=N4)c3)CC(F)=CC2C=C1",
        "CC1=CC2(c3cccc(C(=O)NC4=NC(=O)CC(F)=N4)c3)CC(=O)C=CC2C=C1",
        # deep parent demethyl / OMe / F / OH
        "c1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
        "COc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
        "Fc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
        "Oc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc(C2N=c3ccccc3=N2)c1",
        # balanced OMe / OH / NH2 at F site
        "CC1=NC(NC(=O)c2cc(OC)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1",
        "CC1=NC(NC(=O)c2cc(O)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1",
        "CC1=NC(NC(=O)c2cc(N)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1",
        # try Cl instead of F on balanced (may deepen dock)
        "CC1=NC(NC(=O)c2cc(Cl)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)C1",
        # dual F near-hit already known; try CF3
        "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2C(F)(F)F)=NC(=O)C1",
    ]
    known = {r["inchikey"] for r in focus}
    queue = []
    seen = set()
    for smi in candidates:
        for iso in with_stereo(smi):
            key = inchikey(iso)
            if not key or key in known or key in seen:
                continue
            mol = Chem.MolFromSmiles(iso)
            if mol is None:
                continue
            q = float(QED.qed(mol))
            if q < 0.78:
                continue
            seen.add(key)
            queue.append({"smiles": iso, "qed": q, "inchikey": key, "role": "qed_lift_v2"})
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "queue.json").write_text(json.dumps(queue, indent=2) + "\n")
    print("queue", len(queue))
    for row in sorted(queue, key=lambda r: -r["qed"])[:15]:
        print(f"  qed={row['qed']:.3f} {row['smiles'][:65]}")
    hit = any(r["score"] <= -11.5 for r in focus)
    print("already_hit", hit)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
