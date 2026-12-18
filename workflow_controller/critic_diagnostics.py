"""Readable local validation diagnostics without storing provider exception text."""
from __future__ import annotations

import argparse
from contextlib import closing
import errno
import json
from pathlib import Path
import socket
import sqlite3
import ssl

import httpcore
import httpx
import openai
from pydantic import ValidationError

from .state import encode, file_hash, now, run_lock

# Exact messages owned by our validators, never arbitrary exception/provider prose.
CONTRACT_ERRORS = {
    "Critic must review each generated candidate exactly once; exclude the seed reference":
        ("candidate_set_mismatch", "Review each generated candidate exactly once; exclude the starting seed."),
    "Critic cited unknown evidence": ("unknown_evidence", "The Critic cited an evidence ID absent from its request."),
    "Candidate recommendation must cite its own scorecard": ("missing_scorecard_citation", "A candidate review did not cite its own scorecard."),
    "Critic cannot promote an excluded, incomplete or dominated candidate": ("ineligible_recommendation", "The Critic promoted an excluded, incomplete or dominated candidate."),
    "Critic must discuss reliability": ("missing_reliability", "The Critic did not include a reliability finding."),
    "Critic must cite supplied project context": ("missing_context_citation", "The Critic did not cite the supplied project context."),
    "Hop cites evidence it has not received": ("unseen_evidence", "The Critic cited evidence before retrieving it."),
    "Finalize cannot request a tool": ("finalize_has_arguments", "A finalize decision must leave tool, row_id and round_id null."),
    "Retrieve requires a tool": ("missing_tool", "A retrieval decision did not name a tool."),
    "Unknown retrieval molecule": ("unknown_molecule", "The retrieval selected a molecule outside this round."),
    "Unexpected retrieval molecule": ("unexpected_molecule", "This tool does not accept a molecule selector."),
    "Only prior rounds may be retrieved": ("invalid_history_selector", "History retrieval may only select a prior round."),
    "Audit references an unknown Critic step": ("unknown_step", "The Evaluator cited a Critic step absent from the trace."),
    "Audit cites unknown evidence": ("unknown_audit_evidence", "The Evaluator used an evidence label outside the supplied citation IDs."),
    "Audit must assess every final finding exactly once": ("finding_coverage_mismatch", "The Evaluator must assess every final finding exactly once."),
    "Finding review cites unknown original evidence": ("unknown_finding_evidence", "A finding assessment cited evidence absent from the original packet."),
    "Evidence unseen by the Critic cannot retroactively support a claim": ("retroactive_support", "The Evaluator supported a claim with evidence the Critic had not received."),
    "Incomplete or failed process cannot receive a complete audit verdict": ("incomplete_process_verdict", "A failed or incomplete process must receive an incomplete verdict."),
    "Acceptable verdict contradicts the audit findings": ("contradictory_verdict", "The Evaluator reported a concern or uncertainty but returned acceptable."),
    "Audit must assess every review control exactly once": ("control_coverage_mismatch", "The Evaluator must assess each synthetic review control exactly once."),
    "Citation inventory differs from saved report and trace": ("citation_inventory_mismatch", "The citation inventory does not match the saved report and trace."),
    "Coverage findings require structured citation claims": ("uncheckable_coverage_claim", "A coverage warning omitted its structured citation claim."),
    "Audit must assess every regression case exactly once": ("regression_coverage_mismatch", "The Evaluator must assess every isolated regression case exactly once."),
    "Citation claim targets unknown or duplicate evidence": ("invalid_citation_target", "A citation claim selected unknown or duplicate evidence IDs."),
    "Citation claim has invalid evidence selector": ("invalid_citation_selector", "Use no IDs for no_context_citations; other claims must name evidence IDs."),
    "Visibility claims must use report scope": ("invalid_citation_scope", "Evidence visibility and retrieval claims must use report scope."),
    "Incomplete model response": ("incomplete_response", "The provider did not return exactly one fully stopped response."),
    "Unexpected model response": ("unexpected_response", "The response was a refusal, tool call, or missing text."),
}
SAFE_FIELDS = set("candidates row_id findings evidence_ids next_steps category action rationale text outcome question observations tool round_id verdict summary step_numbers severity finding_reviews finding_index support explanation scientific_checks potency experimental_evidence synthesis uncertainty assessment control_reviews case_id citation_claims kind scope regression_reviews".split())


# Never copy arbitrary class names, messages, args, URLs, headers or response bodies.
# Exact known types keep even a custom exception's name out of the persisted record.
PROVIDER_TYPES = {cls: f"builtins.{cls.__name__}" for cls in (
    Exception, RuntimeError, ValueError, OSError, ConnectionError, ConnectionResetError,
    ConnectionRefusedError, ConnectionAbortedError, BrokenPipeError, TimeoutError, PermissionError)}
