"""Bounded, separate Evaluator checks and a re-audit against a saved Critic report.

Case labels and results stay local. No Critic, docking, or potency work is rerun.
Call durability, no-retry semantics, usage checks and transport diagnostics reuse Recorder.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
from typing import Literal

from pydantic import Field

from . import critic_auditor as auditor, critic_audit_benchmark as benchmark, critic_recommendations as recommendations
from . import critic_investigation as ci, critic_trace as ledger
from .critic import Strict
from .critic_tools import parse_json
from .state import digest, encode, file_hash, now, run_lock, write_json

CASE_IDS = ("regression_01", "regression_02")
CASE_SYSTEM = auditor.SUPPORT_RULES + """Review the single self-contained test case in this request.
Return JSON matching the schema. Judge only this case's claim and cited_evidence.
For these authored snippets, report_citations is the complete citation inventory
of the report described by the case. No other report, case, previous response or
external evidence is available. Give a brief explanation of your assessment.
"""


class CaseReview(Strict):
    assessment: Literal["supported", "unsupported", "uncertain"]
    explanation: str = Field(min_length=1, max_length=1000)


RECOMMENDATION_CASE_SYSTEM = auditor.SUPPORT_RULES + recommendations.RULES + """Review only the single self-contained recommendation case supplied here.
Return JSON matching the schema, using its exact report_ref. Cite keys from this case's
evidence only. For redundancy, cite completed work IDs from this case's work inventory.
Give a concise judgment with prerequisites and an equivalence rationale where needed.
No real report, other test cases, earlier responses or external evidence is available.
"""
SUITES = {"citations": CASE_IDS, "recommendations": tuple(recommendations.CASES)}


def suite_cases(suite):
    if suite not in SUITES:
        raise ValueError("Unknown evaluator check suite")
    return SUITES[suite]


def case_request(case_id, model):
    if case_id in recommendations.CASES:
        return ci.request(RECOMMENDATION_CASE_SYSTEM, {"schema": recommendations.RecommendationReview.model_json_schema(),
            "case": recommendations.CASES[case_id]}, model, 1300)
    return ci.request(CASE_SYSTEM, {"schema": CaseReview.model_json_schema(),
                                   "case": benchmark.CASES[case_id]}, model, 800)


def validate_case(content, case_id):
    if case_id in recommendations.CASES:
        case = recommendations.CASES[case_id]
        result = recommendations.RecommendationReview.model_validate(parse_json(content)).model_dump(mode="json")
        if result["report_ref"] != case["report_ref"] or not set(result["evidence_ids"]) <= set(case["evidence"]):
            raise ValueError("Recommendation case cites unknown report or evidence")
        check = recommendations.check_review(result, case["work"])
        problem, flagged = recommendations.EXPECTED[case_id] != "useful", result["assessment"] != "useful"
        result.update(case_id=case_id, authored_problem_label=problem,
            classification=("detected_problem" if flagged else "missed_problem") if problem else ("false_warning" if flagged else "correct_acceptance"),
            exact_label_match=result["assessment"] == recommendations.EXPECTED[case_id], mechanical_check=check)
        return result
    result = CaseReview.model_validate(parse_json(content)).model_dump(mode="json")
    problem = benchmark.PROBLEM_LABELS[case_id]
    flagged = result["assessment"] != "supported"
    result.update(case_id=case_id, authored_problem_label=problem,
                  classification=("detected_problem" if flagged else "missed_problem") if problem
                  else ("false_warning" if flagged else "correct_acceptance"),
                  exact_label_match=result["assessment"] == ("unsupported" if problem else "supported"))
    return result


def implementation():
    return {name: file_hash(Path(__file__).with_name(name + ".py")) for name in
            ("critic_isolation", "critic_auditor", "critic_audit_benchmark", "critic_citations",
             "critic_investigation", "critic_trace", "critic_diagnostics", "critic_recommendations")}


def prepare(db, source_id, *, mode="live", suite="citations"):
    case_ids = suite_cases(suite)
    if mode not in {"live", "replay"}:
        raise ValueError("Unknown isolation mode")
    sources = ledger.rows(db, "SELECT * FROM critic_investigations WHERE investigation_id=?", (source_id,))
    if len(sources) != 1:
        raise ValueError("Saved source investigation not found")
    source = sources[0]
    if mode == "live" and source["mode"] != "live":
        raise ValueError("Live re-audit requires a live source report")
    saved = json.loads(source["snapshot"])
    final = json.loads(source["final_report"]) if source["final_report"] else None
    checks = ci.automatic_checks(db, source_id, saved, final)
    if source["status"] != "completed" or checks["execution_status"] != "passed":
        raise ValueError("Re-audit requires a complete source report with passing execution checks")
    trace = ledger.compact_trace(db, source_id)
    packet = ci.audit_packet(saved, final, trace, checks,
                             {k: source[k] for k in ("status", "stop_reason")})
    # Recover actual original prompts/schemas, rather than assuming current source
    # code exactly matches the version that produced the saved trace.
    packet["critic_prompts"], packet["critic_schemas"] = {}, {}
    for call in ledger.calls_for(db, source_id):
        if call["role"] != "critic":
            continue
        req = json.loads(call["request"])["request"]
        phase = call["phase"]
        prompt, schema = req["messages"][0]["content"], json.loads(req["messages"][1]["content"])["schema"]
        if phase in packet["critic_prompts"] and (packet["critic_prompts"][phase] != prompt or packet["critic_schemas"][phase] != schema):
            raise ValueError("Source trace uses inconsistent shared prompts or schemas")
        packet["critic_prompts"][phase], packet["critic_schemas"][phase] = prompt, schema
    model = saved["config"]["auditor"]["model"]
    tasks = [{"phase": "case", "case_id": cid, "request": case_request(cid, model)} for cid in case_ids]
    tasks.append({"phase": "audit", "request": ci.request(auditor.SYSTEM,
        {"schema": auditor.response_schema(packet["final_report"]), **packet}, model, max(saved["config"]["auditor"]["max_output_tokens"], 6000) if suite == "recommendations" else saved["config"]["auditor"]["max_output_tokens"])})
    plan = {"suite": suite, "source_investigation_id": source_id, "source_sha256": digest(source),
            "mode": mode, "model": model, "base_url": ci.NRPGenerator.base_url,
            "implementation": implementation(), "packet": packet, "tasks": tasks,
            "config": {"max_input_bytes": 120000, "max_audit_input_bytes": 120000, "max_total_tokens": 160000, "max_requests": len(case_ids) + 1}}
    validate_plan(plan)
    return "isolation_" + digest(plan)[:24], plan


def validate_plan(plan):
    """Check whole request envelopes, not just a blacklist of suspicious text."""
    tasks = plan["tasks"]
    case_ids = suite_cases(plan["suite"])
    if len(tasks) != len(case_ids) + 1 or plan["config"]["max_requests"] != len(case_ids) + 1 or plan["base_url"] != ci.NRPGenerator.base_url:
        raise ValueError("Isolation request boundary violation")
    for index, cid in enumerate(case_ids):
        if tasks[index] != {"phase": "case", "case_id": cid, "request": case_request(cid, plan["model"])}:
            raise ValueError("Single-case request boundary violation")
    audit = tasks[-1]
    if set(audit) != {"phase", "request"} or audit["phase"] != "audit":
        raise ValueError("Live audit boundary violation")
    req = audit["request"]
    auditor.validate_live_request(req, plan["packet"])
    if req != ci.request(auditor.SYSTEM, {"schema": auditor.response_schema(plan["packet"]["final_report"]), **plan["packet"]},
                         plan["model"], req["max_tokens"]):
        raise ValueError("Live audit boundary violation")
    reserve = sum(ci.input_size(t["request"]) + ci.ENVELOPE_ALLOWANCE + t["request"]["max_tokens"] for t in tasks)
    if reserve > plan["config"]["max_total_tokens"] or any(
            ci.input_size(t["request"]) > plan["config"]["max_audit_input_bytes" if t["phase"] == "audit" else "max_input_bytes"] for t in tasks):
        raise ValueError("Isolation preflight exceeds request or token limits")


def ensure_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS evaluator_isolation_sessions (
            session_id TEXT PRIMARY KEY, source_investigation_id TEXT NOT NULL,
            mode TEXT NOT NULL, model TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
            snapshot TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS evaluator_isolation_calls (
            call_id TEXT PRIMARY KEY, session_id TEXT NOT NULL, step_number INTEGER NOT NULL,
            role TEXT NOT NULL, phase TEXT NOT NULL, status TEXT NOT NULL,
            request TEXT NOT NULL, response TEXT, validated TEXT, error_type TEXT,
            input_reservation INTEGER NOT NULL, max_output_tokens INTEGER NOT NULL,
            input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER,
            usage_status TEXT NOT NULL, elapsed_seconds REAL, created_at TEXT NOT NULL, finished_at TEXT,
            UNIQUE(session_id,step_number));
        CREATE VIEW IF NOT EXISTS evaluator_isolation_results AS
        SELECT s.session_id,s.source_investigation_id,s.mode,c.step_number,c.phase,c.status,
            json_extract(c.validated,'$.case_id') AS case_id,
            COALESCE(json_extract(c.validated,'$.assessment'),json_extract(c.validated,'$.verdict')) AS assessment,
            json_extract(c.validated,'$.classification') AS classification,
            COALESCE(json_extract(c.validated,'$.explanation'),json_extract(c.validated,'$.summary')) AS explanation,
            c.input_tokens,c.output_tokens,c.total_tokens,c.usage_status,
            CASE WHEN s.mode='live' THEN 1.0*c.input_tokens/l.context_window_tokens END AS input_context_ratio,
            CASE WHEN s.mode='live' THEN 1.0*c.total_tokens/l.context_window_tokens END AS total_context_ratio,
            c.elapsed_seconds,c.error_type,d.code AS error_code,d.summary AS error_explanation,
            json_extract(c.response,'$.model') AS response_model,s.model AS requested_model,
            s.status AS session_status,s.reason,c.call_id,s.created_at
        FROM evaluator_isolation_sessions s JOIN evaluator_isolation_calls c USING(session_id)
            LEFT JOIN critic_call_diagnostics d USING(call_id)
            LEFT JOIN critic_model_context_limits l ON l.base_url=rtrim(json_extract(c.request,'$.base_url'),'/')
                AND l.response_model=json_extract(c.response,'$.model');
        CREATE VIEW IF NOT EXISTS evaluator_case_results AS
        SELECT * FROM evaluator_isolation_results WHERE phase='case';
        CREATE VIEW IF NOT EXISTS evaluator_reaudit_results AS
        SELECT r.*,json_extract(c.validated,'$.citation_review.status') AS citation_review_status,
            json_extract(c.validated,'$.citation_review.contradicted_claims') AS citation_contradictions,
            json_extract(c.validated,'$.metrics.supported_finding_rate') AS supported_finding_rate,
            json_extract(c.validated,'$.scientific_checks') AS scientific_checks,
            json_extract(c.validated,'$.model_verdict') AS model_verdict
        FROM evaluator_isolation_results r JOIN evaluator_isolation_calls c USING(call_id) WHERE r.phase='audit';
        CREATE VIEW IF NOT EXISTS evaluator_reaudit_findings AS
        SELECT c.session_id,f.key AS finding_index,json_extract(f.value,'$.category') AS category,
            json_extract(f.value,'$.severity') AS severity,json_extract(f.value,'$.text') AS finding,
            json_extract(f.value,'$.evidence_ids') AS evidence_ids,json_extract(f.value,'$.step_numbers') AS affected_steps,
            json_extract(f.value,'$.citation_claims') AS citation_claims
        FROM evaluator_isolation_calls c,json_each(c.validated,'$.findings') f WHERE c.phase='audit';
        CREATE VIEW IF NOT EXISTS evaluator_reaudit_citation_checks AS
        SELECT c.session_id,json_extract(f.value,'$.finding_index') AS finding_index,
            json_extract(f.value,'$.kind') AS claim_kind,json_extract(f.value,'$.scope') AS report_scope,
            json_extract(f.value,'$.evidence_ids') AS target_evidence,json_extract(f.value,'$.code_result') AS code_result,
            json_extract(f.value,'$.matching_citations') AS matching_citations,
            json_extract(f.value,'$.evidence_state') AS evidence_state,json_extract(f.value,'$.review_status') AS review_status
        FROM evaluator_isolation_calls c,json_each(c.validated,'$.citation_review.checks') f WHERE c.phase='audit';
    """)

    recommendations.ensure_view(db, isolated=True)


