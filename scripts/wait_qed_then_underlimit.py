"""Launch a fresh Underlimit campaign after the specified QED-pen runner finishes."""
from __future__ import annotations

import argparse
import fcntl
import json
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
QED_CONFIG = "team-planner-critic-f2-qed-pen-ablation-fresh.json"
UNDERLIMIT_CONFIG = "team-planner-critic-f2-dockstring-underlimit.json"


def process_args(path: Path) -> list[str]:
    try:
        return path.read_bytes().decode(errors="replace").split("\0")
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        return []


def is_runner(args: list[str], config: str) -> bool:
    return any(Path(arg).name == "run_rounds.py" for arg in args) and any(
        Path(arg).name == config for arg in args
    )


def completed_round(run_dir: Path) -> tuple[int, str]:
    report_path = run_dir / "multi_round_report.json"
    if not report_path.is_file():
        raise SystemExit("QED-pen exited without its final report. Underlimit was not launched.")
    report = json.loads(report_path.read_text())
    with sqlite3.connect((run_dir / "state.sqlite").as_uri() + "?mode=ro", uri=True) as db:
        latest, status = db.execute("SELECT id,status FROM rounds ORDER BY id DESC LIMIT 1").fetchone()
    history = report.get("history") or []
    if (
        report.get("run_id") != run_dir.name
        or not history
        or history[-1].get("round_id") != latest
        or status not in {"completed", "completed_with_errors", "no_candidates"}
    ):
        raise SystemExit("QED-pen's final report and saved checkpoint do not confirm completion.")
    interrupt = report.get("interrupt") or {}
    if interrupt.get("reason") == "rsi" and interrupt.get("round_id") == latest:
        return latest, "configured RSI stop"
    if latest == 100:
        return latest, "round limit"
    raise SystemExit("QED-pen exited before either configured stop. Underlimit was not launched.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("qed_pid", type=int)
    parser.add_argument("qed_run_id")
    args = parser.parse_args()
    if (
        Path(args.qed_run_id).name != args.qed_run_id
        or not args.qed_run_id.startswith("team_f2_qed_pen_ablation_fresh_v1_")
        or args.qed_pid < 1
    ):
        parser.error("Expected a positive QED-pen runner PID and its run ID.")
    qed_dir = ROOT / "runs" / args.qed_run_id
    if not (qed_dir / "state.sqlite").is_file():
        parser.error("QED-pen's run database was not found.")
    proc = Path("/proc") / str(args.qed_pid) / "cmdline"
    initial = process_args(proc)
    if any(initial) and not is_runner(initial, QED_CONFIG):
        parser.error("PID belongs to a different process.")

    # Hold the lock through the launched run so a second poller cannot duplicate it.
    with (ROOT / "logs" / ".underlimit-after-qed.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("An Underlimit handoff is already queued.") from None
        print(f"Waiting for QED-pen {args.qed_run_id} (PID {args.qed_pid}).", flush=True)
        while is_runner(process_args(proc), QED_CONFIG):
            time.sleep(30)

        round_id, reason = completed_round(qed_dir)
        proc_entries = list(Path("/proc").glob("[0-9]*/cmdline"))
        if any(is_runner(process_args(path), QED_CONFIG) for path in proc_entries):
            raise SystemExit("A QED-pen runner is active. Underlimit was not launched.")
        if any(is_runner(process_args(path), UNDERLIMIT_CONFIG) for path in proc_entries):
            raise SystemExit("Underlimit is already active. No duplicate was launched.")

        print(f"QED-pen finished at round {round_id} ({reason}). Launching Underlimit.", flush=True)
        result = subprocess.run(
            [
                sys.executable, "-u", "scripts/run_rounds.py",
                "--config", f"configs/{UNDERLIMIT_CONFIG}",
                "--rounds", "100", "--env-file", ".env",
            ],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            check=False,
        )
        print(f"Underlimit exit status {result.returncode}.", flush=True)
        return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
