"""Bounded Critic investigation and independent audit with durable request accounting."""
from __future__ import annotations

import copy
import json
from pathlib import Path
import time

from . import critic, critic_auditor as auditor, critic_citations as citations, critic_tools as ct, critic_trace as ledger
from .critic_diagnostics import provider_exception_type, record as record_diagnostic
from .generation import NRPGenerator, read_api_key
from .state import digest, encode, file_hash, now, write_json

# A conservative byte-based *reservation*, not a measured tokenizer count. Actual
# provider usage is recorded and checked; unknown or excessive usage stops dispatch.
ENVELOPE_ALLOWANCE = 4096

# Match Planner/Designer: timeouts and transient provider faults may consume an
# in-process attempt. Reserved or previously failed calls are never resent on resume.
_RETRIABLE_HTTP = frozenset({429, 500, 502, 503, 504})
_RETRIABLE_ERROR_TYPES = frozenset({
    "InternalServerError", "APIConnectionError", "RateLimitError", "APITimeoutError",
    "ConnectionError", "TimeoutError",
})


class Stopped(Exception):
    pass


def _extra_body(enable_thinking, reasoning_effort):
    if enable_thinking:
        return {"reasoning_effort": reasoning_effort}
    return {"chat_template_kwargs": {"enable_thinking": False}}


