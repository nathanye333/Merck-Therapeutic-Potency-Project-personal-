"""An explicitly requested new audit attempt; prior requests/results remain immutable."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3

from . import critic_investigation as ci, critic_auditor as auditor, critic_trace as ledger, critic_tools as ct
from .critic_audit_wire import pack
from .state import digest, encode, file_hash, now, run_lock, write_json


def source_digest(source):
    return digest({k: source[k] for k in ("investigation_id", "evaluation_id", "round_id", "mode", "status",
                                        "stop_reason", "snapshot", "final_report", "checks")})


def ensure_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS critic_reaudits (
            audit_id TEXT PRIMARY KEY, investigation_id TEXT NOT NULL, attempt_name TEXT NOT NULL,
            mode TEXT NOT NULL, source_sha256 TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
            verdict TEXT, payload TEXT, plan TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            UNIQUE(investigation_id,attempt_name));
        CREATE TABLE IF NOT EXISTS critic_reaudit_calls (
            call_id TEXT PRIMARY KEY, audit_id TEXT NOT NULL, step_number INTEGER NOT NULL,
            role TEXT NOT NULL, phase TEXT NOT NULL, status TEXT NOT NULL, request TEXT NOT NULL,
            response TEXT, validated TEXT, error_type TEXT, input_reservation INTEGER NOT NULL,
            max_output_tokens INTEGER NOT NULL, input_tokens INTEGER, output_tokens INTEGER,
            total_tokens INTEGER, usage_status TEXT NOT NULL, elapsed_seconds REAL,
            created_at TEXT NOT NULL, finished_at TEXT, UNIQUE(audit_id,step_number));
        CREATE VIEW IF NOT EXISTS critic_reaudit_results AS
        SELECT a.audit_id,a.investigation_id,i.round_id,a.attempt_name,a.status,a.verdict,a.reason,
            json_extract(a.payload,'$.summary') AS summary,c.input_tokens,c.output_tokens,c.total_tokens,
            c.usage_status,c.elapsed_seconds,c.error_type,
            json_extract(a.plan,'$.config.audit_timeout_seconds') AS timeout_seconds,
            json_extract(a.plan,'$.input_bytes') AS input_bytes,
            json_extract(a.plan,'$.original_input_bytes') AS original_input_bytes,
            c.call_id,a.created_at
        FROM critic_reaudits a JOIN critic_investigations i USING(investigation_id)
            LEFT JOIN critic_reaudit_calls c USING(audit_id);
        CREATE VIEW IF NOT EXISTS critic_reaudit_findings AS
        SELECT a.audit_id,a.investigation_id,f.key AS finding_index,
            json_extract(f.value,'$.category') AS category,json_extract(f.value,'$.severity') AS severity,
            json_extract(f.value,'$.text') AS finding,json_extract(f.value,'$.report_refs') AS report_refs,
            json_extract(f.value,'$.evidence_ids') AS evidence_ids
        FROM critic_reaudits a,json_each(a.payload,'$.findings') f;
    """)


class Recorder(ci.Recorder):
    call_table, owner_column = "critic_reaudit_calls", "audit_id"

    def call_limit(self):
        return 1


