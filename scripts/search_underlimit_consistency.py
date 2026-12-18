"""Run fresh Underlimit campaigns until one policy hits the target three times in a row."""
from __future__ import annotations

import argparse
import fcntl
import re
from uuid import uuid4

import supervise_f2_campaigns as supervisor


TARGET = -13.6
REQUIRED_STREAK = 3
RUN_PREFIX = "team_f2_dockstring_underlimit_v1"
STATE_PATH = supervisor.ROOT / "logs" / "underlimit_consistency_state.json"
# Start with the early scaffold cap from the prior -13.9 campaign.
EARLY_CAP_WINDOWS = (8, 16, 0)


def run_campaign(record):
    run_id = record["run_id"]
    run_dir = supervisor.ROOT / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    control_path = run_dir / "campaign_supervision.json"
    control = supervisor.read_json(control_path, {})
    control.update(underlimit_followup=True, stop_at_objective=TARGET)
    if "round_seed" in record:
        control["round_seed"] = record["round_seed"]
        if record["early_cap_window"] and "scaffold_cap_through_round" not in control:
            control.update(scaffold_cap=2, scaffold_cap_through_round=record["early_cap_window"])
    supervisor.write_json(control_path, control)

    try:
        supervisor.run_campaign(run_id, supervisor.UNDERLIMIT_CONFIG)
    except supervisor.CampaignRecoveryError as exc:
        record["error"] = str(exc)

    rid, _, _, _ = supervisor.checkpoint(run_dir)
    record["last_round"] = rid
    while rid > 0:
        metrics = supervisor.read_json(supervisor.round_dir(run_dir, rid) / "round_metrics.json", {})
        if metrics.get("best_dock_in_run") is not None:
            record["best"] = metrics["best_dock_in_run"]
            break
        rid -= 1
    marker = supervisor.read_json(run_dir / "target_hit.json")
    if marker:
        from workflow_controller.f2_target import verify_f2_target

        if marker.get("run_id") != run_id or marker.get("target") != TARGET:
            raise RuntimeError(f"Target marker does not match {run_id}")
        hit_round = marker["round_id"]
        if not 1 <= hit_round <= supervisor.ROUND_LIMIT:
            raise RuntimeError(f"Target marker is outside the campaign budget for {run_id}")
        hit = verify_f2_target(run_dir, hit_round, TARGET, qed_pen=False)
        if not hit:
            raise RuntimeError(f"Target marker for {run_id} failed measurement verification")
        record["hit"] = hit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resume-run-id", help="Finish this existing run before counting fresh campaigns")
    args = parser.parse_args()
    if args.resume_run_id:
        if not re.fullmatch(rf"{RUN_PREFIX}_[0-9a-f]{{12}}", args.resume_run_id):
            parser.error("--resume-run-id must be an Underlimit run ID")
        if not (supervisor.ROOT / "runs" / args.resume_run_id / "state.sqlite").is_file():
            parser.error("--resume-run-id requires a saved checkpoint")

    with (STATE_PATH.parent / ".f2-campaign-supervisor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        state = supervisor.read_json(STATE_PATH, {})
        if not state:
            state = {"streak": 0, "policy": 0, "runs": []}
            if args.resume_run_id:
                state["active"] = {"run_id": args.resume_run_id, "counts": False}
        while state["streak"] < REQUIRED_STREAK:
            if "active" not in state:
                token = uuid4().hex[:12]
                state["active"] = {
                    "run_id": f"{RUN_PREFIX}_{token}",
                    "counts": True,
                    "round_seed": int(token[:8], 16) & 0x7fff_ffff,
                    "early_cap_window": EARLY_CAP_WINDOWS[state["policy"]],
                }
            record = state["active"]
            supervisor.write_json(STATE_PATH, state)
            supervisor.note(f"Underlimit {record['run_id']}: target {TARGET}, streak {state['streak']}/{REQUIRED_STREAK}.")
            run_campaign(record)
            if record["counts"]:
                if record.get("hit"):
                    state["streak"] += 1
                else:
                    state["streak"] = 0
                    state["policy"] = (state["policy"] + 1) % len(EARLY_CAP_WINDOWS)
            state["runs"].append(state.pop("active"))
            supervisor.write_json(STATE_PATH, state)
            supervisor.note(f"{record['run_id']} best {record.get('best')}, "
                            f"verified {bool(record.get('hit'))}, streak {state['streak']}/{REQUIRED_STREAK}.")
            if all(run.get("error") for run in state["runs"][-3:]) and len(state["runs"]) >= 3:
                raise RuntimeError("Three consecutive campaigns exhausted recovery. See the run log.")
        supervisor.note(f"Underlimit reached {TARGET} in {REQUIRED_STREAK} consecutive fresh campaigns.")


if __name__ == "__main__":
    main()
