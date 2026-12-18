#!/usr/bin/env python3
"""Re-dock SMILES across multiple Vina seeds; report mean/std/min/max.

Example:
  python scripts/verify_vina_seeds.py \\
    --smiles-json scripts/outputs/le142_enum_dock/top_hits.json \\
    --seeds 42,5,1,7,13,99 --workers 6
"""

from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import Descriptors, Lipinski

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _canon(smi: str) -> str | None:
    mol = Chem.MolFromSmiles(smi)
    return Chem.MolToSmiles(mol) if mol else None


def props(smi: str) -> dict:
    mol = Chem.MolFromSmiles(smi)
    assert mol is not None
    return {
        "mw": round(Descriptors.MolWt(mol), 2),
        "ha": mol.GetNumHeavyAtoms(),
        "rot": Lipinski.NumRotatableBonds(mol),
    }


def dock_one(job: tuple) -> dict:
    smi, seed, work_root, timeout = job
    safe = "".join(c if c.isalnum() else "_" for c in smi)[:48]
    work = Path(work_root) / f"seed{seed}_{safe}"
    work.mkdir(parents=True, exist_ok=True)
    cached = work / "result.json"
    if cached.is_file():
        try:
            score = json.loads(cached.read_text(encoding="utf-8"))["measurement"]["score"]
            return {"smiles": smi, "seed": seed, "score": float(score), "status": "cached"}
        except Exception:
            pass
    from workflow_controller.docking import DockstringDocker

    docker = DockstringDocker(target="F2", seed=seed, pH=7.4, num_cpus=1, timeout_seconds=timeout)
    t0 = time.monotonic()
    try:
        res = docker.dock(smi, work)
        return {
            "smiles": smi,
            "seed": seed,
            "score": float(res["measurement"]["score"]),
            "status": "ok",
            "elapsed": time.monotonic() - t0,
        }
    except Exception as exc:
        (work / "error.txt").write_text(
            f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}", encoding="utf-8"
        )
        return {
            "smiles": smi,
            "seed": seed,
            "score": None,
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
        }


def load_smiles(args) -> list[dict]:
    rows: list[dict] = []
    if args.smiles:
        for s in args.smiles:
            can = _canon(s)
            if can:
                rows.append({"smiles": can})
    if args.smiles_json:
        data = json.loads(args.smiles_json.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "top_hits" in data:
            data = data["top_hits"]
        if isinstance(data, dict) and "smiles" in data:
            data = [data]
        for m in data:
            if isinstance(m, str):
                can = _canon(m)
                if can:
                    rows.append({"smiles": can})
            elif isinstance(m, dict) and m.get("smiles"):
                can = _canon(m["smiles"])
                if can:
                    rows.append({**m, "smiles": can})
    # unique preserve order
    seen = set()
    out = []
    for r in rows:
        if r["smiles"] in seen:
            continue
        seen.add(r["smiles"])
        out.append(r)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--smiles", nargs="*", default=[])
    ap.add_argument("--smiles-json", type=Path, default=None)
    ap.add_argument(
        "--seeds",
        type=str,
        default="974528263,42,5,1,7,13",
        help="Comma-separated Vina seeds; first should be DOCKSTRING default",
    )
    ap.add_argument("--out-dir", type=Path, default=_ROOT / "scripts" / "outputs" / "vina_seed_verify")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--timeout", type=int, default=300)
    ap.add_argument("--top-n", type=int, default=8, help="If JSON has many hits, verify first N by score")
    args = ap.parse_args()

    seeds = [int(x) for x in args.seeds.split(",") if x.strip()]
    rows = load_smiles(args)
    if not rows:
        raise SystemExit("No SMILES provided")
    if any(r.get("score") is not None for r in rows):
        rows = sorted(rows, key=lambda r: (r.get("score") is None, r.get("score") or 0))[: args.top_n]
    else:
        rows = rows[: args.top_n]

    out = args.out_dir if args.out_dir.is_absolute() else _ROOT / args.out_dir
    out.mkdir(parents=True, exist_ok=True)
    work = out / "docking"
    print(f"verifying {len(rows)} molecules × {len(seeds)} seeds = {len(rows)*len(seeds)} docks", flush=True)

    jobs = [(r["smiles"], seed, str(work), args.timeout) for r in rows for seed in seeds]
    results = []
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(dock_one, job): job for job in jobs}
        done = 0
        for fut in as_completed(futs):
            rec = fut.result()
            results.append(rec)
            done += 1
            if done % 5 == 0 or done == len(jobs):
                print(f"  {done}/{len(jobs)} t={time.monotonic()-t0:.0f}s", flush=True)

    by_smi: dict[str, list] = {}
    for r in results:
        by_smi.setdefault(r["smiles"], []).append(r)

    report = []
    for r0 in rows:
        smi = r0["smiles"]
        scored = [x for x in by_smi.get(smi, []) if x.get("score") is not None]
        scored.sort(key=lambda x: x["seed"])
        vals = [x["score"] for x in scored]
        entry = {
            "smiles": smi,
            "ref_score_seed42": r0.get("score"),
            **props(smi),
            "n_ok": len(vals),
            "scores_by_seed": {str(x["seed"]): x["score"] for x in scored},
            "mean": statistics.mean(vals) if vals else None,
            "stdev": statistics.stdev(vals) if len(vals) > 1 else 0.0,
            "min": min(vals) if vals else None,
            "max": max(vals) if vals else None,
            "seed42": next((x["score"] for x in scored if x["seed"] == 42), None),
        }
        report.append(entry)

    report.sort(key=lambda e: (e["mean"] is None, e["mean"] if e["mean"] is not None else 0))
    (out / "results.jsonl").write_text(
        "\n".join(json.dumps(r) for r in results) + "\n", encoding="utf-8"
    )
    (out / "summary.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print("\n===== MULTI-SEED VINA VERIFY =====", flush=True)
    print(f"seeds={seeds}", flush=True)
    for i, e in enumerate(report, 1):
        seed_str = " ".join(f"s{s}={e['scores_by_seed'].get(str(s), 'NA')}" for s in seeds)
        print(
            f"{i}. mean={e['mean']:.2f} ± {e['stdev']:.2f}  "
            f"min={e['min']:.2f} max={e['max']:.2f}  "
            f"mw={e['mw']} ha={e['ha']} rot={e['rot']}",
            flush=True,
        )
        print(f"   {seed_str}", flush=True)
        print(f"   {e['smiles']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
