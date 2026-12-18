#!/usr/bin/env python3
"""Dock a JSON list of {smiles,...} records with DOCKSTRING F2."""

from __future__ import annotations

import argparse
import json
import sys
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def dock_one(args: tuple) -> dict:
    i, row, work_root, target, seed, ph, num_cpus, timeout = args
    work = Path(work_root) / f"mol_{i:04d}"
    work.mkdir(parents=True, exist_ok=True)
    (work / "meta.json").write_text(json.dumps(row, indent=2) + "\n", encoding="utf-8")
    if (work / "result.json").is_file():
        try:
            score = json.loads((work / "result.json").read_text(encoding="utf-8"))[
                "measurement"
            ]["score"]
            return {**row, "index": i, "score": float(score), "status": "cached"}
        except Exception:
            pass
    from workflow_controller.docking import DockstringDocker

    docker = DockstringDocker(
        target=target, seed=seed, pH=ph, num_cpus=num_cpus, timeout_seconds=timeout
    )
    try:
        res = docker.dock(row["smiles"], work)
        return {
            **row,
            "index": i,
            "score": float(res["measurement"]["score"]),
            "status": "ok",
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
        }


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--queue", type=Path, required=True)
    p.add_argument("--out-dir", type=Path, required=True)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--seed", type=int, default=974528263,
                   help="Vina seed (DOCKSTRING dataset default)")
    p.add_argument("--timeout", type=int, default=300)
    args = p.parse_args()

    queue = json.loads(args.queue.read_text(encoding="utf-8"))
    if args.limit:
        queue = queue[: args.limit]
    out = args.out_dir if args.out_dir.is_absolute() else _ROOT / args.out_dir
    work_root = out / "docking"
    work_root.mkdir(parents=True, exist_ok=True)
    results_path = out / "results.jsonl"
    summary_path = out / "summary.json"

    jobs = [
        (i, row, str(work_root), "F2", args.seed, 7.4, 1, args.timeout)
        for i, row in enumerate(queue)
    ]
    print(f"docking {len(jobs)} with {args.workers} threads …", flush=True)
    results: list[dict] = []
    hit = None
    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=args.workers) as ex:
        futs = {ex.submit(dock_one, job): job[0] for job in jobs}
        done = 0
        with results_path.open("w", encoding="utf-8") as fh:
            for fut in as_completed(futs):
                rec = fut.result()
                results.append(rec)
                fh.write(json.dumps(rec) + "\n")
                fh.flush()
                done += 1
                score = rec.get("score")
                if score is not None and score <= -14.0:
                    hit = rec
                    print(f"\n*** HIT ≤−14: {score} {rec['smiles']} ***\n", flush=True)
                if done % 5 == 0 or done == len(jobs) or hit:
                    scores = [r["score"] for r in results if r.get("score") is not None]
                    best = min(scores) if scores else None
                    print(
                        f"  {done}/{len(jobs)} best={best} "
                        f"le135={sum(1 for s in scores if s <= -13.5)} "
                        f"le14={sum(1 for s in scores if s <= -14)} "
                        f"t={time.monotonic() - t0:.0f}s",
                        flush=True,
                    )

    scores = [r["score"] for r in results if r.get("score") is not None]
    top = sorted(
        [r for r in results if r.get("score") is not None], key=lambda r: r["score"]
    )[:20]
    summary = {
        "n": len(results),
        "ok": sum(1 for r in results if r.get("status") in {"ok", "cached"}),
        "failed": sum(1 for r in results if r.get("status") == "failed"),
        "best": min(scores) if scores else None,
        "le_135": sum(1 for s in scores if s <= -13.5),
        "le_14": sum(1 for s in scores if s <= -14),
        "hit_14": (
            {k: hit.get(k) for k in ("score", "smiles", "kind", "mw", "ha")}
            if hit
            else None
        ),
        "elapsed_seconds": time.monotonic() - t0,
        "top_hits": [
            {
                k: h.get(k)
                for k in ("score", "smiles", "kind", "seed_score", "mw", "ha", "depth")
            }
            for h in top
        ],
    }
    summary_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({k: summary[k] for k in summary if k != "top_hits"}, indent=2))
    for h in summary["top_hits"][:12]:
        print(
            f"  {h['score']} kind={h.get('kind')} "
            f"seed={h.get('seed_score')} {h['smiles'][:65]}"
        )
    return 0 if summary["le_14"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
