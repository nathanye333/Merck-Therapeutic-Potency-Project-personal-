#!/usr/bin/env python3
"""Merge prior run backtrack archives into data/f2_global_backtrack.json.

Example:
  python3 scripts/harvest_global_backtrack.py
  python3 scripts/harvest_global_backtrack.py --runs-glob 'runs/team_f2_planner_critic_*/backtrack_archive.json'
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

from strategy_planner.backtrack_archive import (  # noqa: E402
    DEFAULT_GLOBAL_MAX_SIZE,
    default_global_backtrack_path,
    harvest_archives_into_global,
)


def _planner_knobs(config_path: Path | None) -> dict:
    defaults = {
        "backtrack_score_threshold": -11.0,
        "backtrack_max_similarity": 0.55,
        "backtrack_max_per_scaffold": 1,
        "global_backtrack_max_size": DEFAULT_GLOBAL_MAX_SIZE,
    }
    if config_path is None or not config_path.is_file():
        return defaults
    data = json.loads(config_path.read_text(encoding="utf-8"))
    planner = data.get("planner") or {}
    return {
        "backtrack_score_threshold": float(
            planner.get("backtrack_score_threshold", defaults["backtrack_score_threshold"])
        ),
        "backtrack_max_similarity": float(
            planner.get("backtrack_max_similarity", defaults["backtrack_max_similarity"])
        ),
        "backtrack_max_per_scaffold": int(
            planner.get("backtrack_max_per_scaffold", defaults["backtrack_max_per_scaffold"])
        ),
        "global_backtrack_max_size": int(
            planner.get("global_backtrack_max_size", defaults["global_backtrack_max_size"])
        ),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runs-glob",
        default="runs/**/backtrack_archive.json",
        help="Glob (relative to repo root) of run-level archives to harvest",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Output global archive path (default: data/f2_global_backtrack.json)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=_ROOT / "configs" / "team-planner-critic.json",
    )
    args = parser.parse_args()
    knobs = _planner_knobs(args.config)
    out = args.out or default_global_backtrack_path(_ROOT)
    paths = sorted(
        p
        for p in _ROOT.glob(args.runs_glob)
        if p.is_file() and p.name == "backtrack_archive.json"
    )
    # Prefer run-level archives (…/run_id/backtrack_archive.json), skip round copies.
    run_level = [p for p in paths if p.parent.parent.name == "runs" or p.parent.name.startswith("team_")]
    # Keep unique by parent run dir: exactly one level under runs/
    preferred: list[Path] = []
    seen_runs: set[Path] = set()
    for path in paths:
        # runs/<run_id>/backtrack_archive.json
        if path.parent.parent.resolve() == (_ROOT / "runs").resolve():
            run_dir = path.parent
            if run_dir in seen_runs:
                continue
            seen_runs.add(run_dir)
            preferred.append(path)
    if not preferred:
        preferred = run_level or paths

    archive = harvest_archives_into_global(
        preferred,
        out,
        score_threshold=knobs["backtrack_score_threshold"],
        max_similarity=knobs["backtrack_max_similarity"],
        max_per_scaffold=knobs["backtrack_max_per_scaffold"],
        max_size=knobs["global_backtrack_max_size"],
    )
    print(
        json.dumps(
            {
                "out": str(out),
                "sources": len(preferred),
                "members": len(archive.members),
                "best": archive.members[0].score if archive.members else None,
                "worst": archive.members[-1].score if archive.members else None,
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