class IsolationRecorder(ci.Recorder):
    call_table = "evaluator_isolation_calls"
    owner_column = "session_id"

    def call_limit(self):
        return self.config.get("max_requests", 3)

    def role(self, phase):
        return "evaluator"


def export(db, sid, directory):
    session = ledger.rows(db, "SELECT * FROM evaluator_isolation_sessions WHERE session_id=?", (sid,))[0]
    calls = ledger.rows(db, "SELECT * FROM evaluator_isolation_calls WHERE session_id=? ORDER BY step_number", (sid,))
    results = [json.loads(c["validated"]) for c in calls if c["phase"] == "case" and c["validated"]]
    audit = next((json.loads(c["validated"]) for c in calls if c["phase"] == "audit" and c["validated"]), None)
    summary = {k: session[k] for k in ("session_id", "source_investigation_id", "mode", "model", "status", "reason")}
    plan = json.loads(session["snapshot"])
    case_count = len(plan["tasks"]) - 1
    summary.update(suite=plan.get("suite", "citations"), requests=len(calls), maximum_requests=case_count + 1,
        total_tokens=sum(c["total_tokens"] for c in calls) if len(calls) == case_count + 1 and all(c["usage_status"] == "complete" for c in calls) else None,
        known_total_tokens=sum(c["total_tokens"] or 0 for c in calls),
        case_results=results, case_checks_complete=len(results) == case_count,
        case_checks_passed=sum(r["exact_label_match"] and r.get("mechanical_check", {}).get("code_status", "references_verified") == "references_verified" for r in results),
        exact_label_matches=sum(r["exact_label_match"] for r in results),
        false_warnings=sum(r["classification"] == "false_warning" for r in results),
        missed_problems=sum(r["classification"] == "missed_problem" for r in results),
        uncertain_cases=sum(r["assessment"] == "uncertain" for r in results),
        case_metric_scope=f"{case_count} authored {plan.get('suite', 'citations')} cases; not general accuracy or human calibration.",
        report_audit_verdict=audit["verdict"] if audit and session["status"] == "completed" else None,
        citation_review=audit.get("citation_review") if audit else None,
        recommendation_checks=audit.get("recommendation_checks") if audit else None)
    destination = Path(directory) / "evaluator_isolation" / sid
    summary["export"] = str(destination / "session.json")
    session["snapshot"] = json.loads(session["snapshot"])
    session["calls"] = [{**c, **{k: json.loads(c[k]) if c[k] else None for k in ("request", "response", "validated")}} for c in calls]
    write_json(destination / "session.json", session)
    write_json(destination / "summary.json", summary)
    return summary


