#!/usr/bin/env python3
"""Continuous in-limit F2 enum loop: parents → enum → ChemProp rank → dock → promote.

This packages the path that produced the seed42 ≤−14.2 in-limit hits:
  1. Start from strong in-limit parents (−14.0 / −14.2 elites)
  2. Enumerate shrink / grow_me / grow_f / shrink→grow / F↔Cl / ring O→S
  3. ChemProp-rank (lower = better for F2)
  4. Dock with DOCKSTRING Vina @ seed (default 42)
  5. Promote new elites (≤ promote_threshold) and repeat

Example:
  python scripts/le142_enum_loop.py \\
    --parents data/HIT_inlimit_le142.json \\
    --out-dir scripts/outputs/le142_enum_loop \\
    --iters 20 --dock-per-iter 120 --workers 8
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
from rdkit.Chem import Descriptors, Lipinski, QED

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

MAX_MW = 500.0
MAX_HA = 36
MAX_ROT = 8


def _canon(smi: str) -> str | None:
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return None
    try:
        return Chem.MolToSmiles(mol, canonical=True)
    except Exception:
        return None


def in_limit(smi: str) -> bool:
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return False
    return (
        Descriptors.MolWt(mol) <= MAX_MW
        and mol.GetNumHeavyAtoms() <= MAX_HA
        and Lipinski.NumRotatableBonds(mol) <= MAX_ROT
    )


def props(smi: str) -> dict:
    mol = Chem.MolFromSmiles(smi)
    assert mol is not None
    return {
        "mw": round(Descriptors.MolWt(mol), 2),
        "ha": mol.GetNumHeavyAtoms(),
        "rot": Lipinski.NumRotatableBonds(mol),
        "qed": round(float(QED.qed(mol)), 4),
    }


def _atom_swaps(smi: str) -> list[tuple[str, str]]:
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return []
    out: list[tuple[str, str]] = []
    for smarts, atomic, tag in (("[F]", 17, "F_to_Cl"), ("[Cl]", 9, "Cl_to_F")):
        patt = Chem.MolFromSmarts(smarts)
        if patt is None:
            continue
        idxs = [m[0] for m in mol.GetSubstructMatches(patt)]
        for idx in idxs:
            rw = Chem.RWMol(mol)
            rw.GetAtomWithIdx(idx).SetAtomicNum(atomic)
            try:
                new = rw.GetMol()
                Chem.SanitizeMol(new)
                cs = Chem.MolToSmiles(new)
                if cs:
                    out.append((cs, tag))
            except Exception:
                continue
    for atom in mol.GetAtoms():
        if atom.GetAtomicNum() != 8 or not atom.IsInRingSize(5):
            continue
        rw = Chem.RWMol(mol)
        rw.GetAtomWithIdx(atom.GetIdx()).SetAtomicNum(16)
        try:
            new = rw.GetMol()
            Chem.SanitizeMol(new)
            cs = Chem.MolToSmiles(new)
            if cs:
                out.append((cs, "O_to_S_ring5"))
        except Exception:
            continue
    return out


def expand_parents(parents: list[dict], *, max_depth: int, n_enum: int) -> list[dict]:
    from strategy_planner.enum_edits import (
        enum_edits,
        enumerate_grows_for_parent,
        enumerate_shrinks_for_parent,
    )

    lim = dict(max_mw=MAX_MW, max_ha=MAX_HA, max_rot=MAX_ROT)
    seen: set[str] = set()
    kids: list[dict] = []

    def _take(smi: str, parent: str, parent_score: float | None, edit: str, kind: str, depth: int = 1) -> None:
        can = _canon(smi)
        if not can or can in seen or not in_limit(can):
            return
        seen.add(can)
        kids.append(
            {
                "smiles": can,
                "parent": parent,
                "parent_score": parent_score,
                "edit": edit,
                "kind": kind,
                "depth": depth,
            }
        )

    for p in parents:
        psmi = _canon(p["smiles"])
        if not psmi:
            continue
        seen.add(psmi)
        pscore = p.get("score")
        for child in enumerate_grows_for_parent(psmi, include_f=True, **lim):
            _take(child.smiles, psmi, pscore, child.edit, "grow", child.depth)
        for child in enumerate_shrinks_for_parent(psmi, max_depth=max_depth, **lim):
            _take(child.smiles, psmi, pscore, child.edit, "shrink", child.depth)
        for cs, tag in _atom_swaps(psmi):
            _take(cs, psmi, pscore, tag, "swap", 1)
        # shrink → regrow (escape HA=36 ceiling)
        shrinks = enumerate_shrinks_for_parent(psmi, max_depth=min(2, max_depth), **lim)
        for sh in shrinks[:60]:
            for g in enumerate_grows_for_parent(sh.smiles, include_f=True, **lim):
                _take(
                    g.smiles,
                    psmi,
                    pscore,
                    f"shrink{sh.depth}_then_{g.edit}",
                    "shrink_grow",
                    sh.depth + 1,
                )

    picks = enum_edits(
        elite_smiles=[p["smiles"] for p in parents],
        elite_scores={p["smiles"]: float(p["score"]) for p in parents if p.get("score") is not None},
        n_children=n_enum,
        max_depth=max_depth,
        max_mw=MAX_MW,
        max_ha=MAX_HA,
        max_rot=MAX_ROT,
        shrink_enabled=True,
        grow_enabled=True,
    )
    for child in picks.children:
        _take(child.smiles, child.parent, None, child.edit, "enum_edits", child.depth)

    return kids


def chemprop_rank(rows: list[dict]) -> list[dict]:
    if not rows:
        return rows
    try:
        from workflow_controller.team_scoring import ChempropPredictor

        ckpt = _ROOT / "models" / "chemprop_f2_full_cluster.ckpt"
        meta = _ROOT / "models" / "chemprop_f2_metadata.json"
        pred = ChempropPredictor(
            model_path=str(ckpt),
            metadata_path=str(meta) if meta.is_file() else None,
            prediction_column="F2",
        )
        scores = pred.predict_many([r["smiles"] for r in rows])
        for r, m in zip(rows, scores):
            val = getattr(m, "score", m)
            r["chemprop"] = float(val) if val is not None else 0.0
        rows.sort(key=lambda r: r.get("chemprop", 0.0))
    except Exception as exc:
        print(f"ChemProp rank skipped ({type(exc).__name__}: {exc}); keeping insert order", flush=True)
    return rows


def _dock_one(job: tuple) -> dict:
    i, row, work_root, target, seed, ph, timeout = job
    work = Path(work_root) / f"mol_{i:04d}"
    work.mkdir(parents=True, exist_ok=True)
    (work / "meta.json").write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
    cached = work / "result.json"
    if cached.is_file():
        try:
            score = json.loads(cached.read_text(encoding="utf-8"))["measurement"]["score"]
            return {**row, "index": i, "score": float(score), "status": "cached", "vina_seed": seed}
        except Exception:
            pass
    from workflow_controller.docking import DockstringDocker

    docker = DockstringDocker(
        target=target, seed=seed, pH=ph, num_cpus=1, timeout_seconds=timeout
    )
    t0 = time.monotonic()
    try:
        res = docker.dock(row["smiles"], work)
        return {
            **row,
            "index": i,
            "score": float(res["measurement"]["score"]),
            "status": "ok",
            "vina_seed": seed,
            "elapsed": time.monotonic() - t0,
            **props(row["smiles"]),
        }
    except Exception as exc:
        (work / "error.txt").write_text(
            f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}", encoding="utf-8"
        )
        return {
            **row,
            "index": i,
            "score": None,
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "vina_seed": seed,
        }


def dock_queue(
    queue: list[dict],
    *,
    work_root: Path,
    workers: int,
    seed: int,
    timeout: int,
    results_path: Path,
) -> list[dict]:
    work_root.mkdir(parents=True, exist_ok=True)
    jobs = [
        (i, row, str(work_root), "F2", seed, 7.4, timeout) for i, row in enumerate(queue)
    ]
    print(f"  docking {len(jobs)} with {workers} workers (seed={seed}) …", flush=True)
    results: list[dict] = []
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as ex, results_path.open("a", encoding="utf-8") as fh:
        futs = {ex.submit(_dock_one, job): job[0] for job in jobs}
        done = 0
        for fut in as_completed(futs):
            rec = fut.result()
            results.append(rec)
            fh.write(json.dumps(rec) + "\n")
            fh.flush()
            done += 1
            score = rec.get("score")
            if score is not None and score <= -14.0:
                print(f"\n  *** HIT ≤−14: {score} {rec['smiles']} ***\n", flush=True)
            if done % 10 == 0 or done == len(jobs):
                scores = [r["score"] for r in results if r.get("score") is not None]
                best = min(scores) if scores else None
                print(
                    f"    {done}/{len(jobs)} best={best} "
                    f"le14={sum(1 for s in scores if s <= -14)} "
                    f"t={time.monotonic() - t0:.0f}s",
                    flush=True,
                )
    return results


def load_parents(path: Path) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    out: list[dict] = []
    if isinstance(data, dict) and "smiles" in data:
        score = data.get("score_seed42", data.get("score"))
        out.append({"smiles": data["smiles"], "score": float(score) if score is not None else None})
        return out
    if isinstance(data, dict) and "roles" in data:
        for role in data["roles"].values():
            for m in role or []:
                if m.get("smiles"):
                    out.append({"smiles": m["smiles"], "score": m.get("score")})
        return out
    if isinstance(data, dict) and "members" in data:
        for m in data["members"]:
            if m.get("smiles"):
                out.append({"smiles": m["smiles"], "score": m.get("score")})
        return out
    if isinstance(data, list):
        for m in data:
            if isinstance(m, str):
                out.append({"smiles": m, "score": None})
            elif isinstance(m, dict) and m.get("smiles"):
                out.append({"smiles": m["smiles"], "score": m.get("score", m.get("score_seed42"))})
        return out
    raise ValueError(f"Unrecognized parents format: {path}")


def default_starter_parents() -> list[dict]:
    """Bootstrap from HIT_le145 (−14.9) then archived −14.x parents."""
    seeds: list[tuple[float, str]] = [
        (-14.2, "Cc1cccc(-c2cc3ccc(C)cc3c(-c3nn4c(-c5ccc(F)cc5F)nc(=O)n4o3)c2F)c1"),
        (-14.2, "Cc1cccc(-c2cc3ccc(C)cc3c(-c3nn4c(-c5ccc(F)cc5F)nc(=O)n4o3)c2C)c1"),
        (-14.2, "Cc1cccc(-c2cc3cc(F)c(C)cc3c(-c3nn4c(-c5ccc(F)cc5)nc(=O)n4o3)c2C)c1"),
        (-14.0, "Cc1ccc(-c2nnc3oc(-c4cc(C5=CC=CC=CC5)cc5cc(F)c(C)c(C)c45)nn23)c(C)c1"),
        (-14.0, "Cc1cc(C)cc(-c2cc3ccc(C)cc3c(-c3nn4c(-c5ccc(F)cc5)nc(=O)n4o3)c2C)c1"),
        (-14.0, "Cc1cc(C)cc(-c2cc3ccc(C)cc3c(-c3nn4c(-c5ccc(F)cc5)nc(=O)n4o3)c2F)c1"),
    ]
    # Older hits first so newer/better HITs prepend last and lead after sort.
    for hit_name, score_key in (
        ("HIT_inlimit_le142.json", "score_seed42"),
        ("HIT_le145.json", "score"),
        ("HIT_le150.json", "score"),
        ("HIT_le151.json", "score"),
    ):
        hit = _ROOT / "data" / hit_name
        if not hit.is_file():
            continue
        payload = json.loads(hit.read_text())
        rows = payload if isinstance(payload, list) else [payload]
        prepend: list[tuple[float, str]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            sc = row.get(score_key, row.get("score"))
            smi = row.get("smiles")
            if sc is None or not smi:
                continue
            prepend.append((float(sc), smi))
        if prepend:
            seeds = prepend + seeds
    out = []
    seen = set()
    for sc, smi in seeds:
        can = _canon(smi)
        if not can or can in seen or not in_limit(can):
            continue
        seen.add(can)
        out.append({"smiles": can, "score": sc})
    out.sort(key=lambda r: r["score"])
    return out


def write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--parents", type=Path, default=None,
                    help="JSON parents (HIT file, seeds roles, members, or list). Default: built-in −14.x pack")
    ap.add_argument("--out-dir", type=Path, default=_ROOT / "scripts" / "outputs" / "le142_enum_loop")
    ap.add_argument("--iters", type=int, default=10)
    ap.add_argument("--dock-per-iter", type=int, default=120)
    ap.add_argument("--n-enum", type=int, default=200)
    ap.add_argument("--max-depth", type=int, default=3)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--seed", type=int, default=974528263,
                    help="Vina seed (DOCKSTRING dataset default)")
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--promote-threshold", type=float, default=-14.5,
                    help="Dock score at/under which a child becomes a parent next iter")
    ap.add_argument("--stop-score", type=float, default=-15.0,
                    help="Stop early if any docked score ≤ this (default −15.0)")
    ap.add_argument("--max-elites", type=int, default=24)
    args = ap.parse_args()

    out = args.out_dir if args.out_dir.is_absolute() else _ROOT / args.out_dir
    out.mkdir(parents=True, exist_ok=True)
    results_path = out / "results.jsonl"
    elites_path = out / "elites.json"
    seen_path = out / "seen_smiles.json"
    history_path = out / "history.jsonl"

    if args.parents:
        elites = load_parents(args.parents)
    elif elites_path.is_file():
        elites = json.loads(elites_path.read_text(encoding="utf-8"))
    else:
        elites = default_starter_parents()

    # normalize / filter
    norm = []
    seen_docked: set[str] = set(json.loads(seen_path.read_text())) if seen_path.is_file() else set()
    for e in elites:
        can = _canon(e["smiles"])
        if can and in_limit(can):
            norm.append({"smiles": can, "score": e.get("score")})
    elites = norm
    write_json(elites_path, elites)
    print(f"out={out}")
    print(f"starter elites={len(elites)} seen_docked={len(seen_docked)} iters={args.iters}", flush=True)

    best_ever = None
    for it in range(1, args.iters + 1):
        print(f"\n======== ITER {it}/{args.iters}  elites={len(elites)} ========", flush=True)
        kids = expand_parents(elites, max_depth=args.max_depth, n_enum=args.n_enum)
        fresh = [k for k in kids if k["smiles"] not in seen_docked]
        print(f"  expanded={len(kids)} fresh={len(fresh)}", flush=True)
        if not fresh:
            print("  no fresh children; stopping", flush=True)
            break
        # Stay near the −14.x basin: drop kids far from their parent before ranking.
        from rdkit.Chem import AllChem, DataStructs

        def _tanimoto(a: str, b: str) -> float:
            ma, mb = Chem.MolFromSmiles(a), Chem.MolFromSmiles(b)
            if ma is None or mb is None:
                return 0.0
            fa = AllChem.GetMorganFingerprintAsBitVect(ma, 2, 2048)
            fb = AllChem.GetMorganFingerprintAsBitVect(mb, 2, 2048)
            return float(DataStructs.TanimotoSimilarity(fa, fb))

        near = []
        for r in fresh:
            parent = r.get("parent")
            if not parent:
                continue
            sim = _tanimoto(r["smiles"], parent)
            r["parent_sim"] = sim
            if sim >= 0.45:
                near.append(r)
        if len(near) < max(32, args.dock_per_iter // 2):
            # Fall back to top-sim if threshold too strict.
            fresh_sorted = sorted(
                fresh, key=lambda r: _tanimoto(r["smiles"], r.get("parent") or ""), reverse=True
            )
            near = fresh_sorted[: max(args.dock_per_iter * 3, 200)]
            for r in near:
                r["parent_sim"] = _tanimoto(r["smiles"], r.get("parent") or "")
        print(
            f"  near_parent={len(near)}/{len(fresh)} (sim≥0.45 or top-sim fallback)",
            flush=True,
        )

        ranked = chemprop_rank(near)
        # Prefer kids of strong parents + high parent sim; ChemProp is tiebreaker.
        def _rank_key(r: dict):
            ps = r.get("parent_score")
            try:
                ps_f = float(ps) if ps is not None else 0.0
            except (TypeError, ValueError):
                ps_f = 0.0
            strong = 0 if ps_f <= -14.0 else (1 if ps_f <= -13.5 else 2)
            return (
                strong,
                -float(r.get("parent_sim") or 0.0),
                float(r.get("chemprop", 0.0)),
                -ps_f,
            )

        ranked.sort(key=_rank_key)
        batch = ranked[: args.dock_per_iter]
        write_json(out / f"iter_{it:03d}_queue.json", batch)

        iter_work = out / "docking" / f"iter_{it:03d}"
        docked = dock_queue(
            batch,
            work_root=iter_work,
            workers=args.workers,
            seed=args.seed,
            timeout=args.timeout,
            results_path=results_path,
        )
        for r in docked:
            seen_docked.add(r["smiles"])
        write_json(seen_path, sorted(seen_docked))

        scored = [r for r in docked if r.get("score") is not None]
        scored.sort(key=lambda r: r["score"])
        iter_best = scored[0]["score"] if scored else None
        if iter_best is not None and (best_ever is None or iter_best < best_ever):
            best_ever = iter_best

        # promote
        promoted = 0
        by_smi = {e["smiles"]: e for e in elites}
        for r in scored:
            if r["score"] > args.promote_threshold:
                continue
            smi = r["smiles"]
            prev = by_smi.get(smi)
            if prev is None or prev.get("score") is None or r["score"] < float(prev["score"]):
                by_smi[smi] = {"smiles": smi, "score": r["score"]}
                promoted += 1
        elites = sorted(by_smi.values(), key=lambda e: (e.get("score") is None, e.get("score") or 0.0))
        elites = elites[: args.max_elites]
        write_json(elites_path, elites)

        summary = {
            "iter": it,
            "n_docked": len(docked),
            "n_ok": sum(1 for r in docked if r.get("status") in {"ok", "cached"}),
            "best": iter_best,
            "best_ever": best_ever,
            "le_14": sum(1 for r in scored if r["score"] <= -14.0),
            "le_142": sum(1 for r in scored if r["score"] <= -14.2),
            "promoted": promoted,
            "n_elites": len(elites),
            "top": [
                {"score": r["score"], "smiles": r["smiles"], "edit": r.get("edit"), "kind": r.get("kind")}
                for r in scored[:10]
            ],
        }
        with history_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(summary) + "\n")
        write_json(out / f"iter_{it:03d}_summary.json", summary)
        print(
            f"  iter_best={iter_best} best_ever={best_ever} "
            f"le14={summary['le_14']} le142={summary['le_142']} promoted={promoted}",
            flush=True,
        )
        if iter_best is not None and iter_best <= args.stop_score:
            print(f"  stop-score {args.stop_score} reached", flush=True)
            break

    # final leaderboard from all results
    all_rows = []
    if results_path.is_file():
        for line in results_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                all_rows.append(json.loads(line))
    scored = [r for r in all_rows if r.get("score") is not None]
    # keep best score per smiles
    best_by: dict[str, dict] = {}
    for r in scored:
        smi = r["smiles"]
        if smi not in best_by or r["score"] < best_by[smi]["score"]:
            best_by[smi] = r
    top = sorted(best_by.values(), key=lambda r: r["score"])[:25]
    leaderboard = {
        "n_unique_docked": len(best_by),
        "best": top[0]["score"] if top else None,
        "le_142": sum(1 for r in top if r["score"] <= -14.2),
        "top_hits": [
            {
                "score": r["score"],
                "smiles": r["smiles"],
                "edit": r.get("edit"),
                "kind": r.get("kind"),
                **props(r["smiles"]),
            }
            for r in top
        ],
    }
    write_json(out / "leaderboard.json", leaderboard)
    print("\n===== LEADERBOARD =====", flush=True)
    for i, h in enumerate(leaderboard["top_hits"][:15], 1):
        print(
            f"{i:2d}. {h['score']:6.2f} mw={h['mw']:5.1f} ha={h['ha']:2d} "
            f"rot={h['rot']} {h.get('edit')}  {h['smiles']}",
            flush=True,
        )
    return 0 if leaderboard.get("best") is not None and leaderboard["best"] <= -14.0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