def request(system, payload, model, output, *, compact=False, enable_thinking=False, reasoning_effort="medium"):
    from .critic_audit_wire import encode_payload
    return {"model": model, "max_tokens": output, "temperature": 0.0,
            "response_format": {"type": "json_schema", "json_schema": {
                "name": payload["schema"].get("title", "response"), "schema": payload["schema"], "strict": True}},
            "extra_body": _extra_body(enable_thinking, reasoning_effort),
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": encode_payload(payload) if compact else encode(payload)}]}


def apply_attempt(req, settings, attempt):
    """Planner-aligned attempt: primary+thinking, then repair_model with thinking off."""
    out = copy.deepcopy(req)
    if attempt <= 1:
        out["model"] = settings["model"]
        thinking = bool(settings.get("enable_thinking", False))
        effort = settings.get("reasoning_effort", "medium") if thinking else "low"
        out["extra_body"] = _extra_body(thinking, effort)
        out["_attempt"] = {
            "attempt": 1, "max_attempts": settings.get("max_attempts", 1),
            "enable_thinking": thinking, "reasoning_effort": effort,
        }
    else:
        out["model"] = settings.get("repair_model", "qwen3-small")
        out["extra_body"] = _extra_body(False, "low")
        out["_attempt"] = {
            "attempt": attempt, "max_attempts": settings.get("max_attempts", 1),
            "enable_thinking": False, "reasoning_effort": "low", "repair": True,
        }
    return out


def strip_attempt_meta(req):
    """Provider payload without local attempt bookkeeping."""
    out = {k: v for k, v in req.items() if k != "_attempt"}
    return out


def exception_is_retriable(exc):
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and status in _RETRIABLE_HTTP:
        return True
    return type(exc).__name__ in _RETRIABLE_ERROR_TYPES


def input_size(req):
    # Reserve schema bytes as well; providers may incorporate the constraint into input.
    payload = strip_attempt_meta(req)
    return len(encode(payload["messages"]).encode("utf-8")) + (
        len(encode(payload["response_format"]).encode("utf-8")) if "response_format" in payload else 0)


def identity(report, config, critic_settings, mode):
    allowed = {"model", "max_output_tokens", "repair_model", "max_attempts",
               "enable_thinking", "reasoning_effort"}
    clean_settings = critic.validate_settings(
        {k: v for k, v in critic_settings.items() if k in allowed})
    value = {"version": 1, "report": report, "evidence": critic.evidence_for(report),
             "config": config, "critic": clean_settings, "mode": mode, "base_url": NRPGenerator.base_url,
             "implementation": {p: file_hash(Path(__file__).with_name(p + ".py"))
                                for p in ("critic_investigation", "critic_tools", "critic_assays", "critic_auditor", "critic_audit_wire", "critic_audit_benchmark", "critic_citations", "critic_recommendations", "critic_trace", "critic_diagnostics", "critic")}}
    return "investigation_" + digest(value)[:24], value


def hop_request(report, evidence, visible, history, config, critic_settings):
    # Hops are tool-routing only; thinking/reasoning apply to the final review call.
    return request(ct.HOP_SYSTEM, {"schema": ct.Hop.model_json_schema(), "tools": ct.TOOLS,
                                  "catalog": ct.catalog(evidence, visible), "evidence": visible, "previous_steps": history,
                                  **({"investigation_question": report["investigation_question"]} if report.get("investigation_question") else {}),
                                  "remaining_hops": config["max_hops"] - len(history)},
                   critic_settings["model"], config["max_hop_output_tokens"],
                   enable_thinking=False, reasoning_effort="low")


def final_request(visible, history, critic_settings, report):
    system = critic.SYSTEM
    # Interval Trend Critic: append goal-alignment instructions when packet is present.
    trend = None
    if isinstance(visible, dict):
        trend = visible.get("context:trend_packet")
    if trend is None and isinstance(report, dict):
        ctx = report.get("critic_context") or {}
        trend = (ctx.get("evidence") or {}).get("context:trend_packet")
    if isinstance(trend, dict):
        addendum = trend.get("addendum") or (trend.get("data") or {}).get("instructions")
        if addendum:
            system = system + "\n" + str(addendum)
    return request(system, {"schema": critic.response_schema(report), "evidence": visible,
                                  "investigation_steps": history}, critic_settings["model"], critic_settings["max_output_tokens"],
                   enable_thinking=critic_settings.get("enable_thinking", False),
                   reasoning_effort=critic_settings.get("reasoning_effort", "medium"))


def preview(report, directory, *, config, critic_settings):
    config = ct.settings(config)
    iid, saved = identity(report, config, critic_settings, "live")
    visible = ct.initial_evidence(saved["evidence"])
    first = (hop_request(report, saved["evidence"], visible, [], config, saved["critic"]) if config["max_hops"]
             else final_request(visible, [], saved["critic"], report))
    result = {"investigation_id": iid, "base_url": NRPGenerator.base_url, "first_request": first,
              "first_input_bytes": input_size(first), "config": config, "critic": saved["critic"],
              "maximum_requests": config["max_hops"] + 2, "available_evidence": saved["evidence"],
              "final_system_prompt": critic.SYSTEM, "evaluator_system_prompt": auditor.SYSTEM,
              "evaluator_schema": auditor.response_schema(),
              "notice": "No requests sent. Later prompts depend on recorded responses and retrievals; exact payloads are persisted before dispatch."}
    write_json(Path(directory) / "critic_investigation_preview.json", result)
    return result


def _content(raw):
    choices = raw.get("choices") or []
    if len(choices) != 1 or choices[0].get("finish_reason") != "stop":
        raise ValueError("Incomplete model response")
    msg = choices[0].get("message") or {}
    if msg.get("refusal") or msg.get("tool_calls") or not isinstance(msg.get("content"), str):
        raise ValueError("Unexpected model response")
    return msg["content"]


class Recorder:
    # Subclasses may use a separate ledger with the same durable call columns.
    call_table = "critic_agent_calls"
    owner_column = "investigation_id"

    def calls(self):
        return ledger.rows(self.db, f"SELECT * FROM {self.call_table} WHERE {self.owner_column}=? ORDER BY step_number", (self.iid,))

    def call_limit(self):
        return self.config["max_hops"] + 2

    def role(self, phase):
        return "evaluator" if phase == "audit" else "critic"

    def __init__(self, db, iid, config, *, client=None, env_file=None, critic_settings=None,
                 api_key_env="NRP_LLM_API_KEY"):
        self.db, self.iid, self.config = db, iid, config
        self.client, self.env_file = client, env_file
        self.api_key_env = (api_key_env or "NRP_LLM_API_KEY").strip()
        self.critic_settings = critic_settings or config.get("auditor")

    def settings_for(self, phase, req=None):
        if phase == "audit" and isinstance(self.config, dict) and isinstance(self.config.get("auditor"), dict):
            return self.config["auditor"]
        if self.critic_settings:
            if phase == "hop":
                # enable_thinking / reasoning_effort apply to final only.
                hop = dict(self.critic_settings)
                hop["enable_thinking"] = False
                return hop
            return self.critic_settings
        # Isolation / comparison arms embed model in the prepared request.
        return critic.validate_settings({
            "model": (req or {}).get("model", "qwen3-small"),
            "max_output_tokens": (req or {}).get("max_tokens", 4000),
            "max_attempts": 1,
        })

    def can_dispatch(self, req, *, future_reserve=0, audit=False):
        calls = self.calls()
        limit = self.config["max_audit_input_bytes" if audit else "max_input_bytes"]
        if input_size(req) > limit:
            return "input_size_limit"
        if any(c["usage_status"] != "complete" for c in calls):
            return "unknown_usage"
        if any(c["input_tokens"] > c["input_reservation"] or c["output_tokens"] > c["max_output_tokens"] for c in calls):
            return "provider_usage_exceeded_reservation"
        reserve = input_size(req) + ENVELOPE_ALLOWANCE + req["max_tokens"]
        if ledger.charged_tokens(calls) + reserve + future_reserve > self.config["max_total_tokens"]:
            return "token_budget"
        if len(calls) >= self.call_limit():
            return "call_budget"
        return None

    def _req_identity(self, req, visible, settings, attempt):
        prepared = apply_attempt(req, settings, attempt)
        provider_req = strip_attempt_meta(prepared)
        return prepared, provider_req, {
            "base_url": NRPGenerator.base_url,
            "request": provider_req,
            "request_sha256": digest(provider_req),
            "visible_evidence_ids": sorted(visible),
            "attempt": prepared["_attempt"],
        }

    def call(self, step, phase, req, visible, validator, *, future_reserve=0):
        old = ledger.rows(self.db, f"SELECT * FROM {self.call_table} WHERE {self.owner_column}=? AND step_number=?", (self.iid, step))
        rid = "call_" + digest([self.iid, step])[:24]
        settings = self.settings_for(phase, req)
        max_attempts = settings.get("max_attempts", 1)

        if old:
            row = old[0]
            if row["status"] == "completed":
                return rid, json.loads(row["validated"])
            # Resume safety: reserved/failed calls are never resent automatically.
            if row["status"] != "received":
                raise Stopped("uncertain_request" if row["status"] == "reserved" else "failed_request")
            raw = json.loads(row["response"])
            try:
                result = validator(_content(raw))
            except Exception as exc:
                with self.db:
                    self.db.execute(
                        f"UPDATE {self.call_table} SET status='failed',error_type=? WHERE call_id=?",
                        (type(exc).__name__, rid))
                    record_diagnostic(self.db, rid, exc, raw)
                raise Stopped("invalid_response") from None
            with self.db:
                self.db.execute(
                    f"UPDATE {self.call_table} SET status='completed',validated=? WHERE call_id=?",
                    (encode(result), rid))
            return rid, result

        last_stop = "request_error"
        for attempt in range(1, max_attempts + 1):
            prepared, provider_req, req_identity = self._req_identity(req, visible, settings, attempt)
            if attempt == 1:
                reason = self.can_dispatch(prepared, future_reserve=future_reserve, audit=phase == "audit")
                if reason:
                    raise Stopped(reason)
                with self.db:
                    self.db.execute(
                        f"""INSERT INTO {self.call_table}
                        (call_id,{self.owner_column},step_number,role,phase,status,request,input_reservation,max_output_tokens,usage_status,created_at)
                        VALUES (?,?,?,?,?,'reserved',?,?,?,'unknown',?)""",
                        (rid, self.iid, step, self.role(phase), phase, encode(req_identity),
                         input_size(prepared) + ENVELOPE_ALLOWANCE, prepared["max_tokens"], now()))
            else:
                # In-process repair only: rewrite the same logical step for attempt 2.
                with self.db:
                    self.db.execute(
                        f"""UPDATE {self.call_table}
                        SET status='reserved',request=?,response=NULL,validated=NULL,error_type=NULL,
                            input_tokens=NULL,output_tokens=NULL,total_tokens=NULL,usage_status='unknown',
                            input_reservation=?,max_output_tokens=?,elapsed_seconds=NULL,finished_at=NULL
                        WHERE call_id=?""",
                        (encode(req_identity), input_size(prepared) + ENVELOPE_ALLOWANCE,
                         prepared["max_tokens"], rid))
                    if self.db.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='critic_call_diagnostics'"
                    ).fetchone():
                        self.db.execute("DELETE FROM critic_call_diagnostics WHERE call_id=?", (rid,))

            started = time.monotonic()
            try:
                client = self.client
                if client is None:
                    from openai import OpenAI
                    timeout_key = "audit_timeout_seconds" if phase == "audit" else "critic_timeout_seconds"
                    timeout = self.config.get(timeout_key, 180)
                    client = OpenAI(
                        api_key=read_api_key(self.env_file, key_name=self.api_key_env),
                        base_url=NRPGenerator.base_url,
                        timeout=timeout, max_retries=0)
                from .nrp_llm_semaphore import run_with_nrp_llm_slot
                raw = run_with_nrp_llm_slot(
                    lambda: client.chat.completions.create(**provider_req).model_dump(mode="json")
                )
            except Exception as exc:
                with self.db:
                    self.db.execute(
                        f"UPDATE {self.call_table} SET status='failed',error_type=?,elapsed_seconds=?,finished_at=? WHERE call_id=?",
                        (provider_exception_type(exc).rsplit(".", 1)[-1], time.monotonic() - started, now(), rid))
                    record_diagnostic(self.db, rid, exc, provider=True)
                last_stop = "request_error"
                if attempt < max_attempts and exception_is_retriable(exc):
                    continue
                raise Stopped("request_error") from None

            # Persist raw response before parsing it. A crash here never requires another call.
            with self.db:
                self.db.execute(
                    f"""UPDATE {self.call_table} SET status='received',response=?,input_tokens=?,output_tokens=?,
                    total_tokens=?,usage_status=?,elapsed_seconds=?,finished_at=? WHERE call_id=?""",
                    (encode(raw), *ledger.usage(raw), time.monotonic() - started, now(), rid))
            try:
                result = validator(_content(raw))
            except Exception as exc:
                with self.db:
                    self.db.execute(
                        f"UPDATE {self.call_table} SET status='failed',error_type=? WHERE call_id=?",
                        (type(exc).__name__, rid))
                    record_diagnostic(self.db, rid, exc, raw)
                last_stop = "invalid_response"
                if attempt < max_attempts:
                    continue
                raise Stopped("invalid_response") from None
            with self.db:
                self.db.execute(
                    f"UPDATE {self.call_table} SET status='completed',validated=? WHERE call_id=?",
                    (encode(result), rid))
            return rid, result
        raise Stopped(last_stop)


