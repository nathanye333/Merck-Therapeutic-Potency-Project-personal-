#!/usr/bin/env python3
"""Rebuild backtrack_archive.json from completed round docking rankings.

Example:
  python scripts/backfill_backtrack_archive.py \\
    --run-dir runs/team_f2_planner_critic_d4912e0cdbd2 \\
    --config configs/team-planner-critic.json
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
    ARCHIVE_FILE,
    records_from_analysis_ranking,
    update_backtrack_archive,
    write_backtrack_archive,
)


def _load_json(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _planner_settings(config_path: Path | None) -> dict:
    defaults = {
        "backtrack_score_threshold": -11.0,
        "backtrack_max_similarity": 0.55,
        "backtrack_max_per_scaffold": 1,
        "backtrack_max_size": 32,
    }
    if config_path is None or not config_path.is_file():
        return defaults
    data = _load_json(config_path) or {}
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
        "backtrack_max_size": int(
            planner.get("backtrack_max_size", defaults["backtrack_max_size"])
        ),
    }


def _records_from_docking_csv(path: Path) -> list[dict]:
    import csv

    rows: list[dict] = []
    if not path.is_file():
        return rows
    with path.open(encoding="utf-8", newline="") as handle:
        for row in csv.DictReader(handle):
            if (row.get("status") or "").strip() != "completed":
                continue
            raw = row.get("measurement") or ""
            try:
                meas = json.loads(raw) if raw.startswith("{") else {}
            except json.JSONDecodeError:
                meas = {}
            score = meas.get("score")
            smiles = row.get("canonical_smiles")
            cid = row.get("candidate_id")
            if score is None or not smiles or not cid:
                continue
            rows.append({
                "candidate_id": cid,
                "smiles": smiles,
                "score": float(score),
            })
    return rows


def backfill_run(run_dir: Path, *, settings: dict) -> dict:
    archive = None
    n_rounds = 0
    direction = "minimize"
    for round_dir in sorted(run_dir.glob("round_*")):
        if not round_dir.is_dir():
            continue
        try:
            round_id = int(round_dir.name.split("_")[1])
        except (IndexError, ValueError):
            continue
        analysis = _load_json(round_dir / "docking_analysis.json")
        if analysis:
            endpoint = analysis.get("endpoint") or {}
            direction = endpoint.get("direction") or direction
            records = records_from_analysis_ranking(analysis)
        else:
            records = _records_from_docking_csv(round_dir / "docking_results.csv")
        if not records:
            continue
        archive = update_backtrack_archive(
            archive,
            records,
            round_id=round_id,
            score_threshold=settings["backtrack_score_threshold"],
            max_similarity=settings["backtrack_max_similarity"],
            max_per_scaffold=settings["backtrack_max_per_scaffold"],
            max_size=settings["backtrack_max_size"],
            direction=direction,
        )
        write_backtrack_archive(round_dir / ARCHIVE_FILE, archive)
        n_rounds += 1

    if archive is None:
        return {"run_dir": str(run_dir), "n_rounds": 0, "n_members": 0}

    write_backtrack_archive(run_dir / ARCHIVE_FILE, archive)
    return {
        "run_dir": str(run_dir),
        "n_rounds": n_rounds,
        "n_members": len(archive.members),
        "best": archive.members[0].score if archive.members else None,
        "scaffolds": len({m.scaffold for m in archive.members if m.scaffold}),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--run-dir",
        action="append",
        type=Path,
        help="Run directory to backfill (repeatable). Default: recent planner/argatroban runs.",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=_ROOT / "configs" / "team-planner-critic.json",
        help="Config for archive knobs",
    )
    parser.add_argument(
        "--runs-root",
        type=Path,
        default=_ROOT / "runs",
        help="Used when --run-dir is omitted",
    )
    args = parser.parse_args()
    settings = _planner_settings(args.config)

    run_dirs = list(args.run_dir or [])
    if not run_dirs:
        root = args.runs_root
        for pattern in (
            "team_f2_planner_critic_*",
            "team_f2_argatroban_*",
        ):
            run_dirs.extend(sorted(root.glob(pattern)))

    if not run_dirs:
        print("No run directories found.", file=sys.stderr)
        return 1

    for run_dir in run_dirs:
        if not run_dir.is_dir():
            print(f"skip missing: {run_dir}", file=sys.stderr)
            continue
        summary = backfill_run(run_dir.resolve(), settings=settings)
        print(
            f"{Path(summary['run_dir']).name}: "
            f"rounds={summary['n_rounds']} members={summary['n_members']} "
            f"scaffolds={summary.get('scaffolds')} best={summary.get('best')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
