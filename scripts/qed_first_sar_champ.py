#!/usr/bin/env python3
"""QED-first / pose-guided SAR on the f2_qed_pen −10.59 champ (outside meta loop).

Goal: f = F2 + 10*(1-QED) ≤ −11.5
  Champ: F2≈−13.7, QED≈0.69 → lift QED toward ≥0.78 at F2≲−13.5
  Pose cue: keep fused core + amide; shrink solvent-exposed Me-cyclohexyl / drop peripheral F.

Example:
  python scripts/qed_first_sar_champ.py --dock-top 48 --workers 4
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
sys.path.insert(0, str(_ROOT))
sys.path.insert(0, str(_ROOT / "src"))

# Live champ + high-QED cousin (blend source)
CHAMP = "Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCC(C)CC3)[C@H]21"
COUSIN = "Cc1cccc2c1C=NN1[C@@H]3c4ncc(C(N)=O)nc4C=NN3C(=O)[C@@H](C3CCC3)[C@H]21"

# Pose-adjacent analog (amide, Me-cyclohexyl, one fewer F; Vina −11.9 in run)
POSE_NEAR = "Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)cc4C=NN3C(=O)[C@@H](C3CCC(C)CC3)[C@H]21"

SEED = 974528263
# Relaxed vs LE142 — QED-pen campaign does not use HA36
MAX_MW = 650.0
MAX_HA = 45
MAX_ROT = 12


def _canon(smi: str) -> str | None:
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return None
    try:
        return Chem.MolToSmiles(mol, canonical=True)
    except Exception:
        return None


def props(smi: str) -> dict:
    mol = Chem.MolFromSmiles(smi)
    assert mol is not None
    return {
        "mw": round(Descriptors.MolWt(mol), 2),
        "ha": mol.GetNumHeavyAtoms(),
        "rot": Lipinski.NumRotatableBonds(mol),
        "qed": round(float(QED.qed(mol)), 4),
    }


def in_limit(smi: str) -> bool:
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return False
    return (
        Descriptors.MolWt(mol) <= MAX_MW
        and mol.GetNumHeavyAtoms() <= MAX_HA
        and Lipinski.NumRotatableBonds(mol) <= MAX_ROT
    )


def _replace_substructs(smi: str, query: str, replacements: list[tuple[str, str]]) -> list[tuple[str, str]]:
    mol = Chem.MolFromSmiles(smi)
    q = Chem.MolFromSmarts(query)
    if mol is None or q is None:
        return []
    out: list[tuple[str, str]] = []
    if not mol.HasSubstructMatch(q):
        return out
    for repl_smi, tag in replacements:
        repl = Chem.MolFromSmiles(repl_smi)
        if repl is None:
            continue
        try:
            prods = AllChem.ReplaceSubstructs(mol, q, repl, replaceAll=False)
        except Exception:
            continue
        for p in prods:
            try:
                Chem.SanitizeMol(p)
                cs = Chem.MolToSmiles(p)
            except Exception:
                continue
            if cs:
                out.append((cs, tag))
    return out


def hand_crafted_alkyl_and_f(parents: list[str]) -> list[dict]:
    """Pose-guided: shrink Me-cyclohexyl / drop F; keep amide+core."""
    # Pendant replacements (attachment via [*] dummy → mapped as carbon frag)
    # Replace whole cyclohexyl-like pendant bonded at the stereocenter side-chain.
    alkyl_queries = [
        # 4-methylcyclohexyl
        ("[C]1CCC(C)CC1", [
            ("C1CCCC1", "MeCyHx_to_cyclopentyl"),
            ("C1CCC1", "MeCyHx_to_cyclobutyl"),
            ("C1CCCCC1", "MeCyHx_to_cyclohexyl"),
            ("C(C)C", "MeCyHx_to_iPr"),
            ("CC", "MeCyHx_to_Et"),
            ("C", "MeCyHx_to_Me"),
            ("C1CC(C)C1", "MeCyHx_to_MeCyclobutyl"),
        ]),
        # unsubstituted cyclohexyl / cyclopentyl / cyclobutyl if present
        ("[C]1CCCCC1", [
            ("C1CCCC1", "CyHx_to_cyclopentyl"),
            ("C1CCC1", "CyHx_to_cyclobutyl"),
            ("C(C)C", "CyHx_to_iPr"),
        ]),
        ("[C]1CCCC1", [
            ("C1CCC1", "CyPent_to_cyclobutyl"),
            ("C(C)C", "CyPent_to_iPr"),
        ]),
    ]
    kids: list[dict] = []
    for parent in parents:
        for query, reps in alkyl_queries:
            for smi, tag in _replace_substructs(parent, query, reps):
                kids.append({"smiles": smi, "edit": tag, "parent": parent, "source": "hand_alkyl"})
        # Strip each F independently
        mol = Chem.MolFromSmiles(parent)
        if mol is None:
            continue
        for atom in mol.GetAtoms():
            if atom.GetAtomicNum() != 9:
                continue
            rw = Chem.RWMol(mol)
            idx = atom.GetIdx()
            # replace F with H by removing F atom and adjusting
            nbrs = [n.GetIdx() for n in atom.GetNeighbors()]
            if len(nbrs) != 1:
                continue
            rw.RemoveAtom(idx)
            try:
                new = rw.GetMol()
                Chem.SanitizeMol(new)
                cs = Chem.MolToSmiles(new)
            except Exception:
                continue
            if cs:
                kids.append({"smiles": cs, "edit": "strip_F", "parent": parent, "source": "hand_f"})
        # Strip aromatic Me (QED / MW trim) on benzo
        for smi, tag in _replace_substructs(
            parent,
            "[cH0]([CH3])",
            [("c", "strip_aromatic_Me")],
        ):
            # ReplaceSubstructs with bare c often fails; do explicit
            pass
        # Explicit Me strip on aromatic carbon
        patt = Chem.MolFromSmarts("[c:1][CH3]")
        if patt is not None and mol.HasSubstructMatch(patt):
            for match in mol.GetSubstructMatches(patt):
                rw = Chem.RWMol(mol)
                me_idx = match[1]
                rw.RemoveAtom(me_idx)
                try:
                    new = rw.GetMol()
                    Chem.SanitizeMol(new)
                    cs = Chem.MolToSmiles(new)
                except Exception:
                    continue
                if cs:
                    kids.append({"smiles": cs, "edit": "strip_ArMe", "parent": parent, "source": "hand_me"})
    return kids


def blend_cousin_motifs() -> list[dict]:
    """Manual hybrids: champ core/amide/F patterns × cousin cyclobutyl / aza.

    Wave-2 (post −10.588 plateau): keep more of the Me-cyclohexyl / F2 contact and
    lift QED via ArMe strip, single-F strip, oxetane/THP pendants, mild aza — prior
    double-shrink (drop both F + tiny ring) kept losing ~1–1.5 kcal F2.
    """
    hybrids = [
        # champ with cyclobutyl (cousin pendant)
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCC3)[C@H]21", "blend_cyclobutyl"),
        # champ with cyclopentyl
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCCC3)[C@H]21", "blend_cyclopentyl"),
        # champ with iPr
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C(C)C)[C@H]21", "blend_iPr"),
        # drop pyridine-F, keep benzo-F, cyclobutyl
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)cc4C=NN3C(=O)[C@@H](C3CCC3)[C@H]21", "blend_dropPyrF_cyclobutyl"),
        # drop benzo-F, keep pyridine-F, cyclobutyl
        ("Cc1cccc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCC3)[C@H]21", "blend_dropBzF_cyclobutyl"),
        # both F dropped, cyclobutyl (cousin-like + amide ring N pattern from champ carbon)
        ("Cc1cccc2c1C=NN1[C@@H]3c4ncc(C(N)=O)cc4C=NN3C(=O)[C@@H](C3CCC3)[C@H]21", "blend_noF_cyclobutyl"),
        # cousin cyclobutyl + benzo-F only
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)nc4C=NN3C(=O)[C@@H](C3CCC3)[C@H]21", "blend_cousinAza_benzoF"),
        # pose-near with cyclobutyl
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)cc4C=NN3C(=O)[C@@H](C3CCCC3)[C@H]21", "pose_near_cyclopentyl"),
        # cyclohexyl (no Me) both F
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCCCC3)[C@H]21", "blend_cyclohexyl"),
        # Et pendant
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](CC)[C@H]21", "blend_Et"),
        # --- wave-2: preserve F2, gentler QED lifts ---
        # strip benzo-ArMe, KEEP Me-cyclohexyl + both F (champ was Cc1cc(F)cc2…)
        ("Fc1ccc2c(c1)C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCC(C)CC3)[C@H]21", "w2_stripArMe_keepMeCyHx"),
        ("c1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCC(C)CC3)[C@H]21", "w2_stripArMe_alt"),
        # keep MeCyHx, strip only pyridine-F
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)cc4C=NN3C(=O)[C@@H](C3CCC(C)CC3)[C@H]21", "w2_dropPyrF_keepMeCyHx"),
        # keep MeCyHx, strip only benzo-F
        ("Cc1cccc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCC(C)CC3)[C@H]21", "w2_dropBzF_keepMeCyHx"),
        # strip ArMe + cyclopentyl (best prior F2 among shrinks was cyclopentyl)
        ("c1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCCC3)[C@H]21", "w2_stripArMe_cyclopentyl"),
        ("Fc1ccc2c(c1)C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCCC3)[C@H]21", "w2_stripArMe_cyclopentyl_v2"),
        # oxetane / THP pendants (QED-friendly polarity, keep both F)
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3COC3)[C@H]21", "w2_oxetane"),
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCOCC3)[C@H]21", "w2_THP"),
        # Cl for one F (often milder QED hit than dual-F)
        ("Cc1cc(Cl)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C3CCC(C)CC3)[C@H]21", "w2_BzCl_keepMeCyHx"),
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(Cl)c4C=NN3C(=O)[C@@H](C3CCC(C)CC3)[C@H]21", "w2_PyrCl_keepMeCyHx"),
        # cyclopentyl + drop only PyrF
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)cc4C=NN3C(=O)[C@@H](C3CCCC3)[C@H]21", "w2_cyclopentyl_dropPyrF"),
        # iPr + keep both F + strip ArMe
        ("c1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)c(F)c4C=NN3C(=O)[C@@H](C(C)C)[C@H]21", "w2_stripArMe_iPr"),
        # cousin aza + MeCyHx + benzo-F (hold more lipophilic contact)
        ("Cc1cc(F)cc2c1C=NN1[C@@H]3c4ncc(C(N)=O)nc4C=NN3C(=O)[C@@H](C3CCC(C)CC3)[C@H]21", "w2_cousinAza_MeCyHx_BzF"),
    ]
    out = []
    for smi, tag in hybrids:
        cs = _canon(smi)
        if cs:
            out.append({"smiles": cs, "edit": tag, "parent": CHAMP, "source": "blend"})
    return out


def tool_enumerate(parents: list[str], *, n_enum: int) -> list[dict]:
    kids: list[dict] = []
    try:
        from strategy_planner.enum_edits import enum_edits

        picks = enum_edits(
            elite_smiles=parents,
            n_children=n_enum,
            max_mw=MAX_MW,
            max_ha=MAX_HA,
            max_rot=MAX_ROT,
            max_depth=2,
            shrink_enabled=True,
            grow_enabled=False,  # QED-first: shrink only
            prefer_parents=parents,
        )
        for c in picks.children or []:
            kids.append(
                {
                    "smiles": c.smiles,
                    "edit": getattr(c, "edit", "enum_shrink"),
                    "parent": getattr(c, "parent", None),
                    "source": "enum_shrink",
                }
            )
    except Exception as exc:
        print(f"enum_edits failed: {type(exc).__name__}: {exc}", flush=True)
    try:
        from strategy_planner.aza_scan import aza_scan

        picks = aza_scan(
            parent_smiles=parents,
            n_children=max(16, n_enum // 4),
            max_mw=MAX_MW,
            max_ha=MAX_HA,
            max_rot=MAX_ROT,
        )
        for c in picks.children or []:
            kids.append(
                {
                    "smiles": c.smiles,
                    "edit": "aza",
                    "parent": getattr(c, "parent", None),
                    "source": "aza_scan",
                }
            )
    except Exception as exc:
        print(f"aza_scan failed: {type(exc).__name__}: {exc}", flush=True)
    try:
        from strategy_planner.halo_migrate import halo_migrate

        picks = halo_migrate(
            parent_smiles=parents,
            n_children=max(16, n_enum // 4),
            max_mw=MAX_MW,
            max_ha=MAX_HA,
            max_rot=MAX_ROT,
        )
        for c in picks.children or []:
            kids.append(
                {
                    "smiles": c.smiles,
                    "edit": "halo",
                    "parent": getattr(c, "parent", None),
                    "source": "halo_migrate",
                }
            )
    except Exception as exc:
        print(f"halo_migrate failed: {type(exc).__name__}: {exc}", flush=True)
    return kids


def dedupe_filter(rows: list[dict], *, qed_floor: float) -> list[dict]:
    seen: set[str] = set()
    out: list[dict] = []
    for r in rows:
        cs = _canon(r["smiles"])
        if not cs or cs in seen or not in_limit(cs):
            continue
        pr = props(cs)
        if pr["qed"] < qed_floor:
            continue
        seen.add(cs)
        out.append({**r, "smiles": cs, **pr})
    return out


def chemprop_pred_f(rows: list[dict]) -> list[dict]:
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
            f2 = float(val) if val is not None else 0.0
            r["chemprop_f2"] = f2
            r["pred_f"] = f2 + 10.0 * (1.0 - float(r["qed"]))
        rows.sort(key=lambda r: r.get("pred_f", 0.0))
    except Exception as exc:
        print(f"ChemProp failed ({type(exc).__name__}: {exc}); rank by -QED", flush=True)
        rows.sort(key=lambda r: -float(r.get("qed", 0.0)))
    return rows


def _dock_one(job: tuple) -> dict:
    i, row, work_root, seed, timeout = job
    work = Path(work_root) / f"mol_{i:04d}"
    work.mkdir(parents=True, exist_ok=True)
    (work / "meta.json").write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
    cached = work / "result.json"
    if cached.is_file():
        try:
            score = json.loads(cached.read_text(encoding="utf-8"))["measurement"]["score"]
            f2 = float(score)
            return {
                **row,
                "index": i,
                "f2": f2,
                "f": f2 + 10.0 * (1.0 - float(row["qed"])),
                "status": "cached",
            }
        except Exception:
            pass
    from workflow_controller.docking import DockstringDocker

    docker = DockstringDocker(
        target="F2", seed=seed, pH=7.4, num_cpus=1, timeout_seconds=timeout
    )
    t0 = time.monotonic()
    try:
        res = docker.dock(row["smiles"], work)
        f2 = float(res["measurement"]["score"])
        return {
            **row,
            "index": i,
            "f2": f2,
            "f": f2 + 10.0 * (1.0 - float(row["qed"])),
            "status": "ok",
            "elapsed": time.monotonic() - t0,
        }
    except Exception as exc:
        (work / "error.txt").write_text(
            f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}", encoding="utf-8"
        )
        return {
            **row,
            "index": i,
            "f2": None,
            "f": None,
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
        }


def dock_queue(queue: list[dict], *, work_root: Path, workers: int, seed: int, timeout: int, results_path: Path) -> list[dict]:
    work_root.mkdir(parents=True, exist_ok=True)
    jobs = [(i, row, str(work_root), seed, timeout) for i, row in enumerate(queue)]
    print(f"Docking {len(jobs)} with {workers} workers (seed={seed}) …", flush=True)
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
            if done % 5 == 0 or done == len(jobs):
                fs = [r["f"] for r in results if r.get("f") is not None]
                best = min(fs) if fs else None
                print(
                    f"  {done}/{len(jobs)} best_f={best} "
                    f"le11.5={sum(1 for x in fs if x <= -11.5)} "
                    f"t={time.monotonic() - t0:.0f}s",
                    flush=True,
                )
    return results


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", type=Path, default=_ROOT / "scripts" / "outputs" / "qed_first_sar_champ")
    ap.add_argument("--n-enum", type=int, default=120)
    ap.add_argument(
        "--qed-floor",
        type=float,
        default=0.68,
        help="Keep children with QED ≥ floor before docking (champ is ~0.689)",
    )
    ap.add_argument("--dock-top", type=int, default=48)
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--skip-dock", action="store_true")
    args = ap.parse_args()

    out = args.out_dir if args.out_dir.is_absolute() else _ROOT / args.out_dir
    out.mkdir(parents=True, exist_ok=True)

    parents = [p for p in (_canon(CHAMP), _canon(COUSIN), _canon(POSE_NEAR)) if p]
    print("Parents:", flush=True)
    for p in parents:
        print(f"  {props(p)} {p}", flush=True)

    library: list[dict] = []
    library.extend(blend_cousin_motifs())
    library.extend(hand_crafted_alkyl_and_f(parents))
    library.extend(tool_enumerate(parents, n_enum=args.n_enum))
    # always include parents for baseline re-dock
    for p, tag in ((CHAMP, "parent_champ"), (COUSIN, "parent_cousin"), (POSE_NEAR, "parent_pose_near")):
        cs = _canon(p)
        if cs:
            library.append({"smiles": cs, "edit": tag, "parent": cs, "source": "parent"})

    filtered = dedupe_filter(library, qed_floor=args.qed_floor)
    print(f"Library raw={len(library)} after QED≥{args.qed_floor}/limits={len(filtered)}", flush=True)
    ranked = chemprop_pred_f(filtered)
    (out / "library_ranked.json").write_text(json.dumps(ranked, indent=2) + "\n", encoding="utf-8")

    # Always keep parents in the dock queue; prefer wave-2 / QED≥0.78, else best pred_f
    parent_smiles = {_canon(CHAMP), _canon(COUSIN), _canon(POSE_NEAR)} - {None}
    parents_rows = [r for r in ranked if r["smiles"] in parent_smiles]
    wave2 = [
        r for r in ranked
        if str(r.get("edit", "")).startswith("w2_") and r["smiles"] not in parent_smiles
    ]
    prefer = [
        r for r in ranked
        if r["qed"] >= 0.78 and r["smiles"] not in parent_smiles
        and not str(r.get("edit", "")).startswith("w2_")
    ]
    rest = [
        r for r in ranked
        if r["qed"] < 0.78 and r["smiles"] not in parent_smiles
        and not str(r.get("edit", "")).startswith("w2_")
    ]
    queue: list[dict] = []
    seen_q: set[str] = set()
    for r in parents_rows + wave2 + prefer + rest:
        if r["smiles"] in seen_q:
            continue
        seen_q.add(r["smiles"])
        queue.append(r)
        if len(queue) >= args.dock_top:
            break
    print(
        f"Dock queue {len(queue)} (QED≥0.78: {sum(1 for r in queue if r['qed'] >= 0.78)}); "
        f"best pred_f={queue[0].get('pred_f') if queue else None}",
        flush=True,
    )
    (out / "dock_queue.json").write_text(json.dumps(queue, indent=2) + "\n", encoding="utf-8")

    if args.skip_dock:
        print("Skipping dock (--skip-dock)", flush=True)
        return 0

    results = dock_queue(
        queue,
        work_root=out / "docking",
        workers=args.workers,
        seed=args.seed,
        timeout=args.timeout,
        results_path=out / "results.jsonl",
    )
    ok = [r for r in results if r.get("f") is not None]
    ok.sort(key=lambda r: r["f"])
    summary = {
        "n_docked": len(ok),
        "n_failed": sum(1 for r in results if r.get("status") == "failed"),
        "best_f": ok[0]["f"] if ok else None,
        "best": ok[0] if ok else None,
        "hits_le_11_5": [r for r in ok if r["f"] <= -11.5],
        "top10": ok[:10],
        "note_dockstring_minus_11_6": (
            "Dockstring seed score -11.6 is raw F2; objective f = -7.70 (QED 0.61)."
        ),
    }
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print("\n=== TOP by live f ===", flush=True)
    for r in ok[:10]:
        print(
            f"  f={r['f']:.3f} F2={r['f2']:.2f} QED={r['qed']:.3f} "
            f"{r.get('edit')} {r['smiles']}",
            flush=True,
        )
    if summary["hits_le_11_5"]:
        print(f"\n*** HIT f≤−11.5: {len(summary['hits_le_11_5'])} molecules ***", flush=True)
    else:
        best = summary["best_f"]
        print(f"\nNo f≤−11.5 yet; best_f={best}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
