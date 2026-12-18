#!/usr/bin/env python3
"""Select dockstring seeds that minimize f = F2 + 10*(1 - QED).

Elites: best objective, distinct generic Murcko + Tanimoto cap.
Diverse: MaxMin from a wider objective top-fraction.

Example:
  python scripts/select_f2_qed_pen_seeds.py \\
      --out configs/seeds-f2-qed-pen.json --n-elite 10 --n-diverse 8
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path

from rdkit import Chem, DataStructs
from rdkit.Chem import Descriptors, QED, rdMolDescriptors
from rdkit.Chem.Scaffolds import MurckoScaffold

_ROOT = Path(__file__).resolve().parents[1]
_DEFAULT_TSV = _ROOT / "data" / "dockstring-dataset.tsv"


@dataclass
class Cand:
    smiles: str
    inchikey: str
    f2: float
    qed: float
    objective: float
    fp: object
    scaffold: str
    generic_scaffold: str
    mw: float
    heavy_atoms: int
    rotatable_bonds: int


def _parse(smiles: str):
    mol = Chem.MolFromSmiles(smiles)
    if mol is None or mol.GetNumHeavyAtoms() == 0:
        return None
    return mol


def _accept(mol, *, min_mw: float, max_mw: float, max_heavy: int, max_rot: int) -> bool:
    if len(Chem.GetMolFrags(mol)) != 1 or Descriptors.NumRadicalElectrons(mol):
        return False
    allowed = {6, 7, 8, 9, 15, 16, 17, 35, 53}
    if any(a.GetAtomicNum() not in allowed for a in mol.GetAtoms()):
        return False
    mw = Descriptors.MolWt(mol)
    if not (min_mw <= mw <= max_mw):
        return False
    if mol.GetNumHeavyAtoms() > max_heavy:
        return False
    if Descriptors.NumRotatableBonds(mol) > max_rot:
        return False
    return True


def _scaffolds(mol) -> tuple[str, str]:
    try:
        core = MurckoScaffold.GetScaffoldForMol(mol)
        scaf = Chem.MolToSmiles(core) if core is not None else ""
    except Exception:
        scaf = ""
    try:
        gen_mol = MurckoScaffold.MakeScaffoldGeneric(MurckoScaffold.GetScaffoldForMol(mol))
        gen = Chem.MolToSmiles(gen_mol) if gen_mol is not None else ""
    except Exception:
        gen = ""
    return scaf or "", gen or ""


def _fp(mol):
    return rdMolDescriptors.GetMorganFingerprintAsBitVect(mol, 2, nBits=2048)


def _max_sim(fp, fps) -> float:
    if not fps:
        return 0.0
    return float(max(DataStructs.BulkTanimotoSimilarity(fp, fps)))


def load_candidates(
    tsv: Path,
    *,
    target: str,
    min_mw: float,
    max_mw: float,
    max_heavy: int,
    max_rot: int,
    progress_every: int = 25000,
) -> list[Cand]:
    with tsv.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.reader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)
        header = next(reader)
        names = [h.strip() for h in header]
        lowered = [h.lower() for h in names]
        key_i = lowered.index("inchikey") if "inchikey" in lowered else 0
        smi_i = lowered.index("smiles") if "smiles" in lowered else 1
        if target not in names:
            raise SystemExit(f"target {target!r} not in header")
        tgt_i = names.index(target)

        out: list[Cand] = []
        scanned = 0
        for row in reader:
            scanned += 1
            if scanned % progress_every == 0:
                print(f"  scanned {scanned:,} rows; kept {len(out):,}", file=sys.stderr)
            if len(row) <= max(key_i, smi_i, tgt_i):
                continue
            raw = row[tgt_i].strip()
            if not raw:
                continue
            try:
                f2 = float(raw)
            except ValueError:
                continue
            if not math.isfinite(f2):
                continue
            smiles = row[smi_i].strip()
            inchikey = row[key_i].strip()
            if not smiles or not inchikey:
                continue
            mol = _parse(smiles)
            if mol is None or not _accept(
                mol, min_mw=min_mw, max_mw=max_mw, max_heavy=max_heavy, max_rot=max_rot
            ):
                continue
            qed = float(QED.qed(mol))
            objective = f2 + 10.0 * (1.0 - qed)
            scaf, gen = _scaffolds(mol)
            out.append(
                Cand(
                    smiles=Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True),
                    inchikey=inchikey,
                    f2=f2,
                    qed=qed,
                    objective=objective,
                    fp=_fp(mol),
                    scaffold=scaf,
                    generic_scaffold=gen,
                    mw=float(Descriptors.MolWt(mol)),
                    heavy_atoms=int(mol.GetNumHeavyAtoms()),
                    rotatable_bonds=int(Descriptors.NumRotatableBonds(mol)),
                )
            )
    out.sort(key=lambda c: (c.objective, c.f2, c.inchikey))
    return out


def select_elites(pool: list[Cand], n: int, max_sim: float) -> list[Cand]:
    picked: list[Cand] = []
    used_gen: set[str] = set()
    fps: list = []
    for c in pool:
        if len(picked) >= n:
            break
        if c.generic_scaffold and c.generic_scaffold in used_gen:
            continue
        if fps and _max_sim(c.fp, fps) > max_sim:
            continue
        picked.append(c)
        fps.append(c.fp)
        if c.generic_scaffold:
            used_gen.add(c.generic_scaffold)
    return picked


def select_diverse(
    pool: list[Cand],
    n: int,
    *,
    already: list[Cand],
    max_sim: float,
) -> list[Cand]:
    chosen = list(already)
    chosen_fps = [c.fp for c in chosen]
    used_gen = {c.generic_scaffold for c in chosen if c.generic_scaffold}
    used_smi = {c.smiles for c in chosen}

    candidates = [c for c in pool if c.smiles not in used_smi]
    cand_fps = [c.fp for c in candidates]
    nearest = [_max_sim(fp, chosen_fps) for fp in cand_fps]
    available = [True] * len(candidates)
    diverse: list[Cand] = []

    while len(diverse) < n:
        best_i = None
        for i, c in enumerate(candidates):
            if not available[i] or nearest[i] > max_sim:
                continue
            if c.generic_scaffold and c.generic_scaffold in used_gen:
                continue
            if best_i is None or round(nearest[i], 12) < round(nearest[best_i], 12):
                best_i = i
            elif (
                round(nearest[i], 12) == round(nearest[best_i], 12)
                and (c.objective, c.inchikey) < (candidates[best_i].objective, candidates[best_i].inchikey)
            ):
                best_i = i
        if best_i is None:
            break
        picked = candidates[best_i]
        diverse.append(picked)
        available[best_i] = False
        used_smi.add(picked.smiles)
        if picked.generic_scaffold:
            used_gen.add(picked.generic_scaffold)
        sims = DataStructs.BulkTanimotoSimilarity(picked.fp, cand_fps)
        nearest = [max(a, float(b)) for a, b in zip(nearest, sims)]
    return diverse


def _record(c: Cand, role: str, top_fraction: float | None) -> dict:
    return {
        "smiles": c.smiles,
        "inchikey": c.inchikey,
        "score": c.f2,
        "qed": round(c.qed, 4),
        "objective_score": round(c.objective, 4),
        "objective": "F2 + 10*(1-QED)",
        "score_metric": "f2_qed_pen",
        "score_source": "dockstring_dataset_f2_qed_pen",
        "scaffold": c.scaffold or None,
        "generic_scaffold": c.generic_scaffold or None,
        "role": role,
        "top_fraction": top_fraction,
        "mw": round(c.mw, 3),
        "heavy_atoms": c.heavy_atoms,
        "rotatable_bonds": c.rotatable_bonds,
    }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dataset", type=Path, default=_DEFAULT_TSV)
    p.add_argument("--target", default="F2")
    p.add_argument("--out", type=Path, default=_ROOT / "configs" / "seeds-f2-qed-pen.json")
    p.add_argument("--n-elite", type=int, default=10)
    p.add_argument("--n-diverse", type=int, default=8)
    p.add_argument("--elite-top-fraction", type=float, default=0.01)
    p.add_argument("--diverse-top-fraction", type=float, default=0.05)
    p.add_argument("--elite-max-similarity", type=float, default=0.55)
    p.add_argument("--diverse-max-similarity", type=float, default=0.40)
    # Wide sanity caps only — QED in f is the druglikeness signal (no Lipinski hard filters).
    p.add_argument("--min-mw", type=float, default=0.0)
    p.add_argument("--max-mw", type=float, default=2000.0)
    p.add_argument("--max-heavy", type=int, default=150)
    p.add_argument("--max-rot", type=int, default=50)
    args = p.parse_args()

    print(f"loading + scoring molecules from {args.dataset} (sanity caps only) ...", file=sys.stderr)
    all_cands = load_candidates(
        args.dataset,
        target=args.target,
        min_mw=args.min_mw,
        max_mw=args.max_mw,
        max_heavy=args.max_heavy,
        max_rot=args.max_rot,
    )
    n = len(all_cands)
    if n == 0:
        raise SystemExit("no accepted molecules")
    print(f"accepted {n:,} molecules under sanity caps", file=sys.stderr)

    elite_k = max(1, math.ceil(args.elite_top_fraction * n))
    diverse_k = max(1, math.ceil(args.diverse_top_fraction * n))
    elite_pool = all_cands[:elite_k]
    diverse_pool = all_cands[:diverse_k]
    print(
        f"elite pool {len(elite_pool):,} (top {args.elite_top_fraction:.2%}); "
        f"diverse pool {len(diverse_pool):,} (top {args.diverse_top_fraction:.2%})",
        file=sys.stderr,
    )
    print(
        f"best objective={all_cands[0].objective:.3f} "
        f"(F2={all_cands[0].f2:.1f}, QED={all_cands[0].qed:.3f})",
        file=sys.stderr,
    )

    elites = select_elites(elite_pool, args.n_elite, args.elite_max_similarity)
    diverse = select_diverse(
        diverse_pool,
        args.n_diverse,
        already=elites,
        max_sim=args.diverse_max_similarity,
    )
    warnings = []
    if len(elites) < args.n_elite:
        warnings.append(f"only {len(elites)} of {args.n_elite} elite seeds")
    if len(diverse) < args.n_diverse:
        warnings.append(f"only {len(diverse)} of {args.n_diverse} diverse seeds")

    def frac(obj: float) -> float:
        # fraction of accepted molecules with objective <= obj
        count = sum(1 for c in all_cands if c.objective <= obj)
        return max(count, 1) / n

    payload = {
        "schema_version": 1,
        "target": args.target,
        "docking_seed": 974528263,
        "objective": "minimize F2 + 10*(1-QED)",
        "optimization_metric": {
            "kind": "f2_qed_pen",
            "weight": 10.0,
            "direction": "minimize",
        },
        "roles": {
            "elite": [_record(c, "elite", round(frac(c.objective), 6)) for c in elites],
            "diverse": [_record(c, "diverse", round(frac(c.objective), 6)) for c in diverse],
        },
        "parameters": {
            "n_elite": args.n_elite,
            "n_diverse": args.n_diverse,
            "elite_top_fraction": args.elite_top_fraction,
            "diverse_top_fraction": args.diverse_top_fraction,
            "elite_max_similarity": args.elite_max_similarity,
            "diverse_max_similarity": args.diverse_max_similarity,
            "accept": "sanity_mw_ha_rot_elements_qed_pen",
            "min_mw": args.min_mw,
            "max_mw": args.max_mw,
            "max_heavy_atoms": args.max_heavy,
            "max_rotatable_bonds": args.max_rot,
            "accepted_count": n,
        },
        "pools": {
            "elite": {
                "size": len(elite_pool),
                "objective_threshold": elite_pool[-1].objective if elite_pool else None,
            },
            "diverse": {
                "size": len(diverse_pool),
                "objective_threshold": diverse_pool[-1].objective if diverse_pool else None,
            },
        },
        "dataset": {"path": str(args.dataset.as_posix()), "target": args.target},
        "warnings": warnings,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {args.out} ({len(elites)} elite + {len(diverse)} diverse)", file=sys.stderr)
    for role, rows in (("elite", elites), ("diverse", diverse)):
        print(f"\n{role}:", file=sys.stderr)
        for c in rows:
            print(
                f"  obj={c.objective:7.3f}  F2={c.f2:6.1f}  QED={c.qed:.3f}  {c.smiles[:72]}",
                file=sys.stderr,
            )
    for w in warnings:
        print(f"warning: {w}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
