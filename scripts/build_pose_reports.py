#!/usr/bin/env python3
"""Backfill pose_report.json for docking workdirs under a run.

Example:
  python scripts/build_pose_reports.py --run-dir runs/team_f2_beat_vina_hard_11554d4b8b6c
  python scripts/build_pose_reports.py --run-dir runs/... --force --limit 20
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_ROOT / "src"))

from docking_selection.pose_report import backfill_run_pose_reports  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--run-dir",
        type=Path,
        required=True,
        help="Run directory containing docking/<cache_key>/poses.sdf",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Rebuild reports even when pose_report.json already exists",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Max docking workdirs to process (for smoke tests)",
    )
    args = parser.parse_args()
    run_dir = args.run_dir.resolve()
    if not run_dir.is_dir():
        print(f"run dir not found: {run_dir}", file=sys.stderr)
        return 1
    stats = backfill_run_pose_reports(run_dir, force=args.force, limit=args.limit)
    print(
        f"scanned={stats['scanned']} written={stats['written']} "
        f"skipped={stats['skipped']} failed={stats['failed']}"
    )
    return 0 if stats["failed"] == 0 or stats["written"] > 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