def automatic_checks(db, iid, saved, final):
    from .evaluation import evaluate
    calls = [c for c in ledger.calls_for(db, iid) if c["role"] == "critic"]
    trace = ledger.compact_trace(db, iid)
    failures, incomplete = [], []
    if any(c["status"] == "failed" for c in calls):
        failures.append("failed_critic_request")
    if final is None:
        incomplete.append("missing_final_report")
    if any(c["status"] in {"reserved", "received"} for c in calls):
        incomplete.append("unfinished_request")
    if any(c["usage_status"] != "complete" for c in calls):
        incomplete.append("unavailable_usage")
    if any(c["usage_status"] == "complete" and (c["input_tokens"] > c["input_reservation"] or
            c["output_tokens"] > c["max_output_tokens"]) for c in calls):
        failures.append("provider_usage_exceeded_reservation")
    if len(calls) > saved["config"]["max_hops"] + 1 or ledger.charged_tokens(calls) > saved["config"]["max_total_tokens"]:
        failures.append("critic_budget_exceeded")
    expected = evaluate(saved["report"]["input_snapshot"])
    report = saved["report"]
    if (report.get("highlight") or {}).get("mode") == "highlight":
        # Highlight views deliberately omit mid-pack molecules; check included rows only.
        by_id = {r["row_id"]: r for r in expected["molecules"]}
        for key in ("round_id", "policy", "conclusion"):
            if report.get(key) != expected.get(key):
                failures.append("numeric_snapshot_mismatch")
                break
        else:
            for row in report.get("molecules") or []:
                full = by_id.get(row["row_id"])
                if (full is None
                        or full.get("metrics") != row.get("metrics")
                        or full.get("pareto_status") != row.get("pareto_status")
                        or full.get("evaluation_status") != row.get("evaluation_status")):
                    failures.append("numeric_snapshot_mismatch")
                    break
    elif any(report.get(k) != v for k, v in expected.items()):
        failures.append("numeric_snapshot_mismatch")
    for s in trace:
        if s["status"] != "completed":
            continue
        visible = {k: saved["evidence"][k] for k in s["visible_evidence_ids"]}
        try:
            if s["phase"] == "hop":
                decision = ct.validate_hop(encode(s["result"]), saved["report"], visible)
                if decision["action"] == "retrieve":
                    r = s["retrieval"]
                    if r is None:
                        incomplete.append("missing_retrieval")
                    elif r["result"] != ct.retrieve(decision, saved["report"], saved["evidence"]):
                        failures.append("retrieval_snapshot_mismatch")
            else:
                critic.validate_response(encode(s["result"]), saved["report"], visible)
        except (ValueError, KeyError):
            failures.append("citation_or_policy_violation")
    retrievals = [s["retrieval"] for s in trace if s["retrieval"]]
    return {"execution_status": "failed" if failures else "incomplete" if incomplete else "passed",
            "failures": sorted(set(failures)), "incomplete_reasons": sorted(set(incomplete)),
            "critic_calls": len(calls), "retrieval_hops": len(retrievals),
            "empty_retrievals": sum(not r["evidence_ids"] for r in retrievals),
            "no_new_evidence_retrievals": sum(r["new_evidence_count"] == 0 for r in retrievals),
            "checked": ["structured_citations_and_visibility", "tool_arguments", "numeric_snapshot_and_deltas", "pareto_recommendations", "budgets", "completion"],
            "limitation": "Code checks structured data; prose support is judged separately by the Evaluator."}