def prepare(db, iid, attempt_name, config, *, allow_uncertain=False):
    if not attempt_name or len(attempt_name) > 80:
        raise ValueError("A short explicit attempt name is required")
    config = ct.settings(config)
    source = ledger.rows(db, "SELECT * FROM critic_investigations WHERE investigation_id=?", (iid,))[0]
    has_table = db.execute("SELECT 1 FROM sqlite_master WHERE name='critic_reaudits'").fetchone()
    if has_table:
        old = ledger.rows(db, "SELECT * FROM critic_reaudits WHERE investigation_id=? AND attempt_name=?", (iid, attempt_name))
        if old:
            plan = json.loads(old[0]["plan"])
            if plan["requested_config"] != config or plan["source_sha256"] != source_digest(source):
                raise ValueError("Re-audit identity changed; do not reuse an attempt name")
            return old[0]["audit_id"], plan
    calls = ledger.calls_for(db, iid)
    if has_table:
        calls += ledger.rows(db, "SELECT c.* FROM critic_reaudit_calls c JOIN critic_reaudits a USING(audit_id) WHERE a.investigation_id=?", (iid,))
    if any(c["usage_status"] != "complete" for c in calls) and not allow_uncertain:
        raise ValueError("Explicit authorization is required for a new attempt after uncertain usage")
    saved = json.loads(source["snapshot"])
    final = json.loads(source["final_report"]) if source["final_report"] else None
    checks = ci.automatic_checks(db, iid, saved, final)
    if source["status"] != "completed" or checks["execution_status"] != "passed":
        raise ValueError("Re-audit requires a completed Critic with passing execution checks")
    trace = ledger.compact_trace(db, iid)
    packet = ci.audit_packet(saved, final, trace, checks, {k: source[k] for k in ("status", "stop_reason")})
    # Audit against the prompts/schemas actually sent, even after implementation fixes.
    packet["critic_prompts"], packet["critic_schemas"] = {}, {}
    for call in calls:
        if call["role"] != "critic":
            continue
        req = json.loads(call["request"])["request"]
        phase = call["phase"]
        prompt, schema = req["messages"][0]["content"], json.loads(req["messages"][1]["content"])["schema"]
        if phase in packet["critic_prompts"] and (packet["critic_prompts"][phase] != prompt or packet["critic_schemas"][phase] != schema):
            raise ValueError("Inconsistent source prompts/schemas")
        packet["critic_prompts"][phase], packet["critic_schemas"][phase] = prompt, schema
    options = config["auditor"]
    payload = {"schema": auditor.response_schema(packet["final_report"]), **packet}
    request = ci.request(auditor.SYSTEM, pack(payload), options["model"], options["max_output_tokens"], compact=True)
    auditor.validate_live_request(request, packet)
    charged = ledger.charged_tokens(calls)
    remaining = config["max_total_tokens"] - charged
    reservation = ci.input_size(request) + ci.ENVELOPE_ALLOWANCE + request["max_tokens"]
    if ci.input_size(request) > config["max_audit_input_bytes"] or reservation > remaining:
        raise ValueError("New audit exceeds remaining budget; unknown calls retain their full reservations")
    plan = {"investigation_id": iid, "attempt_name": attempt_name, "source_sha256": source_digest(source),
            "mode": source["mode"], "base_url": ci.NRPGenerator.base_url, "requested_config": config,
            "config": config | {"max_total_tokens": remaining}, "charged_prior_tokens": charged,
            "uncertain_prior_calls_acknowledged": allow_uncertain, "packet": packet, "request": request,
            "input_bytes": ci.input_size(request), "original_input_bytes": ci.input_size(ci.request(auditor.SYSTEM, payload, options["model"], options["max_output_tokens"])),
            "implementation": {name: file_hash(Path(__file__).with_name(name+'.py')) for name in
                ("critic_reaudit", "critic_audit_wire", "critic_auditor", "critic_investigation", "critic_citations", "critic_recommendations")}}
    return "reaudit_" + digest(plan)[:24], plan


def active(db, iid):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='critic_reaudits'").fetchone():
        return None
    rows = ledger.rows(db, "SELECT * FROM critic_reaudits WHERE investigation_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1", (iid,))
    if not rows:
        return None
    source = ledger.rows(db, "SELECT * FROM critic_investigations WHERE investigation_id=?", (iid,))[0]
    row = rows[0]
    if row["source_sha256"] != source_digest(source) or row["mode"] != source["mode"]:
        return {"audit_id": row["audit_id"], "status": "incomplete", "verdict": "incomplete", "reason": "source_identity_changed"}
    return {k: row[k] for k in ("audit_id", "status", "verdict", "reason")}


