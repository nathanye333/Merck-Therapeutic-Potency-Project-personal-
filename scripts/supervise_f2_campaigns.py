"""Run the two existing F2 campaigns to their shared round limit, sequentially."""
from __future__ import annotations

import fcntl
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

from wait_qed_then_underlimit import (
    QED_CONFIG, ROOT, UNDERLIMIT_CONFIG, is_runner, process_args,
)

ROUND_LIMIT = 100
FINAL_STATUSES = {"completed", "completed_with_errors", "no_candidates"}
ROUND_REPORTS = ("round_metrics.json", "docking_analysis.json", "elites.json")
TIMEOUT_ERRORS = {"TimeoutError", "APITimeoutError"}
CAMPAIGNS = (
    ("team_f2_qed_pen_ablation_fresh_v1_25f975e4be5d", QED_CONFIG),
    ("team_f2_dockstring_underlimit_v1_d863f498002b", UNDERLIMIT_CONFIG),
)


def note(message):
    print(f"[supervisor] {message}", flush=True)


def read_json(path, fallback=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return fallback


def write_json(path, value):
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temp.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def round_dir(run_dir, rid):
    return run_dir / f"round_{rid:03d}"


def checkpoint(run_dir):
    db_file = run_dir / "state.sqlite"
    if not db_file.is_file():
        return 1, "pending", None, 0
    with sqlite3.connect(db_file.as_uri() + "?mode=ro", uri=True, timeout=5) as db:
        row = db.execute("SELECT id,status FROM rounds ORDER BY id DESC LIMIT 1").fetchone()
        if row is None:
            return 1, "pending", None, 0
        rid, status = row
        planning = db.execute(
            "SELECT status FROM stages WHERE round_id=? AND name='planning'", (rid,)
        ).fetchone()
        event = db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
    return rid, status, planning[0] if planning else None, event


def has_round_reports(run_dir, rid):
    return all((round_dir(run_dir, rid) / name).is_file() for name in ROUND_REPORTS)


def is_finished(run_dir, rid, status):
    return status in FINAL_STATUSES and has_round_reports(run_dir, rid)


def resume_round(run_dir, rid, status):
    first = rid + 1 if is_finished(run_dir, rid, status) else rid
    while first > 1 and not has_round_reports(run_dir, first - 1):
        first -= 1
    return first


class CampaignRecoveryError(RuntimeError):
    """A runner exhausted its checkpoint recovery attempts."""


def had_timeout(path):
    rec = read_json(path, {})
    return rec.get("error_type") in TIMEOUT_ERRORS


def plan_interrupted(directory):
    return any(
        not request.with_name("response.json").is_file()
        for request in (directory / "planning").glob("attempt_*/request.json")
    )


def apply_health_controls(run_dir, completed, active_round, control):
    directory = round_dir(run_dir, completed)
    plan_timed_out = any(had_timeout(p) for p in (directory / "planning").glob("attempt_*/error.json"))
    workers = {
        p.parent.parent.name for p in (directory / "generation").glob("worker_*/attempt_*/error.json")
        if had_timeout(p)
    }
    changed = False
    if plan_timed_out:
        until = min(ROUND_LIMIT, active_round + 2)
        if control.get("rules_only_through_round", 0) < until:
            control["rules_only_through_round"] = until
            note(f"{run_dir.name} r{completed}: planner timeout. Rules-only planning through r{until}.")
            changed = True
    if len(workers) >= 4:
        until = min(ROUND_LIMIT, active_round + 2)
        if control.get("reduced_workers_through_round", 0) < until:
            control["reduced_workers_through_round"] = until
            note(f"{run_dir.name} r{completed}: {len(workers)} designers timed out. Four-worker limit through r{until}.")
            changed = True
    return changed


def recent_qed_parents(run_dir, completed, incumbent, tried):
    from docking_selection.fingerprints import Fingerprinter

    fingerprint = Fingerprinter()
    rows = []
    for rid in range(max(1, completed - 4), completed + 1):
        report = read_json(round_dir(run_dir, rid) / "docking_analysis.json", {})
        rows.extend(
            (row["score"], row["smiles"]) for row in report.get("ranking", [])
            if isinstance(row.get("score"), (int, float)) and row.get("smiles")
        )
    seen_scaffolds = set()
    parents = []
    for score, smiles in sorted(rows):
        try:
            scaffold = fingerprint.scaffold(smiles, generic=True)
        except (RuntimeError, ValueError):
            continue
        if score <= incumbent + 1e-6:
            if scaffold:
                seen_scaffolds.add(scaffold)
            continue
        if score > incumbent + 0.8 or smiles in tried or not scaffold or scaffold in seen_scaffolds:
            continue
        seen_scaffolds.add(scaffold)
        parents.append(smiles)
        if len(parents) == 2:
            break
    return parents


def apply_plateau_control(run_dir, completed, active_round, metrics, control, is_qed):
    rsi = (metrics.get("potency") or {}).get("rounds_since_improvement") or 0
    if rsi < 5 or active_round >= ROUND_LIMIT:
        return False
    if completed - control.get("last_intervention_round", 0) < 5:
        return False
    existing = read_json(run_dir / "campaign_adjustment.json", {})
    if int(existing.get("last_round") or 0) > completed:
        return False

    first = active_round + 1
    last = min(ROUND_LIMIT, active_round + 3)
    analysis = read_json(round_dir(run_dir, completed) / "docking_analysis.json", {})
    best_this_round = (analysis.get("improvement", {}).get("best_this_round") or {}).get("score")
    incumbent = metrics.get("best_objective_in_run" if is_qed else "best_dock_in_run")
    if (
        isinstance(best_this_round, (float, int)) and incumbent is not None
        and best_this_round <= incumbent + 0.4 and control.get("last_policy") != "lineage_deepen"
    ):
        control.update(
            last_policy="lineage_deepen", scaffold_cap=4 if is_qed else 3,
            scaffold_cap_through_round=last, lineage_deepen_through_round=last,
            last_intervention_round=completed, last_intervention_rsi=rsi,
        )
        note(f"{run_dir.name} r{completed}: measured near-miss. Deepening its neighborhood through r{last}.")
        return True
    if is_qed:
        incumbent = metrics.get("best_objective_in_run")
        if incumbent is None:
            return False
        tried = set(control.get("probed_parents", []))
        parents = recent_qed_parents(run_dir, completed, incumbent, tried)
        if parents:
            recovery_path = run_dir / "qed_recovery.json"
            recovery = read_json(recovery_path, {"parents": []})
            rows = [row for row in recovery.get("parents", []) if row.get("smiles") not in parents]
            recovery["parents"] = [
                {"smiles": parent, "ttl": last - active_round, "reason": f"supervised_qed_focus_r{first}"}
                for parent in parents
            ] + rows
            write_json(recovery_path, recovery)
            control["probed_parents"] = sorted(tried | set(parents))
            control.update(scaffold_cap=3, scaffold_cap_through_round=last)
            note(f"{run_dir.name} r{completed}: testing {len(parents)} alternate measured parents for three rounds.")
        elif rsi >= 8 and control.get("last_policy") != "qed_scout":
            write_json(run_dir / "campaign_adjustment.json", {
                "policy": "qed_scout", "first_round": first, "last_round": last,
                "baseline_objective": incumbent,
            })
            control["last_policy"] = "qed_scout"
            note(f"{run_dir.name} r{completed}: no competitive alternate parent. Bounded scout through r{last}.")
        else:
            return False
        if parents:
            control["last_policy"] = "qed_focus"
    elif control.get("last_policy") == "enum_parent_mix":
        control.update(last_policy="wider_scaffold_sample", scaffold_cap=2, scaffold_cap_through_round=last)
        note(f"{run_dir.name} r{completed}: testing two candidates per scaffold through r{last}.")
    else:
        write_json(run_dir / "campaign_adjustment.json", {
            "policy": "enum_parent_mix", "first_round": first, "last_round": last,
        })
        control["last_policy"] = "enum_parent_mix"
        note(f"{run_dir.name} r{completed}: testing a shrink slot and split-parent enum through r{last}.")
    control["last_intervention_round"] = completed
    control["last_intervention_rsi"] = rsi
    return True


def run_campaign(run_id, config):
    run_dir = ROOT / "runs" / run_id
    control_path = run_dir / "campaign_supervision.json"
    control = read_json(control_path, {})
    observed = set()
    plateau_checked = set()
    for attempt in range(3):
        if read_json(run_dir / "target_hit.json"):
            note(f"{run_id} reached its verified objective.")
            return
        rid, status, planning, last_event = checkpoint(run_dir)
        finished = is_finished(run_dir, rid, status)
        if rid == ROUND_LIMIT and finished:
            note(f"{run_id} finished all {ROUND_LIMIT} rounds.")
            return
        first = resume_round(run_dir, rid, status)
        interrupted_workers = {
            request.parent.parent.name
            for request in (round_dir(run_dir, rid) / "generation").glob("worker_*/attempt_*/request.json")
            if not request.with_name("response.json").exists()
            and not request.with_name("error.json").exists()
        }
        if not finished and len(interrupted_workers) >= 4:
            control["reduced_workers_through_round"] = max(
                control.get("reduced_workers_through_round", 0), min(ROUND_LIMIT, first + 1)
            )
            note(f"{run_id} r{first}: {len(interrupted_workers)} unresolved designer calls; using four workers.")
            write_json(control_path, control)
        if not finished and planning != "completed" and plan_interrupted(round_dir(run_dir, rid)):
            control["rules_only_through_round"] = max(
                control.get("rules_only_through_round", 0), min(ROUND_LIMIT, first + 1)
            )
            note(f"{run_id} r{first}: leaving unresolved planner calls recorded and resuming with rules.")
            write_json(control_path, control)
        processes = Path("/proc").glob("[0-9]*/cmdline")
        if any(
            is_runner(args, QED_CONFIG) or is_runner(args, UNDERLIMIT_CONFIG)
            for args in (process_args(path) for path in processes)
        ):
            raise RuntimeError("An F2 campaign runner is already active")
        child = subprocess.Popen(
            [sys.executable, "-u", "scripts/run_rounds.py", "--config", f"configs/{config}",
             "--run-id", run_id, "--start-round", str(first),
             "--rounds", str(ROUND_LIMIT + 1 - first), "--env-file", ".env"],
            cwd=ROOT, stdin=subprocess.DEVNULL, start_new_session=True,
        )
        note(f"{run_id}: PID {child.pid}, rounds {first}?{ROUND_LIMIT}.")
        last_progress = time.monotonic()
        while child.poll() is None:
            time.sleep(15)
            try:
                rid, status, planning, event = checkpoint(run_dir)
                if event != last_event:
                    last_event, last_progress = event, time.monotonic()
                elif time.monotonic() - last_progress >= 900:
                    note(f"{run_id} r{rid}: no workflow events for 15 minutes. Recovering the checkpoint.")
                    if child.poll() is None:
                        os.killpg(child.pid, signal.SIGTERM)
                    try:
                        child.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        os.killpg(child.pid, signal.SIGKILL)
                        child.wait()
                    break
                metrics_path = round_dir(run_dir, rid) / "round_metrics.json"
                completed = rid if metrics_path.is_file() else rid - 1
                if completed < first:
                    continue
                metrics = read_json(round_dir(run_dir, completed) / "round_metrics.json")
                if not metrics:
                    continue
                changed = False
                if completed not in observed:
                    observed.add(completed)
                    score = metrics.get("best_objective_in_run", metrics.get("best_dock_in_run"))
                    note(f"{run_id} r{completed}: best objective {score}, RSI {(metrics.get('potency') or {}).get('rounds_since_improvement')}.")
                    changed = apply_health_controls(run_dir, completed, rid, control)
                if planning == "completed" and completed not in plateau_checked:
                    plateau_checked.add(completed)
                    changed = apply_plateau_control(
                        run_dir, completed, rid, metrics, control, config == QED_CONFIG
                    ) or changed
                if changed:
                    write_json(control_path, control)
            except (OSError, sqlite3.OperationalError) as exc:
                note(f"Transient checkpoint read failure: {type(exc).__name__}; will poll again.")
        if read_json(run_dir / "target_hit.json"):
            note(f"{run_id} reached its verified objective.")
            return
        rid, status, _, _ = checkpoint(run_dir)
        if rid == ROUND_LIMIT and is_finished(run_dir, rid, status):
            note(f"{run_id} finished all {ROUND_LIMIT} rounds.")
            return
        note(f"{run_id} exited ({child.returncode}) at r{rid}; recovery attempt {attempt + 1} of 3.")
        if attempt < 2:
            time.sleep(30)
    raise CampaignRecoveryError(f"{run_id} could not reach round {ROUND_LIMIT} after bounded retries")


def main():
    with (ROOT / "logs" / ".f2-campaign-supervisor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for run_id, config in CAMPAIGNS:
            run_campaign(run_id, config)


if __name__ == "__main__":
    main()
