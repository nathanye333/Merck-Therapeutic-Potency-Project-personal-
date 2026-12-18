"""Refresh locked component source hashes after a bugfix so a run can resume.

Usage:
  python scripts/_patch_run_manifest_bugfix.py \\
    --run-dir runs/team_f2_qed_pen_ablation_fresh_v1_7c55f93a65d7 \\
    --config configs/team-planner-critic-f2-qed-pen-ablation-fresh.json
  # then with --apply
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from workflow_controller.state import encode


def _walk_diff(old: object, new: object, *, path: str = "") -> list[tuple[str, str, str]]:
    changes: list[tuple[str, str, str]] = []
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(set(old) | set(new)):
            p = f"{path}.{key}" if path else str(key)
            if str(key).endswith("_sha256") and key in old and key in new:
                if old[key] != new[key]:
                    changes.append((p, str(old[key]), str(new[key])))
            elif key in old and key in new:
                changes.extend(_walk_diff(old[key], new[key], path=p))
    return changes


def _apply_hashes(old: object, new: object) -> object:
    if isinstance(old, dict) and isinstance(new, dict):
        out = dict(old)
        for key, val in new.items():
            if str(key).endswith("_sha256") and key in out:
                out[key] = val
            elif key in out:
                out[key] = _apply_hashes(out[key], val)
        return out
    return old


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()

    run_dir = args.run_dir.resolve()
    db_path = run_dir / "state.sqlite"
    if not db_path.is_file():
        raise SystemExit(f"missing {db_path}")

    from workflow_controller.__main__ import load_config

    _config, components, _root = load_config(args.config.resolve())
    signatures = components.signatures()

    con = sqlite3.connect(str(db_path))
    try:
        row = con.execute("SELECT manifest FROM run WHERE id=1").fetchone()
        if not row:
            raise SystemExit("run table empty")
        manifest = json.loads(row[0])
        old_comps = manifest.get("components") or {}
        changes = _walk_diff(old_comps, signatures)
        print(f"run={run_dir.name}")
        if not changes:
            print("no hash differences; resume should already work")
            return 0
        for path, before, after in changes:
            print(f"  {path}")
            print(f"    old={before}")
            print(f"    new={after}")
        if not args.apply:
            print("dry-run only; re-run with --apply to write")
            return 0
        manifest["components"] = _apply_hashes(old_comps, signatures)
        con.execute("DELETE FROM run_round_limit_extensions")
        con.execute("UPDATE run SET manifest=? WHERE id=1", (encode(manifest),))
        con.commit()
        note = run_dir / "manifest_bugfix_note.json"
        note.write_text(
            json.dumps(
                {
                    "reason": (
                        "selector skip invalid_smiles + selfies Murcko gate bugfix; "
                        "component hashes refreshed to resume"
                    ),
                    "changes": [
                        {"path": p, "old": o, "new": n} for p, o, n in changes
                    ],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"applied; wrote {note.name}")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