def audit_packet(saved, final, trace, checks, run):
    """Explicit real-report allowlist; old audit outputs/tests never enter a new audit."""
    return {"evidence": saved["evidence"], "trace": trace, "trace_complete": all(s["status"] == "completed" for s in trace),
              "final_report": final, "finding_review_targets": auditor.finding_targets(final), "checks": checks, "audit:run": run, "audit:checks": checks,
              "audit:trace": {"source": "trace", "description": "The complete recorded Critic trace in this packet"},
              "audit:citations": {"source": "citation_inventory", "description": "Code-computed citation locations and visibility, not a judgment of scientific support"},
              "citation_inventory": citations.inventory(final, trace, saved["evidence"]),
              "citation_ids": sorted(saved["evidence"]) + ["audit:run", "audit:checks", "audit:trace", "audit:citations", "audit:recommendations"],
              "critic_prompts": {"hop": ct.HOP_SYSTEM, "final": critic.SYSTEM},
              "critic_schemas": {"hop": ct.Hop.model_json_schema(), "final": critic.response_schema(saved["report"])},
              "recommendation_inventory": auditor.recommendations.inventory(final, trace, saved["evidence"]),
              "audit:recommendations": {"source": "recommendation_inventory", "description": "Exact report passages and scoped work completion; not semantic equivalence"},
              "rubric_version": auditor.RUBRIC_VERSION}