def run(db, iid, directory, attempt_name, config, *, allow_uncertain=False, client=None):
    directory = Path(directory)
    with run_lock(directory.parent):
        ensure_schema(db)
        aid, plan = prepare(db, iid, attempt_name, config, allow_uncertain=allow_uncertain)
        if plan["mode"] != "live" and client is None:
            raise ValueError("Offline source requires an offline client")
        destination = directory / "reaudits" / aid
        write_json(destination/'plan.json', plan)
        with db:
            db.execute("INSERT OR IGNORE INTO critic_reaudits VALUES (?,?,?,?,?,'running',NULL,NULL,NULL,?,?,?)",
                       (aid, iid, attempt_name, plan["mode"], plan["source_sha256"], encode(plan), now(), now()))
        row = ledger.rows(db, "SELECT * FROM critic_reaudits WHERE audit_id=?", (aid,))[0]
        if row["status"] == "running":
            recorder = Recorder(db, aid, plan["config"], client=client)
            result, status, reason = None, "completed", None
            try:
                _, result = recorder.call(1, "audit", plan["request"], plan["packet"]["evidence"],
                                          lambda s: auditor.validate_response(s, plan["packet"]))
                call = recorder.calls()[0]
                if call["usage_status"] != "complete":
                    raise ci.Stopped("unknown_usage")
                if call["input_tokens"] > call["input_reservation"] or call["output_tokens"] > call["max_output_tokens"] or ledger.charged_tokens(recorder.calls()) > plan["config"]["max_total_tokens"]:
                    raise ci.Stopped("usage_exceeded_reservation")
            except ci.Stopped as exc:
                status, reason = "incomplete", str(exc)
            with db:
                db.execute("UPDATE critic_reaudits SET status=?,reason=?,verdict=?,payload=?,updated_at=? WHERE audit_id=?",
                           (status, reason, result["verdict"] if status == "completed" else "incomplete",
                            encode(result) if result else None, now(), aid))
        row = ledger.rows(db, "SELECT * FROM critic_reaudits WHERE audit_id=?", (aid,))[0]
        summary = {k: row[k] for k in ("audit_id", "investigation_id", "status", "verdict", "reason")}
        summary["calls"] = ledger.rows(db, "SELECT * FROM critic_reaudit_calls WHERE audit_id=?", (aid,))
        summary["payload"] = json.loads(row["payload"]) if row["payload"] else None
        write_json(destination/'result.json', summary)
        return {k: v for k, v in summary.items() if k not in {"calls", "payload"}} | {"export": str(destination/'result.json')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--investigation", required=True)
    parser.add_argument("--attempt-name", required=True)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--allow-uncertain", action="store_true")
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    path = args.database.resolve()
    config = json.loads(args.config.read_text())["evaluation"]["investigation"]
    with sqlite3.connect(path.as_uri()+('?mode=rw' if args.execute else '?mode=ro'),uri=True) as db:
        rid = db.execute("SELECT round_id FROM critic_investigations WHERE investigation_id=?",(args.investigation,)).fetchone()[0]
        directory = path.parent/f'round_{rid:03d}'
        if args.execute:
            result = run(db,args.investigation,directory,args.attempt_name,config,allow_uncertain=args.allow_uncertain)
        else:
            aid, plan = prepare(db,args.investigation,args.attempt_name,config,allow_uncertain=args.allow_uncertain)
            write_json(directory/'reaudits'/aid/'preview.json', plan)
            result = {"audit_id":aid, "input_bytes":plan['input_bytes'],"original_input_bytes":plan['original_input_bytes'],
                      "prior_charged_tokens":plan['charged_prior_tokens'],"recommendations":len(plan['packet']['recommendation_inventory']['recommendation_refs']),"maximum_requests":1}
        print(json.dumps(result,indent=2))


if __name__ == '__main__':
    main()
