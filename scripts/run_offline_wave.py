#!/usr/bin/env python3
"""Run a named LE-gap offline wave (pose-guided) outside the team planner.

Examples:
  # Expansion-only (no docking) — schema / chemistry smoke check:
  python scripts/run_offline_wave.py --recipe ha37_contract --dry-run

  # Live dock with promote into seeds:
  python scripts/run_offline_wave.py \\
    --recipe cl_pyridazine_net_ha0 \\
    --dock-budget 48 --workers 4 \\
    --seeds-file configs/seeds-le155-focus153.json \\
    --out-dir scripts/outputs/wave_cl_pyridazine
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from meta_harness.offline_wave import (  # noqa: E402
    RECIPE_NAMES,
    run_offline_wave,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Named pose-guided offline wave for −15.5 gaps")
    parser.add_argument(
        "--recipe",
        required=True,
        choices=sorted(RECIPE_NAMES),
        help="Coded wave recipe (meta may only select among these)",
    )
    parser.add_argument("--dock-budget", type=int, default=48)
    parser.add_argument("--max-depth", type=int, default=2)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--promote-threshold", type=float, default=-15.2)
    parser.add_argument("--min-shared-contacts", type=int, default=3)
    parser.add_argument("--seed", type=int, default=974528263)
    parser.add_argument("--parents-file", type=Path, help="Optional override parents JSON")
    parser.add_argument(
        "--seeds-file",
        type=Path,
        help="If set, merge promoted elites into this seeds JSON",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=None,
        help="Artifact directory (default: scripts/outputs/offline_wave_<recipe>)",
    )
    parser.add_argument(
        "--history",
        type=Path,
        default=None,
        help="Queue-hash history JSONL (default: <out-dir.parent>/wave_queue_hashes.jsonl)",
    )
    parser.add_argument(
        "--prior-waves",
        type=Path,
        nargs="*",
        default=None,
        help=(
            "Prior offline_wave artifact dirs whose docked SMILES are banned. "
            "Default: none (does NOT scan scripts/outputs siblings)."
        ),
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bypass identical-queue dedup",
    )
    parser.add_argument(
        "--no-chemprop",
        action="store_true",
        help="Skip ChemProp ranking (dock expand order as-is, still capped by --dock-budget)",
    )
    parser.add_argument(
        "--pose-reports",
        action="store_true",
        help="Write ProLIF pose_report.json after each dock (slow; off by default)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Expand (+ optional ChemProp) only; skip docking",
    )
    args = parser.parse_args(argv)

    out_dir = args.out_dir or (_ROOT / "scripts" / "outputs" / f"offline_wave_{args.recipe}")
    wave = {
        "recipe": args.recipe,
        "dock_budget": args.dock_budget,
        "max_depth": args.max_depth,
        "workers": args.workers,
        "promote_threshold": args.promote_threshold,
        "min_shared_contacts": args.min_shared_contacts,
        "seed": args.seed,
        "dry_run": bool(args.dry_run),
        "force": bool(args.force),
        "use_chemprop": not bool(args.no_chemprop),
        "write_pose_reports": bool(args.pose_reports),
    }
    if args.parents_file is not None:
        wave["parents_file"] = str(args.parents_file)

    result = run_offline_wave(
        wave,
        out_dir=out_dir,
        seeds_path=args.seeds_file,
        history_path=args.history,
        prior_wave_dirs=list(args.prior_waves) if args.prior_waves else [],
    )
    print(json.dumps({
        "status": result.get("status"),
        "recipe": args.recipe,
        "n_candidates": result.get("n_candidates"),
        "n_candidates_after_ban": result.get("n_candidates_after_ban"),
        "filter_stats": result.get("filter_stats"),
        "n_dock_queue": result.get("n_dock_queue"),
        "queue_hash": result.get("queue_hash"),
        "n_docked": result.get("n_docked"),
        "best_dock": result.get("best_dock"),
        "n_promoted": result.get("n_promoted"),
        "n_success_le155": result.get("n_success_le155"),
        "edit_counts": result.get("edit_counts"),
        "out_dir": str(out_dir),
        "seeds_merge": result.get("seeds_merge"),
    }, indent=2, default=str))
    return 0 if result.get("status") in {"completed", "dry_run", "skipped_duplicate", "empty_queue"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