for module, names in (
    (socket, "gaierror"),
    (ssl, "SSLError SSLCertVerificationError SSLEOFError SSLZeroReturnError"),
    (httpx, "ConnectError ReadError WriteError CloseError ConnectTimeout ReadTimeout WriteTimeout PoolTimeout "
            "RemoteProtocolError LocalProtocolError ProxyError UnsupportedProtocol HTTPStatusError"),
    (httpcore, "ConnectError ReadError WriteError ConnectTimeout ReadTimeout WriteTimeout PoolTimeout "
               "RemoteProtocolError LocalProtocolError ProxyError UnsupportedProtocol"),
    (openai, "APIConnectionError APITimeoutError APIStatusError BadRequestError AuthenticationError "
             "PermissionDeniedError NotFoundError ConflictError UnprocessableEntityError RateLimitError "
             "InternalServerError APIResponseValidationError"),
):
    for name in names.split():
        PROVIDER_TYPES[getattr(module, name)] = f"{module.__name__}.{name}"

FAILURE_TYPES = {
    "gaierror": "dns_error", "SSLError": "tls_error", "SSLCertVerificationError": "tls_certificate_error",
    "SSLEOFError": "tls_error", "SSLZeroReturnError": "tls_error",
    "ConnectionResetError": "connection_reset", "ConnectionRefusedError": "connection_refused",
    "ConnectionAbortedError": "connection_aborted", "BrokenPipeError": "broken_pipe",
    "TimeoutError": "timeout", "APITimeoutError": "timeout", "ConnectTimeout": "connect_timeout",
    "ReadTimeout": "read_timeout", "WriteTimeout": "write_timeout", "PoolTimeout": "pool_timeout",
    "ConnectError": "connect_error", "ReadError": "read_error", "WriteError": "write_error",
    "CloseError": "close_error", "RemoteProtocolError": "remote_protocol_error",
    "LocalProtocolError": "local_protocol_error", "ProxyError": "proxy_error",
    "UnsupportedProtocol": "unsupported_protocol",
}
FAILURE_SUMMARIES = {
    "dns_error": "Name resolution failed", "tls_error": "The TLS connection failed",
    "tls_certificate_error": "TLS certificate verification failed",
    "connection_reset": "The connection was reset", "connection_refused": "The connection was refused",
    "connection_aborted": "The connection was aborted", "broken_pipe": "Writing to the connection failed (broken pipe)",
    "timeout": "The request timed out", "connect_timeout": "Opening the connection timed out",
    "read_timeout": "Reading the response timed out", "write_timeout": "Writing the request timed out",
    "pool_timeout": "Waiting for an available connection timed out", "connect_error": "Opening the connection failed",
    "read_error": "Reading from the connection failed", "write_error": "Writing to the connection failed",
    "close_error": "Closing the connection failed", "remote_protocol_error": "The peer violated the HTTP protocol",
    "local_protocol_error": "The client violated the HTTP protocol", "proxy_error": "The proxy connection failed",
    "unsupported_protocol": "The requested transport protocol is unsupported",
}
ERRNO_FAILURES = {errno.ECONNRESET: "connection_reset", errno.ECONNREFUSED: "connection_refused",
                  errno.ECONNABORTED: "connection_aborted", errno.EPIPE: "broken_pipe", errno.ETIMEDOUT: "timeout"}
MAX_EXCEPTION_DEPTH = 8


def provider_exception_type(exc):
    return PROVIDER_TYPES.get(type(exc), "unrecognized_exception") if exc is not None else "unavailable"


def provider_details(exc):
    """Bounded structured facts from the causal chain; never stringify exceptions."""
    details = {"version": 1, "failure_category": "unknown", "exception_chain": []}
    current, relation, seen = exc, "raised", set()
    while current is not None and id(current) not in seen and len(seen) < MAX_EXCEPTION_DEPTH:
        seen.add(id(current))
        kind = provider_exception_type(current)
        node = {"type": kind, "relation": relation}
        category = FAILURE_TYPES.get(kind.rsplit(".", 1)[-1])
        if category and not (category == "timeout" and details["failure_category"].endswith("_timeout")):
            details["failure_category"] = category
        if type(current) in PROVIDER_TYPES:
            if isinstance(current, OSError) and not isinstance(current, ssl.SSLError):
                number = current.errno
                if type(number) is int and -(2**31) <= number < 2**31:
                    node["errno"] = number
                    details["os_errno"] = number
                    # gaierror numbers belong to a separate namespace, not errno.
                    if (not isinstance(current, socket.gaierror) and number in ERRNO_FAILURES
                            and not (number == errno.ETIMEDOUT and details["failure_category"].endswith("_timeout"))):
                        details["failure_category"] = ERRNO_FAILURES[number]
            status = getattr(current, "status_code", None)
            if isinstance(current, httpx.HTTPStatusError):
                status = current.response.status_code
            if type(status) is int and 100 <= status <= 599:
                node["http_status"] = status
                details["http_status"] = status
        details["exception_chain"].append(node)
        # Match Python's explicit cause/context precedence. Suppressed unrelated
        # context must not be presented as the cause of this failure.
        if current.__cause__ is not None:
            current, relation = current.__cause__, "cause"
        elif not current.__suppress_context__:
            current, relation = current.__context__, "context"
        else:
            current = None
    details["chain_end"] = "unavailable" if exc is None else (
        "cycle" if current is not None and id(current) in seen else "depth_limit" if current is not None else "complete")
    if details["exception_chain"]:
        details["cause_type"] = details["exception_chain"][-1]["type"]
    # HTTP status is observed evidence, not a guess from exception prose.
    if "http_status" in details and details["failure_category"] == "unknown":
        details["failure_category"] = "http_error" if details["http_status"] >= 400 else "response_error"
    return details


