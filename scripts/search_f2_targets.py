"""Repeat fresh 100-round F2 campaigns until both measured targets are verified."""
from __future__ import annotations

import fcntl
import json
from pathlib import Path
from uuid import uuid4

import supervise_f2_campaigns as supervisor

GOALS = {
    "qed_pen": ("team_f2_qed_pen_ablation_fresh_v1", supervisor.QED_CONFIG, -12.5),
    "underlimit": ("team_f2_dockstring_underlimit_v1", supervisor.UNDERLIMIT_CONFIG, -15.0),
}
ROOT = supervisor.ROOT
STATE_PATH = ROOT / "logs" / "f2_target_search_state.json"


def new_record(prefix, attempts):
    return {"run_id": f"{prefix}_{uuid4().hex[:12]}", "attempt": attempts}


def start_or_resume(kind, state):
    prefix, config, target = GOALS[kind]
    entry = state.setdefault(kind, {"attempts": 0, "runs": []})
    if entry.get("hit"):
        return
    record = entry.get("active")
    if not record:
        entry["attempts"] += 1
        record = new_record(prefix, entry["attempts"])
        entry["active"] = record
        supervisor.write_json(STATE_PATH, state)
    run_id = record["run_id"]
    run_dir = ROOT / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    control_path = run_dir / "campaign_supervision.json"
    if not control_path.is_file():
        control = {"stop_at_objective": target}
        # Vary one early selection parameter between fresh attempts.
        # Keep the same Dockstring seed portfolio and docking calculation settings.
        if (record["attempt"] - 1) % 2 == 0:
            control.update(scaffold_cap=3 if kind == "qed_pen" else 2,
                           scaffold_cap_through_round=8)
        supervisor.write_json(control_path, control)

    supervisor.note(f"{kind} attempt {record['attempt']} ({run_id}), target {target}.")
    supervisor.run_campaign(run_id, config)
    rid, status, _, _ = supervisor.checkpoint(run_dir)
    hit = supervisor.read_json(run_dir / "target_hit.json")
    if hit:
        from workflow_controller.f2_target import verify_f2_target

        if hit.get("run_id") != run_id or hit.get("target") != target:
            raise RuntimeError(f"Target marker does not match campaign {run_id}")
        hit = verify_f2_target(run_dir, hit["round_id"], target, qed_pen=kind == "qed_pen")
        if not hit:
            raise RuntimeError(f"Target marker for {run_id} failed measurement verification")
        entry["hit"] = hit
        supervisor.note(f"{kind} target achieved: {hit['objective']:.6f} at round {hit['round_id']}.")
    elif rid != supervisor.ROUND_LIMIT or not supervisor.is_finished(run_dir, rid, status):
        raise RuntimeError(f"{run_id} stopped early without a verified target")
    metrics = supervisor.read_json(supervisor.round_dir(run_dir, rid) / "round_metrics.json", {})
    record["last_round"] = rid
    record["best"] = (
        metrics.get("best_objective_in_run") if kind == "qed_pen" else metrics.get("best_dock_in_run")
    )
    entry["runs"].append(record)
    entry.pop("active")
    supervisor.write_json(STATE_PATH, state)


def main():
    # Share the original supervisor lock so only one campaign manager owns the runners.
    with (ROOT / "logs" / ".f2-campaign-supervisor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = supervisor.read_json(STATE_PATH, {})
        if not state:
            state = {kind: {"attempts": 0, "runs": []} for kind in GOALS}
        while any(not state[kind].get("hit") for kind in GOALS):
            # Resume a previously started campaign before rotating to the other goal.
            order = sorted(GOALS, key=lambda kind: (
                not bool(state[kind].get("active")), state[kind]["attempts"]
            ))
            start_or_resume(next(kind for kind in order if not state[kind].get("hit")), state)
        supervisor.note("Both F2 targets are verified.")


if __name__ == "__main__":
    main()
