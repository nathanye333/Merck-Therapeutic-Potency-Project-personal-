"""Resume an audit blocked locally before dispatch, preserving its original record."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3

from . import critic_investigation as ci, critic_tools as ct, critic_trace as ledger
from .state import digest, encode, file_hash, now, run_lock, write_json


def prepare(db, iid, config):
    config = ct.settings(config)
    sources = ledger.rows(db, "SELECT * FROM critic_investigations WHERE investigation_id=?", (iid,))
    if len(sources) != 1:
        raise ValueError("Source investigation not found")
    source = sources[0]
    saved = json.loads(source["snapshot"])
    for name, expected in saved["implementation"].items():
        if file_hash(Path(ci.__file__).with_name(name + ".py")) != expected:
            raise ValueError("Source implementation changed; audit resume requires the original implementation")
    allowed = {"max_audit_input_bytes", "max_total_tokens", "auditor"}
    if any(config[k] != saved["config"][k] for k in config.keys() - allowed):
        raise ValueError("Audit resume may change only audit capacity and token reservation limits")
    if config["auditor"]["model"] != saved["config"]["auditor"]["model"]:
        raise ValueError("Audit resume cannot change the Evaluator model")
    if config["auditor"]["max_output_tokens"] < saved["config"]["auditor"]["max_output_tokens"]:
        raise ValueError("Audit resume cannot reduce the output allowance")
    if any(config[k] < saved["config"][k] for k in allowed - {"auditor"}):
        raise ValueError("Audit resume cannot reduce limits")
    prior = []
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='critic_audit_resumptions'").fetchone():
        prior = ledger.rows(db, "SELECT * FROM critic_audit_resumptions WHERE investigation_id=?", (iid,))
    if prior:
        plan = json.loads(prior[0]["plan"])
        if plan["config"] != config or plan["source_sha256"] != digest(source):
            raise ValueError("Audit resumption identity changed")
        return plan
    original = ledger.rows(db, "SELECT * FROM critic_audits WHERE investigation_id=?", (iid,))
    if len(original) != 1 or original[0]["status"] != "incomplete" or original[0]["reason"] not in {"input_size_limit", "token_budget"}:
        raise ValueError("Only an audit blocked by a local limit can resume")
    if any(c["role"] == "evaluator" for c in ledger.calls_for(db, iid)):
        raise ValueError("An audit request was already dispatched; it must not be retried")
    final = json.loads(source["final_report"]) if source["final_report"] else None
    checks = ci.automatic_checks(db, iid, saved, final)
    if source["status"] != "completed" or checks["execution_status"] != "passed":
        raise ValueError("Audit resume requires a complete Critic with passing execution checks")
    if checks != json.loads(source["checks"]):
        raise ValueError("Saved execution checks differ from reconstructed checks")
    packet = ci.audit_packet(saved, final, ledger.compact_trace(db, iid), checks,
                             {k: source[k] for k in ("status", "stop_reason")})
    options = config["auditor"]
    from .critic_audit_wire import pack
    req = ci.request(ci.auditor.SYSTEM, pack({"schema": ci.auditor.response_schema(packet["final_report"]), **packet}), options["model"], options["max_output_tokens"], compact=True)
    ci.auditor.validate_live_request(req, packet)
    blocked = ci.Recorder(db, iid, config).can_dispatch(req, audit=True)
    if blocked:
        raise ValueError("Audit still blocked: " + blocked)
    return {"investigation_id": iid, "source_sha256": digest(source), "original_audit": original[0],
            "original_config": saved["config"], "config": config, "request": req,
            "request_sha256": digest(req), "input_bytes": ci.input_size(req), "maximum_new_requests": 1}


def run(db, iid, directory, config, *, client=None, env_file=None):
    directory = Path(directory)
    with run_lock(directory.parent):
        plan = prepare(db, iid, config)
        source = ledger.rows(db, "SELECT * FROM critic_investigations WHERE investigation_id=?", (iid,))[0]
        if source["mode"] != "live" and client is None:
            raise ValueError("Offline source requires an offline client")
        destination = directory / "audit_resumptions" / iid
        write_json(destination / "plan.json", plan)
        db.execute("""CREATE TABLE IF NOT EXISTS critic_audit_resumptions (
            investigation_id TEXT PRIMARY KEY, plan TEXT NOT NULL, created_at TEXT NOT NULL)""")
        with db:
            prior = db.execute("SELECT 1 FROM critic_audit_resumptions WHERE investigation_id=?", (iid,)).fetchone()
            if not prior:
                # Archive and remove the blocked placeholder in one transaction.
                # The original Critic, requests, and scientific rows remain untouched.
                db.execute("INSERT INTO critic_audit_resumptions VALUES (?,?,?)", (iid, encode(plan), now()))
                db.execute("DELETE FROM critic_audits WHERE investigation_id=?", (iid,))
        saved = json.loads(source["snapshot"])
        saved["config"] = plan["config"]
        final, checks = json.loads(source["final_report"]), json.loads(source["checks"])
        recorder = ci.Recorder(db, iid, plan["config"], client=client, env_file=env_file)
        ci._audit(db, iid, saved, recorder, final, checks)
        result = ci.export(db, iid, directory)
        write_json(destination / "result.json", result)
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--investigation", required=True)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    config = json.loads(args.config.read_text())["evaluation"]["investigation"]
    path = args.database.resolve()
    with sqlite3.connect(path.as_uri() + ("?mode=rw" if args.execute else "?mode=ro"), uri=True) as db:
        source = ledger.rows(db, "SELECT round_id FROM critic_investigations WHERE investigation_id=?", (args.investigation,))
        if len(source) != 1:
            raise ValueError("Source investigation not found")
        directory = path.parent / f"round_{source[0]['round_id']:03d}"
        if args.execute:
            result = run(db, args.investigation, directory, config)
        else:
            plan = prepare(db, args.investigation, config)
            preview = directory / "audit_resumptions" / args.investigation / "preview.json"
            write_json(preview, plan)
            result = {"preview": str(preview), "input_bytes": plan["input_bytes"], "maximum_new_requests": 1}
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
