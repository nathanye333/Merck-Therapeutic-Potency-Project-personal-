#!/usr/bin/env python3
"""Re-dock never-docked skipped candidates from past runs (ε-greedy ground truth).

Collects eligible+predicted molecules that were not selected and never completed a
dock in the given runs, docks them with DOCKSTRING F2, and writes scores so we can
ask whether ε-greedy would have found strong binders.

Example:
  python scripts/redock_skipped_for_epsilon.py --workers 4
  python scripts/redock_skipped_for_epsilon.py --limit 80 --prefer-strong-pred
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _docked_smiles(run_dirs: list[Path]) -> set[str]:
    out: set[str] = set()
    for run in run_dirs:
        db = run / "state.sqlite"
        if not db.is_file():
            continue
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        for status, payload in con.execute("select status, payload from attempts"):
            if status != "completed" or not payload:
                continue
            data = json.loads(payload)
            smi = data.get("canonical_smiles")
            if smi:
                out.add(smi)
        con.close()
    return out


def collect_skips(run_dirs: list[Path]) -> list[dict]:
    docked = _docked_smiles(run_dirs)
    seen: set[str] = set()
    rows: list[dict] = []
    for run in run_dirs:
        for path in sorted(run.glob("round_*/candidates.json")):
            rid = int(path.parent.name.split("_")[1])
            for row in json.loads(path.read_text(encoding="utf-8")):
                if not row.get("eligible") or row.get("selected"):
                    continue
                pred = row.get("prediction")
                if isinstance(pred, dict):
                    pred = pred.get("score")
                if pred is None:
                    continue
                smi = row.get("canonical_smiles")
                if not smi or smi in docked or smi in seen:
                    continue
                seen.add(smi)
                rows.append(
                    {
                        "smiles": smi,
                        "pred": float(pred),
                        "candidate_id": row.get("candidate_id"),
                        "run": run.name,
                        "round_id": rid,
                    }
                )
    rows.sort(key=lambda r: (r["pred"], r["smiles"]))
    return rows


def _dock_one(args: tuple) -> dict:
    """Worker: dock one SMILES into work_dir. Must be top-level for pickling."""
    idx, smiles, work_root, target, seed, ph, num_cpus, timeout = args
    work = Path(work_root) / f"mol_{idx:04d}"
    work.mkdir(parents=True, exist_ok=True)
    meta_path = work / "meta.json"
    result_path = work / "result.json"
    # Resume if complete.
    if result_path.is_file() and meta_path.is_file():
        try:
            prev = json.loads(result_path.read_text(encoding="utf-8"))
            score = (prev.get("measurement") or {}).get("score")
            if score is not None:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                return {
                    "index": idx,
                    "smiles": smiles,
                    "status": "cached",
                    "score": float(score),
                    **{k: meta.get(k) for k in ("pred", "candidate_id", "run", "round_id")},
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


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runs",
        type=Path,
        nargs="+",
        default=[
            _ROOT / "runs" / "team_f2_beat_vina_hard_44b95aee49b7",
            _ROOT / "runs" / "team_f2_beat_vina_hard_11554d4b8b6c",
        ],
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=_ROOT / "scripts" / "outputs" / "redock_skipped_epsilon",
    )
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--num-cpus", type=int, default=1, help="CPUs per dock job")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument("--limit", type=int, default=0, help="0 = all")
    parser.add_argument(
        "--prefer-strong-pred",
        action="store_true",
        help="With --limit, take strongest ChemProp first (most negative)",
    )
    parser.add_argument("--seed", type=int, default=974528263,
                        help="Vina seed (DOCKSTRING dataset default)")
    args = parser.parse_args()

    runs = [p if p.is_absolute() else _ROOT / p for p in args.runs]
    runs = [p for p in runs if p.is_dir()]
    skips = collect_skips(runs)
    print(f"never-docked unique skips: {len(skips)}")
    if args.limit and args.limit < len(skips):
        if args.prefer_strong_pred:
            skips = skips[: args.limit]  # already sorted by pred ascending
        else:
            # Stratify: half strongest pred, half random from remainder.
            import random

            rng = random.Random(args.seed)
            n_strong = args.limit // 2
            strong = skips[:n_strong]
            rest = skips[n_strong:]
            rng.shuffle(rest)
            skips = strong + rest[: args.limit - n_strong]
            skips.sort(key=lambda r: r["pred"])
        print(f"limited to {len(skips)}")

    out_dir = args.out_dir if args.out_dir.is_absolute() else _ROOT / args.out_dir
    work_root = out_dir / "docking"
    work_root.mkdir(parents=True, exist_ok=True)
    manifest_path = out_dir / "manifest.json"
    results_path = out_dir / "results.jsonl"
    summary_path = out_dir / "summary.json"

    # Persist meta next to each workdir for resume.
    jobs = []
    for i, row in enumerate(skips):
        work = work_root / f"mol_{i:04d}"
        work.mkdir(parents=True, exist_ok=True)
        (work / "meta.json").write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
        jobs.append(
            (
                i,
                row["smiles"],
                str(work_root),
                "F2",
                args.seed,
                7.4,
                args.num_cpus,
                args.timeout,
            )
        )

    manifest_path.write_text(
        json.dumps({"n": len(jobs), "runs": [str(r) for r in runs], "skips": skips}, indent=2)
        + "\n",
        encoding="utf-8",
    )

    results: list[dict] = []
    t0 = time.monotonic()
    print(f"docking {len(jobs)} molecules with {args.workers} workers …")
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(_dock_one, job): job[0] for job in jobs}
        done = 0
        with results_path.open("w", encoding="utf-8") as fh:
            for fut in as_completed(futs):
                rec = fut.result()
                # merge meta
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
                if done % 10 == 0 or done == len(jobs):
                    ok = sum(1 for r in results if r.get("status") in {"ok", "cached"})
                    scores = [r["score"] for r in results if r.get("score") is not None]
                    best = min(scores) if scores else None
                    print(
                        f"  {done}/{len(jobs)}  ok={ok}  best={best}  "
                        f"elapsed={time.monotonic()-t0:.0f}s",
                        flush=True,
                    )

    scores = [r["score"] for r in results if r.get("score") is not None]
    summary = {
        "n": len(results),
        "ok": sum(1 for r in results if r.get("status") in {"ok", "cached"}),
        "failed": sum(1 for r in results if r.get("status") == "failed"),
        "mean": sum(scores) / len(scores) if scores else None,
        "best": min(scores) if scores else None,
        "median": sorted(scores)[len(scores) // 2] if scores else None,
        "le_12": sum(1 for s in scores if s <= -12),
        "le_13": sum(1 for s in scores if s <= -13),
        "le_136": sum(1 for s in scores if s <= -13.6),
        "le_137": sum(1 for s in scores if s <= -13.7),
        "elapsed_seconds": time.monotonic() - t0,
        "out_dir": str(out_dir),
    }
    # top hits
    hits = sorted(
        [r for r in results if r.get("score") is not None], key=lambda r: r["score"]
    )[:30]
    summary["top_hits"] = [
        {
            "score": h["score"],
            "pred": h.get("pred"),
            "smiles": h["smiles"],
            "run": h.get("run"),
            "round_id": h.get("round_id"),
            "candidate_id": h.get("candidate_id"),
        }
        for h in hits
    ]
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