def _audit(db, iid, saved, recorder, final, checks):
    old = ledger.rows(db, "SELECT * FROM critic_audits WHERE investigation_id=?", (iid,))
    if old:
        return
    trace = ledger.compact_trace(db, iid)
    run = ledger.rows(db, "SELECT status,stop_reason FROM critic_investigations WHERE investigation_id=?", (iid,))[0]
    packet = audit_packet(saved, final, trace, checks, run)
    options = saved["config"]["auditor"]
    from .critic_audit_wire import pack
    req = request(
        auditor.SYSTEM,
        pack({"schema": auditor.response_schema(packet["final_report"]), **packet}),
        options["model"], options["max_output_tokens"], compact=True,
        enable_thinking=options.get("enable_thinking", False),
        reasoning_effort=options.get("reasoning_effort", "medium"),
    )
    auditor.validate_live_request(req, packet)
    result, reason, status = None, None, "completed"
    try:
        _, result = recorder.call(len(trace) + 1, "audit", req, saved["evidence"], lambda s: auditor.validate_response(s, packet))
        # The audit's own token accounting must also be complete and within allowance.
        calls = ledger.calls_for(db, iid)
        last = calls[-1]
        if last["usage_status"] != "complete":
            raise Stopped("unknown_audit_usage")
        if last["input_tokens"] > last["input_reservation"] or last["output_tokens"] > last["max_output_tokens"] or ledger.charged_tokens(calls) > saved["config"]["max_total_tokens"]:
            raise Stopped("audit_usage_exceeded_budget")
    except Stopped as exc:
        status, reason = "incomplete", str(exc)
    with db:
        db.execute("INSERT INTO critic_audits VALUES (?,?,?,?,?,?,?)",
                   (iid, status, result["verdict"] if status == "completed" else "incomplete",
                    encode(result) if result else None, reason, auditor.RUBRIC_VERSION, now()))


