#!/usr/bin/env python3
"""Enumerate shrink edits from oversize ≤−14 parents and dock in-limit kids.

Goal: find an in-limit (MW≤500 / HA≤36 / rot≤8) F2 Vina score ≤ −14.

Edits: replace F→H, CF3→H/Me/F, Me→H, OH→H (single + combinations up to depth).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import AllChem, Descriptors, Lipinski, QED

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

MAX_MW = 500.0
MAX_HA = 36
MAX_ROT = 8


def _canon(mol: Chem.Mol) -> str | None:
    try:
        return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
    except Exception:
        return None


def in_limit(mol: Chem.Mol) -> bool:
    return (
        Descriptors.MolWt(mol) <= MAX_MW
        and mol.GetNumHeavyAtoms() <= MAX_HA
        and Lipinski.NumRotatableBonds(mol) <= MAX_ROT
    )


def _replace_once(mol: Chem.Mol, smarts: str, repl: str) -> list[Chem.Mol]:
    """All single-site replacements of ``smarts`` with ``repl`` SMILES."""
    patt = Chem.MolFromSmarts(smarts)
    if patt is None:
        return []
    repl_mol = Chem.MolFromSmiles(repl)
    if repl_mol is None and repl != "[H]":
        return []
    matches = list(mol.GetSubstructMatches(patt))
    out: list[Chem.Mol] = []
    for match in matches:
        # Use RWMol replace: delete matched atoms carefully via ReplaceSubstructs
        try:
            if repl == "[H]":
                # ReplaceSubstructs with hydrogen via empty / RWMol strip
                rm = Chem.ReplaceSubstructs(
                    mol, patt, Chem.MolFromSmiles("[" + "H" + "]"),
                    replacementConnectionPoint=0,
                    replaceAll=False,
                )
                # ReplaceSubstructs with replaceAll=False only does first match;
                # force site by temporarily masking others — do per-match via edit.
                rw = Chem.RWMol(mol)
                # For F or Me as single atom: replace atom with H by removing F and
                # adjusting neighbor — simpler path for halogen/methyl.
                atom_idx = match[0]
                atom = rw.GetAtomWithIdx(atom_idx)
                # Only handle single-atom patterns here for [H] replacement.
                if len(match) != 1:
                    continue
                neighbors = list(atom.GetNeighbors())
                if len(neighbors) != 1:
                    continue
                rw.RemoveAtom(atom_idx)
                try:
                    Chem.SanitizeMol(rw)
                except Exception:
                    continue
                out.append(Chem.Mol(rw))
            else:
                prods = Chem.ReplaceSubstructs(
                    mol, patt, repl_mol, replaceAll=False
                )
                for p in prods:
                    try:
                        Chem.SanitizeMol(p)
                        out.append(p)
                    except Exception:
                        continue
        except Exception:
            continue
    # Dedup later via canonical SMILES
    return out


def _strip_f_sites(mol: Chem.Mol) -> list[Chem.Mol]:
    """Replace each aromatic/aliphatic F with H (remove F atom)."""
    out = []
    for atom in mol.GetAtoms():
        if atom.GetAtomicNum() != 9:
            continue
        if atom.GetDegree() != 1:
            continue
        rw = Chem.RWMol(mol)
        idx = atom.GetIdx()
        rw.RemoveAtom(idx)
        try:
            Chem.SanitizeMol(rw)
            out.append(Chem.Mol(rw))
        except Exception:
            continue
    return out


def _strip_me_sites(mol: Chem.Mol) -> list[Chem.Mol]:
    """Remove methyl carbons (CH3) attached by a single bond."""
    out = []
    for atom in mol.GetAtoms():
        if atom.GetAtomicNum() != 6:
            continue
        if atom.GetTotalNumHs() < 3 or atom.GetDegree() != 1:
            continue
        # methyl
        rw = Chem.RWMol(mol)
        rw.RemoveAtom(atom.GetIdx())
        try:
            Chem.SanitizeMol(rw)
            out.append(Chem.Mol(rw))
        except Exception:
            continue
    return out


def _strip_oh_sites(mol: Chem.Mol) -> list[Chem.Mol]:
    out = []
    for atom in mol.GetAtoms():
        if atom.GetAtomicNum() != 8:
            continue
        if atom.GetTotalNumHs() < 1 or atom.GetDegree() != 1:
            continue
        rw = Chem.RWMol(mol)
        rw.RemoveAtom(atom.GetIdx())
        try:
            Chem.SanitizeMol(rw)
            out.append(Chem.Mol(rw))
        except Exception:
            continue
    return out


def _cf3_to_x(mol: Chem.Mol, repl_smiles: str | None) -> list[Chem.Mol]:
    """Replace each CF3 with ``repl_smiles`` (e.g. 'C', 'F'), or strip entirely if None."""
    patt = Chem.MolFromSmarts("C(F)(F)F")
    if patt is None:
        return []
    out: list[Chem.Mol] = []
    if repl_smiles is None:
        # Remove CF3 group atom-by-atom (carbon + three F).
        for match in mol.GetSubstructMatches(patt):
            rw = Chem.RWMol(mol)
            for idx in sorted(match, reverse=True):
                rw.RemoveAtom(idx)
            try:
                Chem.SanitizeMol(rw)
                out.append(Chem.Mol(rw))
            except Exception:
                continue
        return out
    repl = Chem.MolFromSmiles(repl_smiles)
    if repl is None:
        return []
    for replace_all in (False, True):
        for p in Chem.ReplaceSubstructs(mol, patt, repl, replaceAll=replace_all):
            try:
                Chem.SanitizeMol(p)
                out.append(p)
            except Exception:
                continue
    return out


def one_step_children(mol: Chem.Mol) -> list[Chem.Mol]:
    kids: list[Chem.Mol] = []
    kids.extend(_strip_f_sites(mol))
    kids.extend(_strip_me_sites(mol))
    kids.extend(_strip_oh_sites(mol))
    kids.extend(_cf3_to_x(mol, "C"))   # CF3 → Me
    kids.extend(_cf3_to_x(mol, "F"))   # CF3 → F
    kids.extend(_cf3_to_x(mol, None))  # CF3 → H (strip)
    return kids


def enumerate_shrinks(parent_smi: str, *, max_depth: int = 4) -> list[dict]:
    parent = Chem.MolFromSmiles(parent_smi)
    if parent is None:
        return []
    parent_smi_c = _canon(parent)
    seen: set[str] = {parent_smi_c} if parent_smi_c else set()
    frontier = [parent]
    results: list[dict] = []

    # Include parent if already in-limit
    if in_limit(parent) and parent_smi_c:
        results.append(
            {
                "smiles": parent_smi_c,
                "depth": 0,
                "parent": parent_smi_c,
                "mw": Descriptors.MolWt(parent),
                "ha": parent.GetNumHeavyAtoms(),
                "rot": Lipinski.NumRotatableBonds(parent),
                "qed": QED.qed(parent),
            }
        )

    for depth in range(1, max_depth + 1):
        nxt: list[Chem.Mol] = []
        for mol in frontier:
            for child in one_step_children(mol):
                smi = _canon(child)
                if not smi or smi in seen:
                    continue
                seen.add(smi)
                nxt.append(child)
                if in_limit(child):
                    results.append(
                        {
                            "smiles": smi,
                            "depth": depth,
                            "parent": parent_smi_c,
                            "mw": float(Descriptors.MolWt(child)),
                            "ha": int(child.GetNumHeavyAtoms()),
                            "rot": int(Lipinski.NumRotatableBonds(child)),
                            "qed": float(QED.qed(child)),
                        }
                    )
        frontier = nxt
        if not frontier:
            break
    return results


def _dock_one(args: tuple) -> dict:
    idx, smiles, work_root, target, seed, ph, num_cpus, timeout = args
    work = Path(work_root) / f"mol_{idx:04d}"
    work.mkdir(parents=True, exist_ok=True)
    result_path = work / "result.json"
    meta_path = work / "meta.json"
    if result_path.is_file():
        try:
            prev = json.loads(result_path.read_text(encoding="utf-8"))
            score = (prev.get("measurement") or {}).get("score")
            if score is not None:
                meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
                return {
                    "index": idx,
                    "smiles": smiles,
                    "status": "cached",
                    "score": float(score),
                    **{k: meta.get(k) for k in ("depth", "parent", "mw", "ha", "qed")},
                }
        except Exception:
            pass

    from workflow_controller.docking import DockstringDocker

    docker = DockstringDocker(
        target=target, seed=seed, pH=ph, num_cpus=num_cpus, timeout_seconds=timeout
    )
    t0 = time.monotonic()
    try:
        result = docker.dock(smiles, work)
        score = float(result["measurement"]["score"])
        return {
            "index": idx,
            "smiles": smiles,
            "status": "ok",
            "score": score,
            "elapsed": time.monotonic() - t0,
        }
    except Exception as exc:
        (work / "error.txt").write_text(
            f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}", encoding="utf-8"
        )
        return {
            "index": idx,
            "smiles": smiles,
            "status": "failed",
            "score": None,
            "error": f"{type(exc).__name__}: {exc}",
            "elapsed": time.monotonic() - t0,
        }


def default_parents() -> list[dict]:
    path = _ROOT / "configs" / "seeds-beat-vina-shrink.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    out = []
    for e in data["roles"]["elite"]:
        out.append({"smiles": e["smiles"], "seed_score": e.get("score")})
    # Also near-limit grow tops that might shrink then re-grow — skip for now
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", type=Path,
                        default=_ROOT / "scripts" / "outputs" / "enum_shrink_dock")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--num-cpus", type=int, default=1)
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--max-depth", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0, help="Max molecules to dock (0=all)")
    parser.add_argument("--seed", type=int, default=974528263,
                        help="Vina seed (DOCKSTRING dataset default)")
    parser.add_argument("--chemprop-rank", action="store_true",
                        help="Rank by ChemProp before docking (dock strongest first)")
    args = parser.parse_args()

    parents = default_parents()
    print(f"parents: {len(parents)}")
    all_kids: dict[str, dict] = {}
    for p in parents:
        kids = enumerate_shrinks(p["smiles"], max_depth=args.max_depth)
        print(f"  seed_score={p.get('seed_score')} → {len(kids)} in-limit kids")
        for k in kids:
            k["seed_score"] = p.get("seed_score")
            prev = all_kids.get(k["smiles"])
            if prev is None or k["depth"] < prev["depth"]:
                all_kids[k["smiles"]] = k
    pool = list(all_kids.values())
    print(f"unique in-limit candidates: {len(pool)}")

    if args.chemprop_rank and pool:
        try:
            from workflow_controller.team_scoring import ChempropPredictor

            ckpt = _ROOT / "models" / "chemprop_f2_full_cluster.ckpt"
            meta = _ROOT / "models" / "chemprop_f2_metadata.json"
            if ckpt.is_file():
                pred = ChempropPredictor(
                    model_path=str(ckpt),
                    metadata_path=str(meta) if meta.is_file() else None,
                    prediction_column="F2",
                )
                smis = [r["smiles"] for r in pool]
                scores = pred.predict_many(smis)
                for r, m in zip(pool, scores):
                    val = getattr(m, "score", m)
                    r["chemprop"] = float(val) if val is not None else 0.0
                pool.sort(key=lambda r: (r.get("chemprop", 0.0), r["depth"], r["mw"]))
                print(f"ChemProp-ranked; strongest pred={pool[0].get('chemprop')}")
            else:
                print("ChemProp ckpt missing; sorting by depth then mw")
                pool.sort(key=lambda r: (r["depth"], r["mw"]))
        except Exception as exc:
            print(f"ChemProp rank skipped ({type(exc).__name__}: {exc})")
            pool.sort(key=lambda r: (r["depth"], -float(r.get("seed_score") or 0), r["mw"]))
    else:
        # Prefer shallow edits of strongest parents
        pool.sort(key=lambda r: (r["depth"], -float(r.get("seed_score") or 0), r["mw"]))

    if args.limit and args.limit < len(pool):
        pool = pool[: args.limit]
        print(f"limited to {len(pool)}")

    out_dir = args.out_dir if args.out_dir.is_absolute() else _ROOT / args.out_dir
    work_root = out_dir / "docking"
    work_root.mkdir(parents=True, exist_ok=True)
    results_path = out_dir / "results.jsonl"
    summary_path = out_dir / "summary.json"
    candidates_path = out_dir / "candidates.json"
    candidates_path.write_text(json.dumps(pool, indent=2) + "\n", encoding="utf-8")

    jobs = []
    for i, row in enumerate(pool):
        work = work_root / f"mol_{i:04d}"
        work.mkdir(parents=True, exist_ok=True)
        (work / "meta.json").write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
        jobs.append((i, row["smiles"], str(work_root), "F2", args.seed, 7.4, args.num_cpus, args.timeout))

    # Merge optional grow kids (Me additions on strong in-limit cores).
    grow_path = _ROOT / "scripts" / "outputs" / "enum_grow_from_136.json"
    if grow_path.is_file():
        for row in json.loads(grow_path.read_text(encoding="utf-8")):
            smi = row.get("smiles")
            if not smi or any(j[1] == smi for j in jobs):
                continue
            i = len(jobs)
            work = work_root / f"mol_{i:04d}"
            work.mkdir(parents=True, exist_ok=True)
            meta = {
                "smiles": smi,
                "depth": 0,
                "parent": row.get("parent"),
                "mw": row.get("mw"),
                "ha": row.get("ha"),
                "seed_score": -13.6,
                "kind": "grow_me",
            }
            (work / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
            jobs.append(
                (i, smi, str(work_root), "F2", args.seed, 7.4, args.num_cpus, args.timeout)
            )
        print(f"after grow merge: {len(jobs)} jobs", flush=True)

    results: list[dict] = []
    t0 = time.monotonic()
    hit_14 = None
    print(f"docking {len(jobs)} with {args.workers} threads …", flush=True)
    # Threads: DockstringDocker already isolates Vina in a subprocess.
    with ThreadPoolExecutor(max_workers=args.workers) as pool_ex:
        futs = {pool_ex.submit(_dock_one, job): job[0] for job in jobs}
        done = 0
        with results_path.open("w", encoding="utf-8") as fh:
            for fut in as_completed(futs):
                rec = fut.result()
                meta = json.loads(
                    (work_root / f"mol_{rec['index']:04d}" / "meta.json").read_text(
                        encoding="utf-8"
                    )
                )
                rec = {**meta, **rec}
                results.append(rec)
                fh.write(json.dumps(rec) + "\n")
                fh.flush()
                done += 1
                score = rec.get("score")
                if score is not None and score <= -14.0:
                    hit_14 = rec
                    print(f"\n*** HIT ≤−14: {score} {rec['smiles']} ***\n", flush=True)
                if done % 5 == 0 or done == len(jobs) or hit_14:
                    ok = sum(1 for r in results if r.get("status") in {"ok", "cached"})
                    scores = [r["score"] for r in results if r.get("score") is not None]
                    best = min(scores) if scores else None
                    print(
                        f"  {done}/{len(jobs)} ok={ok} best={best} "
                        f"le13={sum(1 for s in scores if s<=-13)} "
                        f"le14={sum(1 for s in scores if s<=-14)} "
                        f"t={time.monotonic()-t0:.0f}s",
                        flush=True,
                    )

    scores = [r["score"] for r in results if r.get("score") is not None]
    hits = sorted(
        [r for r in results if r.get("score") is not None], key=lambda r: r["score"]
    )[:20]
    summary = {
        "n_candidates": len(jobs),
        "n_docked": len(results),
        "ok": sum(1 for r in results if r.get("status") in {"ok", "cached"}),
        "failed": sum(1 for r in results if r.get("status") == "failed"),
        "best": min(scores) if scores else None,
        "le_13": sum(1 for s in scores if s <= -13),
        "le_135": sum(1 for s in scores if s <= -13.5),
        "le_14": sum(1 for s in scores if s <= -14),
        "hit_14": hit_14,
        "elapsed_seconds": time.monotonic() - t0,
        "top_hits": [
            {"score": h["score"], "smiles": h["smiles"], "depth": h.get("depth"),
             "mw": h.get("mw"), "ha": h.get("ha"), "seed_score": h.get("seed_score"),
             "kind": h.get("kind")}
            for h in hits
        ],
    }
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: summary[k] for k in summary if k != "top_hits"}, indent=2))
    print("top_hits:")
    for h in summary["top_hits"][:10]:
        print(f"  {h['score']} depth={h.get('depth')} mw={h.get('mw')} {h['smiles'][:70]}")
    return 0 if summary.get("le_14", 0) > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