def describe(exc, raw=None, *, provider=False):
    details = {}
    if provider:
        details = provider_details(exc)
        summary = FAILURE_SUMMARIES.get(details["failure_category"], "The model request failed")
        if "http_status" in details:
            summary += f" (HTTP {details['http_status']})"
        return "request_error", summary + "; its outcome may be uncertain. No automatic retry.", details
    if isinstance(exc, json.JSONDecodeError):
        return "invalid_json", "The response was not valid JSON.", {"line": exc.lineno, "column": exc.colno}
    if isinstance(exc, ValidationError):
        details["issues"] = [{"field": [x if type(x) is int or x in SAFE_FIELDS else "<unexpected_field>" for x in e["loc"]],
                              "type": e["type"]} for e in exc.errors(include_input=False, include_context=False, include_url=False)[:20]]
        return "schema_mismatch", "The response did not match the required fields or allowed values.", details
    code, summary = CONTRACT_ERRORS.get(str(exc), ("validation_error", "Local response validation failed; inspect the saved response."))
    if code == "candidate_set_mismatch" and raw:
        try:
            from .critic_tools import parse_json
            value = parse_json(raw["choices"][0]["message"]["content"])
            if any(r.get("row_id") == "seed_reference" for r in value.get("candidates", []) if isinstance(r, dict)):
                code, summary = "seed_in_candidate_list", "The starting seed was included in the candidate list; it belongs only in baseline comparisons."
        except (ValueError, KeyError, TypeError, IndexError):
            pass
    return code, summary, details


def record(db, call_id, exc, raw=None, *, source="runtime", provider=False):
    code, summary, details = describe(exc, raw, provider=provider)
    exception_type = provider_exception_type(exc).rsplit(".", 1)[-1] if provider else type(exc).__name__
    with db:
        db.execute("INSERT OR IGNORE INTO critic_call_diagnostics VALUES (?,?,?,?,?,?,?,?)",
                   (call_id, code, summary, encode(details), source, file_hash(__file__), exception_type, now()))


def backfill(db):
    """Add current-validator explanations without changing historical outcomes or calls."""
    from . import critic, critic_auditor, critic_tools
    from .critic_investigation import _content
    from .critic_trace import rows
    added = 0
    calls = rows(db, """SELECT c.*,i.snapshot FROM critic_agent_calls c JOIN critic_investigations i USING(investigation_id)
        LEFT JOIN critic_call_diagnostics d USING(call_id) WHERE c.status='failed' AND d.call_id IS NULL""")
    for call in calls:
        raw = json.loads(call["response"]) if call["response"] else None
        if raw is None:
            record(db, call["call_id"], None, source="retrospective_current_validator", provider=True)
        else:
            packet = json.loads(json.loads(call["request"])["request"]["messages"][1]["content"])
            report = json.loads(call["snapshot"])["report"]
            try:
                content = _content(raw)
                if call["phase"] == "hop":
                    critic_tools.validate_hop(content, report, packet["evidence"])
                elif call["phase"] == "final":
                    critic.validate_response(content, report, packet["evidence"])
                else:
                    critic_auditor.validate_response(content, packet)
            except (ValueError, KeyError, TypeError) as exc:
                record(db, call["call_id"], exc, raw, source="retrospective_current_validator")
            else:
                # Current code may differ; do not invent a historical failure explanation.
                continue
        added += 1
    return added


def main():
    parser = argparse.ArgumentParser(description="Add local diagnostics to failed Critic calls; never sends model requests")
    parser.add_argument("--database", required=True)
    args = parser.parse_args()
    path = Path(args.database).resolve()
    from .evaluation import ensure_schema
    with run_lock(path.parent), closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
        ensure_schema(db)
        print(encode({"diagnostics_added": backfill(db)}))


if __name__ == "__main__":
    main()