def export(db, iid, directory):
    row = ledger.rows(db, "SELECT * FROM critic_investigations WHERE investigation_id=?", (iid,))[0]
    audit = ledger.rows(db, "SELECT * FROM critic_audits WHERE investigation_id=?", (iid,))
    for key in ("config", "snapshot", "final_report", "checks"):
        row[key] = json.loads(row[key]) if row[key] else None
    row["audit"] = audit[0] if audit else None
    if row["audit"] and row["audit"]["payload"]:
        row["audit"]["payload"] = json.loads(row["audit"]["payload"])
    row["calls"] = ledger.calls_for(db, iid)
    for call in row["calls"]:
        for key in ("request", "response", "validated"):
            call[key] = json.loads(call[key]) if call[key] else None
    row["trace"] = ledger.compact_trace(db, iid)
    destination = Path(directory) / "investigations" / iid
    write_json(destination / "investigation.json", row)
    summary = {k: row[k] for k in ("investigation_id", "status", "stop_reason", "checks")}
    summary.update({"audit_status": row["audit"]["status"] if row["audit"] else "not_run",
                    "evaluator_assessment": row["audit"]["verdict"] if row["audit"] else None,
                    "calls": len(row["calls"]), "export": str(destination / "investigation.json")})
    write_json(Path(directory) / "critic_investigation_latest.json", summary)
    return summary


