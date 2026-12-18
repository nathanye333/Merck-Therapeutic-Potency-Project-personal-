#!/usr/bin/env python3
"""Apply a human-approved meta suggestion into a new team config.

Example:
  python scripts/apply_meta_suggestion.py \\
    --series team_f2_le155_focus153 \\
    --suggestion-id t01_abcd1234_planner_objective_prompt \\
    --out configs/meta_trials/team_f2_le155_focus153_prompt_t01.json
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

from meta_harness.patch import SUGGESTION_PATHS, set_dotted_path  # noqa: E402
from meta_harness.preflight import rebase_config_paths  # noqa: E402
from workflow_controller.__main__ import load_config  # noqa: E402
from workflow_controller.state import write_json  # noqa: E402

META_ROOT = _ROOT / "meta"
META_TRIALS_DIR = _ROOT / "configs" / "meta_trials"


def _load_suggestion(series: str, suggestion_id: str) -> dict:
    path = META_ROOT / series / "suggestions.jsonl"
    if not path.is_file():
        raise FileNotFoundError(f"no suggestions log at {path}")
    matches = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        row = json.loads(line)
        if row.get("id") == suggestion_id:
            matches.append(row)
    if not matches:
        raise KeyError(f"suggestion id not found: {suggestion_id}")
    return matches[-1]


def apply_suggestion(
    *,
    series: str,
    suggestion_id: str,
    config_path: Path | None,
    out_path: Path | None,
    env_file: Path | None,
    run_id_suffix: str | None,
) -> Path:
    suggestion = _load_suggestion(series, suggestion_id)
    path = suggestion.get("path")
    if path not in SUGGESTION_PATHS:
        raise ValueError(f"refusing non-suggestion path: {path!r}")

    source = Path(config_path or suggestion.get("champion_config") or "")
    if not source.is_file():
        raise FileNotFoundError(f"champion config not found: {source}")

    config = json.loads(source.read_text(encoding="utf-8"))
    patched = set_dotted_path(config, path, suggestion["proposed"])

    round_block = patched.setdefault("round", {})
    if isinstance(round_block, dict):
        base = str(round_block.get("run_id") or series).split("_meta_")[0]
        suffix = run_id_suffix or suggestion_id.replace(".", "_")[:24]
        round_block["run_id"] = f"{base}_sug_{suffix}"
        round_block["round_id"] = 1

    if out_path is None:
        META_TRIALS_DIR.mkdir(parents=True, exist_ok=True)
        out_path = META_TRIALS_DIR / f"{series}_{suggestion_id}.json"
    else:
        out_path = out_path if out_path.is_absolute() else (_ROOT / out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

    rebase_config_paths(
        patched,
        src_dir=source.resolve().parent,
        dest_dir=out_path.parent,
    )
    write_json(out_path, patched)
    load_config(out_path, env_file)

    # Mark suggestion applied in a side log (append-only; original line stays).
    applied_log = META_ROOT / series / "suggestions_applied.jsonl"
    with applied_log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({
            "id": suggestion_id,
            "path": path,
            "out_config": str(out_path),
            "source_config": str(source),
        }) + "\n")

    return out_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Apply a pending meta suggestion (human-reviewed) into a new config."
    )
    parser.add_argument("--series", required=True, help="meta/<series>/ directory name")
    parser.add_argument("--suggestion-id", required=True, help="id from suggestions.jsonl")
    parser.add_argument(
        "--config",
        type=Path,
        help="Base config to patch (default: champion_config recorded on the suggestion)",
    )
    parser.add_argument("--out", type=Path, help="Output team JSON path")
    parser.add_argument("--env-file", type=Path, help="Optional dotenv for load_config validation")
    parser.add_argument("--run-id-suffix", help="Optional suffix for round.run_id")
    args = parser.parse_args(argv)

    out = apply_suggestion(
        series=args.series,
        suggestion_id=args.suggestion_id,
        config_path=args.config,
        out_path=args.out,
        env_file=args.env_file,
        run_id_suffix=args.run_id_suffix,
    )
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
