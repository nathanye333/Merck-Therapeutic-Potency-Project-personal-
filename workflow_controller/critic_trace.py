"""Append-only request reservations and readable investigation/audit records."""
from __future__ import annotations

import json
from .state import encode, now


def rows(db, sql, args=()):
    cursor = db.execute(sql, args)
    return [dict(zip([d[0] for d in cursor.description], r)) for r in cursor]


def ensure_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS critic_investigations (
            investigation_id TEXT PRIMARY KEY, evaluation_id TEXT NOT NULL, round_id INTEGER NOT NULL,
            mode TEXT NOT NULL, status TEXT NOT NULL, stop_reason TEXT,
            config TEXT NOT NULL, snapshot TEXT NOT NULL, final_report TEXT, checks TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS critic_agent_calls (
            call_id TEXT PRIMARY KEY, investigation_id TEXT NOT NULL, step_number INTEGER NOT NULL,
            role TEXT NOT NULL, phase TEXT NOT NULL, status TEXT NOT NULL,
            request TEXT NOT NULL, response TEXT, validated TEXT, error_type TEXT,
            input_reservation INTEGER NOT NULL, max_output_tokens INTEGER NOT NULL,
            input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER,
            usage_status TEXT NOT NULL, elapsed_seconds REAL, created_at TEXT NOT NULL, finished_at TEXT,
            UNIQUE(investigation_id,step_number));
        CREATE TABLE IF NOT EXISTS critic_retrievals (
            call_id TEXT PRIMARY KEY, investigation_id TEXT NOT NULL,
            tool TEXT NOT NULL, arguments TEXT NOT NULL, status TEXT NOT NULL,
            visible_before TEXT NOT NULL, evidence_ids TEXT NOT NULL,
            new_evidence_count INTEGER NOT NULL, result TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS critic_audits (
            investigation_id TEXT PRIMARY KEY, status TEXT NOT NULL, verdict TEXT,
            payload TEXT, reason TEXT, rubric_version INTEGER NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS critic_call_diagnostics (
            call_id TEXT PRIMARY KEY, code TEXT NOT NULL, summary TEXT NOT NULL, details TEXT NOT NULL,
            source TEXT NOT NULL, implementation_sha256 TEXT NOT NULL, exception_type TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE VIEW IF NOT EXISTS critic_runs AS
        SELECT i.investigation_id,i.round_id,i.mode,i.status,i.stop_reason,
            (SELECT count(*) FROM critic_retrievals r WHERE r.investigation_id=i.investigation_id) AS retrieval_hops,
            (SELECT count(*) FROM critic_agent_calls c WHERE c.investigation_id=i.investigation_id AND role='critic') AS critic_calls,
            (SELECT count(*) FROM critic_agent_calls c WHERE c.investigation_id=i.investigation_id AND role='evaluator') AS evaluator_calls,
            CASE WHEN NOT EXISTS (SELECT 1 FROM critic_agent_calls c WHERE c.investigation_id=i.investigation_id AND usage_status!='complete')
                THEN (SELECT sum(total_tokens) FROM critic_agent_calls c WHERE c.investigation_id=i.investigation_id) END AS total_tokens,
            (SELECT sum(COALESCE(total_tokens,0)) FROM critic_agent_calls c WHERE c.investigation_id=i.investigation_id) AS known_total_tokens,
            json_extract(i.checks,'$.execution_status') AS execution_checks,a.status AS audit_status,a.verdict AS evaluator_assessment,
            i.evaluation_id,i.created_at
        FROM critic_investigations i LEFT JOIN critic_audits a USING(investigation_id)
        UNION ALL
        SELECT c.report_id,e.round_id,'legacy',c.status,'single_request',0,1,0,
            json_extract(c.response,'$.raw.usage.total_tokens'),json_extract(c.response,'$.raw.usage.total_tokens'),
            NULL,'not_run',NULL,c.evaluation_id,c.created_at
        FROM critic_reports c LEFT JOIN round_evaluations e USING(evaluation_id);
        DROP VIEW IF EXISTS critic_steps;
        CREATE VIEW critic_steps AS
        SELECT c.investigation_id,i.round_id,i.mode,c.step_number,c.role,c.phase,c.status,
            json_extract(c.validated,'$.question') AS question,
            json_extract(c.validated,'$.observations') AS findings,
            r.tool,r.arguments,r.status AS retrieval_status,r.evidence_ids,r.new_evidence_count,
            c.input_tokens,c.output_tokens,c.total_tokens,c.elapsed_seconds,c.error_type,
            d.code AS error_code,d.summary AS error_explanation,d.details AS error_details,d.source AS diagnostic_source,c.call_id,
            json_extract(d.details,'$.failure_category') AS failure_category,
            json_extract(d.details,'$.cause_type') AS cause_type,
            json_extract(d.details,'$.os_errno') AS os_errno,
            json_extract(d.details,'$.http_status') AS http_status
        FROM critic_agent_calls c JOIN critic_investigations i USING(investigation_id)
            LEFT JOIN critic_retrievals r USING(call_id) LEFT JOIN critic_call_diagnostics d USING(call_id);
        DROP VIEW IF EXISTS critic_audit_results;
        CREATE VIEW critic_audit_results AS
        SELECT i.investigation_id,i.round_id,i.mode,i.status AS critic_status,
            json_extract(i.checks,'$.execution_status') AS execution_checks,
            a.status AS audit_status,a.verdict AS evaluator_assessment,
            json_extract(a.payload,'$.summary') AS summary,
            CASE WHEN a.status='completed' THEN json_extract(a.payload,'$.metrics.supported_finding_rate') END AS supported_finding_rate,
            json_extract(a.payload,'$.metrics.reviewed_factual_findings') AS reviewed_factual_findings,
            json_extract(a.payload,'$.metrics.uncertain_findings') AS uncertain_findings,
            a.reason,a.rubric_version,i.checks AS automatic_checks,
            CASE WHEN a.payload IS NOT NULL THEN COALESCE(json_extract(a.payload,'$.model_verdict'),a.verdict) END AS model_verdict,
            json_extract(a.payload,'$.citation_review.status') AS citation_review_status,
            json_extract(a.payload,'$.citation_review.checked_claims') AS citation_claims_checked,
            json_extract(a.payload,'$.citation_review.contradicted_claims') AS citation_contradictions,
            json_extract(a.payload,'$.regression_gate') AS regression_gate,
            json_extract(a.payload,'$.regression_evaluation.metrics.false_warning_rate') AS regression_false_warning_rate,
            json_extract(a.payload,'$.regression_evaluation.metrics.missed_problem_rate') AS regression_missed_problem_rate
        FROM critic_investigations i LEFT JOIN critic_audits a USING(investigation_id);
        DROP VIEW IF EXISTS critic_audit_findings;
        CREATE VIEW critic_audit_findings AS
        SELECT a.investigation_id,json_extract(f.value,'$.category') AS category,
            json_extract(f.value,'$.severity') AS severity,json_extract(f.value,'$.text') AS finding,
            json_extract(f.value,'$.step_numbers') AS affected_steps,
            json_extract(f.value,'$.evidence_ids') AS evidence_ids, f.key AS finding_index,
            json_extract(f.value,'$.citation_claims') AS citation_claims,
            CASE WHEN EXISTS (SELECT 1 FROM json_each(a.payload,'$.citation_review.checks') c
                WHERE json_extract(c.value,'$.finding_index')=f.key AND json_extract(c.value,'$.review_status')='needs_review')
                THEN 'needs_review'
                WHEN json_array_length(json_extract(f.value,'$.citation_claims'))>0 THEN 'presence_verified'
                ELSE 'requires_judgment' END AS review_status
        FROM critic_audits a,json_each(a.payload,'$.findings') f;
        CREATE VIEW IF NOT EXISTS critic_citation_checks AS
        SELECT a.investigation_id,json_extract(c.value,'$.finding_index') AS finding_index,
            json_extract(a.payload,'$.findings[' || json_extract(c.value,'$.finding_index') || '].text') AS evaluator_claim,
            json_extract(c.value,'$.kind') AS claim_kind,json_extract(c.value,'$.scope') AS report_scope,
            json_extract(c.value,'$.evidence_ids') AS target_evidence,
            json_extract(c.value,'$.code_result') AS code_result,
            json_extract(c.value,'$.matching_citations') AS matching_citations,
            json_extract(c.value,'$.evidence_state') AS evidence_state,
            json_extract(c.value,'$.explanation') AS explanation,
            json_extract(c.value,'$.review_status') AS review_status
        FROM critic_audits a,json_each(a.payload,'$.citation_review.checks') c;
        CREATE VIEW IF NOT EXISTS critic_citation_inventory AS
        WITH packets AS (SELECT investigation_id,
            json_extract(json_extract(request,'$.request.messages[1].content'),'$.citation_inventory') AS inventory
            FROM critic_agent_calls WHERE phase='audit')
        SELECT p.investigation_id,e.key AS evidence_id,
            json_extract(e.value,'$.available') AS available,
            json_extract(e.value,'$.provided_at_steps') AS provided_at_steps,
            json_extract(e.value,'$.retrieved_at_steps') AS retrieved_at_steps,
            json_extract(e.value,'$.visible_to_final') AS visible_to_final,
            json_extract(e.value,'$.cited_at') AS cited_at,
            json_extract(p.inventory,'$.context_requirement_met') AS context_requirement_met
        FROM packets p,json_each(p.inventory,'$.evidence') e;
        CREATE VIEW IF NOT EXISTS critic_evaluator_regressions AS
        SELECT a.investigation_id,json_extract(r.value,'$.case_id') AS case_id,
            json_extract(r.value,'$.assessment') AS assessment,
            json_extract(r.value,'$.explanation') AS explanation,
            json_extract(r.value,'$.authored_problem_label') AS authored_problem_label,
            json_extract(r.value,'$.classification') AS classification,
            json_extract(a.payload,'$.regression_evaluation.metrics.scope') AS metric_scope
        FROM critic_audits a,json_each(a.payload,'$.regression_evaluation.results') r;
        CREATE VIEW IF NOT EXISTS critic_scientific_checks AS
        SELECT a.investigation_id,i.round_id,i.mode,a.status AS audit_status,a.verdict AS evaluator_assessment,
            f.key AS domain,json_extract(f.value,'$.assessment') AS assessment,
            json_extract(f.value,'$.explanation') AS explanation,json_extract(f.value,'$.evidence_ids') AS evidence_ids
        FROM critic_audits a JOIN critic_investigations i USING(investigation_id),
            json_each(a.payload,'$.scientific_checks') f;
        CREATE VIEW IF NOT EXISTS critic_evaluator_controls AS
        SELECT a.investigation_id,a.verdict AS evaluator_assessment,
            json_extract(a.payload,'$.control_gate') AS control_gate,
            json_extract(f.value,'$.case_id') AS case_id,json_extract(f.value,'$.assessment') AS assessment,
            json_extract(f.value,'$.explanation') AS explanation,json_extract(f.value,'$.evidence_ids') AS evidence_ids,
            json_extract(a.payload,'$.metrics.control_correct') AS control_correct,
            json_extract(a.payload,'$.metrics.control_total') AS control_total,
            json_extract(a.payload,'$.metrics.control_scope') AS control_scope
        FROM critic_audits a,json_each(a.payload,'$.control_reviews') f;
        CREATE VIEW IF NOT EXISTS critic_investigation_findings AS
        SELECT i.investigation_id,i.round_id,i.mode,json_extract(f.value,'$.category') AS category,
            json_extract(f.value,'$.text') AS finding,json_extract(f.value,'$.evidence_ids') AS evidence_ids
        FROM critic_investigations i,json_each(i.final_report,'$.findings') f;
        CREATE VIEW IF NOT EXISTS critic_investigation_candidates AS
        SELECT i.investigation_id,i.round_id,i.mode,json_extract(f.value,'$.row_id') AS proposal_id,
            json_extract(f.value,'$.action') AS suggested_action,json_extract(f.value,'$.rationale') AS rationale,
            json_extract(f.value,'$.evidence_ids') AS evidence_ids
        FROM critic_investigations i,json_each(i.final_report,'$.candidates') f;
        CREATE VIEW IF NOT EXISTS agent_token_usage AS
        SELECT i.round_id,i.mode,c.investigation_id,c.step_number,c.role,c.phase,c.status,
            c.input_tokens,l.context_window_tokens,
            ROUND(100.0*c.input_tokens/l.context_window_tokens,4) AS input_context_pct,
            c.output_tokens,c.total_tokens,ROUND(100.0*c.total_tokens/l.context_window_tokens,4) AS total_context_pct,
            1.0*c.input_tokens/l.context_window_tokens AS input_context_ratio,
            1.0*c.total_tokens/l.context_window_tokens AS total_context_ratio,
            c.input_reservation,c.max_output_tokens,
            CASE WHEN i.mode='replay' THEN 'simulated' ELSE c.usage_status END AS usage_status,
            json_extract(c.response,'$.model') AS response_model,json_extract(c.request,'$.request.model') AS requested_model,
            l.source_url AS context_limit_source,l.verified_on AS context_limit_verified_on,c.call_id
        FROM critic_agent_calls c JOIN critic_investigations i USING(investigation_id)
            LEFT JOIN critic_model_context_limits l ON l.base_url=rtrim(json_extract(c.request,'$.base_url'),'/')
                AND l.response_model=json_extract(c.response,'$.model')
        UNION ALL
        SELECT u.round_id,'legacy',u.report_id,1,'critic','single',u.status,u.input_tokens,u.context_window_tokens,
            u.input_context_pct,u.output_tokens,u.total_tokens,u.total_context_pct,u.input_context_ratio,u.total_context_ratio,
            NULL,u.max_output_tokens,u.usage_status,u.response_model,u.requested_model,u.context_limit_source,
            u.context_limit_verified_on,u.report_id FROM critic_token_usage u;
        CREATE VIEW IF NOT EXISTS agent_usage_totals AS
        SELECT investigation_id,round_id,mode,role,COUNT(*) AS requests,
            CASE WHEN COUNT(total_tokens)=COUNT(*) AND NOT EXISTS
                (SELECT 1 FROM critic_agent_calls c WHERE c.investigation_id=u.investigation_id AND c.role=u.role AND c.usage_status!='complete')
                THEN SUM(total_tokens) END AS total_tokens,
            SUM(COALESCE(total_tokens,0)) AS known_total_tokens,
            SUM(CASE WHEN total_tokens IS NULL THEN 1 ELSE 0 END) AS missing_usage_requests
        FROM agent_token_usage u GROUP BY investigation_id,round_id,mode,role;
    """)

    from .critic_recommendations import ensure_view
    ensure_view(db)


def usage(raw):
    value = raw.get("usage") or {}
    counts = [value.get(k) for k in ("prompt_tokens", "completion_tokens", "total_tokens")]
    counts = [v if type(v) is int and v >= 0 else None for v in counts]
    complete = None not in counts and counts[0] + counts[1] == counts[2]
    return (*counts, "complete" if complete else "unknown")


def charged_tokens(calls):
    # An unreported/uncertain response retains its full reservation; never count it as zero.
    return sum(c["total_tokens"] if c["usage_status"] == "complete" else c["input_reservation"] + c["max_output_tokens"] for c in calls)


def calls_for(db, investigation_id):
    return rows(db, "SELECT * FROM critic_agent_calls WHERE investigation_id=? ORDER BY step_number", (investigation_id,))


def finish(db, investigation_id, status, reason, final=None):
    with db:
        db.execute("UPDATE critic_investigations SET status=?,stop_reason=?,final_report=?,updated_at=? WHERE investigation_id=?",
                   (status, reason, encode(final) if final else None, now(), investigation_id))


def compact_trace(db, investigation_id):
    """Lossless for recorded actions/results; shared prompts and evidence are supplied once."""
    trace = []
    for c in calls_for(db, investigation_id):
        if c["role"] != "critic":
            continue
        identity = json.loads(c["request"])
        request = identity["request"]
        payload = json.loads(request["messages"][1]["content"])
        result = json.loads(c["validated"]) if c["validated"] else None
        raw = json.loads(c["response"]) if c["response"] else {}
        retrieval = rows(db, "SELECT * FROM critic_retrievals WHERE call_id=?", (c["call_id"],))
        tool = retrieval[0] if retrieval else None
        diagnostics = rows(db, "SELECT code,summary,details,source FROM critic_call_diagnostics WHERE call_id=?", (c["call_id"],))
        diagnostic = diagnostics[0] if diagnostics else None
        if diagnostic:
            diagnostic["details"] = json.loads(diagnostic["details"])
        if tool:
            for k in ("arguments", "visible_before", "evidence_ids", "result"):
                tool[k] = json.loads(tool[k])
        trace.append({"step_number": c["step_number"], "phase": c["phase"], "status": c["status"],
                      "request_sha256": identity["request_sha256"], "visible_evidence_ids": identity["visible_evidence_ids"],
                      "request_options": {k: v for k, v in request.items() if k != "messages"},
                      "request_context": {k: v for k, v in payload.items() if k not in {"schema", "evidence"}},
                      "shared_prompt_and_schema": c["phase"],
                      "result": result, "unvalidated_response": raw if result is None else None,
                      "retrieval": tool, "error_type": c["error_type"], "diagnostic": diagnostic,
                      "input_tokens": c["input_tokens"], "output_tokens": c["output_tokens"], "total_tokens": c["total_tokens"],
                      "usage_status": c["usage_status"], "created_at": c["created_at"], "finished_at": c["finished_at"],
                      "elapsed_seconds": c["elapsed_seconds"]})
    return trace