def run(db, report, directory, *, config, critic_settings, client=None, env_file=None,
        api_key_env="NRP_LLM_API_KEY", mode="live"):
    if mode not in {"live", "replay"}:
        raise ValueError("Unknown investigation mode")
    if mode == "replay" and client is None:
        raise ValueError("Replay requires an offline client")
    config = ct.settings(config)
    iid, saved = identity(report, config, critic_settings, mode)
    old = ledger.rows(db, "SELECT * FROM critic_investigations WHERE investigation_id=?", (iid,))
    if old:
        saved = json.loads(old[0]["snapshot"])
        if db.execute("SELECT 1 FROM critic_audits WHERE investigation_id=?", (iid,)).fetchone():
            return export(db, iid, directory)
    else:
        with db:
            db.execute("INSERT INTO critic_investigations VALUES (?,?,?,?,?,NULL,?,?,NULL,NULL,?,?)",
                       (iid, report["evaluation_id"], report["round_id"], mode, "running", encode(config), encode(saved), now(), now()))
    critic_settings = saved["critic"]
    recorder = Recorder(
        db, iid, config, client=client, env_file=env_file, critic_settings=critic_settings,
        api_key_env=api_key_env,
    )
    evidence, visible, history = saved["evidence"], ct.initial_evidence(saved["evidence"]), []
    audit_reserve = config["max_audit_input_bytes"] + ENVELOPE_ALLOWANCE + config["auditor"]["max_output_tokens"]
    final_reserve = config["max_input_bytes"] + ENVELOPE_ALLOWANCE + critic_settings["max_output_tokens"]
    final, reason, status = None, "hop_limit", "completed"
    try:
        for step in range(1, config["max_hops"] + 1):
            req = hop_request(report, evidence, visible, history, config, critic_settings)
            # Stop looking for more evidence while preserving room for synthesis and audit.
            cached = db.execute("SELECT phase FROM critic_agent_calls WHERE investigation_id=? AND step_number=?", (iid, step)).fetchone()
            if cached and cached[0] == "final":
                reason = old[0]["stop_reason"] or "token_budget"
                break
            if not cached:
                blocked = recorder.can_dispatch(req, future_reserve=final_reserve + audit_reserve)
                if blocked in {"token_budget", "input_size_limit"}:
                    reason = blocked
                    break
            call_id, decision = recorder.call(step, "hop", req, visible, lambda s: ct.validate_hop(s, report, visible),
                                              future_reserve=final_reserve + audit_reserve)
            if decision["action"] == "finalize":
                history.append({"step_number": step, "decision": decision, "retrieval": None})
                reason = "critic_ready"
                break
            result = ct.retrieve(decision, report, evidence)
            new_count = len(set(result) - set(visible))
            arguments = ct.arguments(decision)
            with db:
                db.execute("INSERT OR IGNORE INTO critic_retrievals VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (call_id, iid, decision["tool"], encode(arguments), "available" if result else "unavailable",
                            encode(sorted(visible)), encode(sorted(result)), new_count, encode(result), now()))
            history.append({"step_number": step, "decision": decision,
                            "retrieval": {"evidence_ids": sorted(result), "new_evidence_count": new_count,
                                          "status": "available" if result else "unavailable"}})
            visible.update(result)
            if not new_count:
                reason = "no_new_evidence"
                break
        _, final = recorder.call(len(history) + 1, "final", final_request(visible, history, critic_settings, report), visible,
                                 lambda s: critic.validate_response(s, report, visible), future_reserve=audit_reserve)
    except Stopped as exc:
        status, reason = "incomplete", str(exc)
    except BaseException:
        ledger.finish(db, iid, "interrupted", "interrupted_no_retry")
        raise
    ledger.finish(db, iid, status, reason, final)
    checks = automatic_checks(db, iid, saved, final)
    if checks["execution_status"] != "passed" and status == "completed":
        ledger.finish(db, iid, "incomplete", checks["execution_status"], final)
    with db:
        db.execute("UPDATE critic_investigations SET checks=? WHERE investigation_id=?", (encode(checks), iid))
    _audit(db, iid, saved, recorder, final, checks)
    return export(db, iid, directory)