def run(db, source_id, directory, *, client=None, env_file=None, mode="live", suite="citations"):
    if mode == "replay" and client is None:
        raise ValueError("Replay requires an offline client")
    directory = Path(directory)
    with run_lock(directory):
        sid, plan = prepare(db, source_id, mode=mode, suite=suite)
        ensure_schema(db)
        old = ledger.rows(db, "SELECT * FROM evaluator_isolation_sessions WHERE session_id=?", (sid,))
        if old:
            if json.loads(old[0]["snapshot"]) != plan:
                raise ValueError("Isolation snapshot identity mismatch")
            if old[0]["status"] in {"completed", "incomplete"}:
                return export(db, sid, directory)
        else:
            with db:
                db.execute("INSERT INTO evaluator_isolation_sessions VALUES (?,?,?,?,?,NULL,?,?,?)",
                    (sid, source_id, mode, plan["model"], "running", encode(plan), now(), now()))
        recorder = IsolationRecorder(db, sid, plan["config"], client=client, env_file=env_file)
        status, reason = "completed", None
        try:
            for step, task in enumerate(plan["tasks"], 1):
                # Check again before every dispatch. Neither previous model output nor
                # local gold labels can be added to subsequent request messages.
                validate_plan(plan)
                if task["phase"] == "case":
                    validator = lambda content: validate_case(content, task["case_id"])
                    visible = []
                else:
                    validator = lambda content: auditor.validate_response(content, plan["packet"])
                    visible = plan["packet"]["evidence"]
                _, _ = recorder.call(step, task["phase"], task["request"], visible, validator)
                calls = recorder.calls()
                if any(c["usage_status"] != "complete" for c in calls):
                    raise ci.Stopped("unknown_usage")
                if any(c["input_tokens"] > c["input_reservation"] or c["output_tokens"] > c["max_output_tokens"] for c in calls) or ledger.charged_tokens(calls) > plan["config"]["max_total_tokens"]:
                    raise ci.Stopped("provider_usage_exceeded_reservation")
        except ci.Stopped as exc:
            status, reason = "incomplete", str(exc)
        except BaseException:
            with db:
                db.execute("UPDATE evaluator_isolation_sessions SET status='interrupted',reason='interrupted_no_retry',updated_at=? WHERE session_id=?", (now(), sid))
            raise
        with db:
            db.execute("UPDATE evaluator_isolation_sessions SET status=?,reason=?,updated_at=? WHERE session_id=?", (status, reason, now(), sid))
        return export(db, sid, directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--source-investigation", required=True)
    parser.add_argument("--suite", choices=tuple(SUITES), default="citations")
    parser.add_argument("--execute", action="store_true", help="Send up to three (citations) or four (recommendations) model requests; default is a read-only preview")
    args = parser.parse_args()
    path = args.database.resolve()
    with sqlite3.connect(path.as_uri() + ("?mode=rw" if args.execute else "?mode=ro"), uri=True) as db:
        if args.execute:
            result = run(db, args.source_investigation, path.parent, suite=args.suite)
        else:
            sid, plan = prepare(db, args.source_investigation, suite=args.suite)
            target = path.parent / "evaluator_isolation" / sid / "preview.json"
            write_json(target, plan)
            result = {"session_id": sid, "maximum_requests": len(plan["tasks"]), "suite": args.suite, "model": plan["model"],
                      "input_bytes": [ci.input_size(t["request"]) for t in plan["tasks"]], "preview": str(target)}
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
