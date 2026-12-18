"""Mechanical citation facts and checks, separate from scientific support judgments."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from .critic import Strict

SECTIONS = ("findings", "candidates", "next_steps")


class CitationClaim(Strict):
    kind: Literal["no_context_citations", "not_cited", "not_provided", "not_retrieved"]
    scope: Literal["report", "findings", "candidates", "next_steps"]
    evidence_ids: list[str] = Field(max_length=10)


def inventory(final, trace, evidence):
    """Use exact saved IDs and locations; never infer citations from prose."""
    locations = [{"location": f"{section}[{index}]", "section": section,
                  "evidence_ids": sorted(set(row["evidence_ids"]))}
                 for section in SECTIONS for index, row in enumerate((final or {}).get(section, []))]
    final_step = next((s for s in trace if s["phase"] == "final" and s["status"] == "completed"), None)
    final_visible = set(final_step["visible_evidence_ids"]) if final_step else set()
    ids = sorted(set(evidence) | {k for row in locations for k in row["evidence_ids"]})
    records = {}
    for key in ids:
        records[key] = {
            "available": key in evidence,
            "provided_at_steps": [s["step_number"] for s in trace
                                  if s["status"] == "completed" and key in s["visible_evidence_ids"]],
            "retrieved_at_steps": [s["step_number"] for s in trace if key in (s.get("retrieval") or {}).get("evidence_ids", [])],
            "visible_to_final": key in final_visible,
            "cited_at": [r["location"] for r in locations if key in r["evidence_ids"]],
        }
    context_cited = sorted(k for k, r in records.items() if k.startswith("context:") and r["cited_at"])
    context_provided = sorted(k for k in final_visible if k.startswith("context:"))
    return {"version": 1, "report_available": final is not None, "final_visibility_known": final_step is not None,
            "trace_complete": all(s["status"] == "completed" for s in trace),
            "locations": locations, "evidence": records,
            "context_provided_ids": context_provided, "context_cited_ids": context_cited,
            "context_requirement_met": (bool(context_cited) if context_provided else None) if final is not None else None,
            "scope": "Presence and recorded visibility only; a citation does not establish relevance or scientific support. "
                     "Not retrieved by a tool does not mean not provided: initial evidence needs no retrieval."}


def check_claim(claim, facts):
    kind, scope, ids = claim["kind"], claim["scope"], claim["evidence_ids"]
    if len(set(ids)) != len(ids) or any(k not in facts["evidence"] or not facts["evidence"][k]["available"] for k in ids):
        raise ValueError("Citation claim targets unknown or duplicate evidence")
    if (kind == "no_context_citations") != (not ids):
        raise ValueError("Citation claim has invalid evidence selector")
    if kind in {"not_provided", "not_retrieved"} and scope != "report":
        raise ValueError("Visibility claims must use report scope")
    selected = [r for r in facts["locations"] if scope == "report" or r["section"] == scope]
    matches = [{"location": r["location"], "evidence_id": k} for r in selected for k in r["evidence_ids"]
               if (k.startswith("context:") if kind == "no_context_citations" else k in ids)]
    states = [{"evidence_id": k, **facts["evidence"][k]} for k in ids]
    known = facts["report_available"]
    if kind in {"no_context_citations", "not_cited"}:
        contradiction = bool(matches)
        explanation = "Matching citations exist in the specified scope." if contradiction else "No matching citations exist in the specified scope."
    elif kind == "not_provided":
        known = facts["final_visibility_known"]
        contradiction = any(r["visible_to_final"] for r in states)
        explanation = "Target evidence was provided to the final Critic." if contradiction else "Target evidence was not provided to the final Critic."
    else:
        known = facts["trace_complete"]
        contradiction = any(r["retrieved_at_steps"] for r in states)
        explanation = "Target evidence was retrieved by a recorded tool step." if contradiction else "No tool retrieval is recorded for these IDs; they may already have been provided initially."
    status = "not_assessable" if not known else "contradicted" if contradiction else "confirmed"
    return {**claim, "code_result": status, "matching_citations": matches, "evidence_state": states,
            "explanation": explanation if known else "The saved report or trace is incomplete for this check.",
            "review_status": "needs_review" if status != "confirmed" else "presence_verified"}


def review_findings(findings, facts):
    checks = []
    for index, finding in enumerate(findings):
        claims = finding["citation_claims"]
        if finding["category"] == "coverage" and not claims:
            raise ValueError("Coverage findings require structured citation claims")
        for claim_index, claim in enumerate(claims):
            checks.append({"finding_index": index, "claim_index": claim_index, **check_claim(claim, facts)})
    contradictions = sum(c["code_result"] == "contradicted" for c in checks)
    unknown = sum(c["code_result"] == "not_assessable" for c in checks)
    return {"status": "needs_review" if contradictions or unknown else "passed" if checks else "no_presence_claims",
            "checked_claims": len(checks), "contradicted_claims": contradictions, "not_assessable_claims": unknown,
            "checks": checks, "scope": "Structured presence assertions only; unrestricted prose and scientific support still require judgment."}
