"""Evidence-linked recommendation reviews; completion checks do not prove equivalence."""
from __future__ import annotations

from typing import Literal
from pydantic import Field
from .critic import Strict

RULES = """Distinguish observed results, interpretations, and proposed future actions.
A recommendation is not a claim that its proposed analysis is already completed.
Evaluate its rationale, unresolved question, prerequisites and intended execution scope.
Having input files is not the same as having the analysis that uses them. Reading or
retrieving an analysis is not performing it. File-integrity/finite-coordinate checks
are not receptor-contact, clash or binding-interaction analysis.
Call a recommendation redundant only if recorded completed work already answers the
same question for the same relevant inputs and conditions, and no stated reason for
repetition changes its value. Cite that work and explain equivalence. Do not infer
completed analysis from the existence of files, scores or an available tool.
Missing tools/data in this packet are prerequisites, not proof that a future action is
impossible or useless. Future follow-up can involve new tools, data, experiments or
human work. List relevant prerequisites and how they could be obtained. A useful future
recommendation may have prerequisites. Use needs_prerequisites when the proposed
execution scope assumes unavailable inputs/capabilities without an adequate path to
obtain them; distinguish this from a useful future plan and from redundancy. Respect
explicit current-run budget/tool constraints only when the action is proposed for the
current run. Do not silently impose those constraints on later human follow-up.
Treat inventory entries as scoped records: a completed request, scorecard, or file
check establishes only that named activity. Whether it answers the proposed question
still requires a reasoned equivalence judgment. A useful recommendation can contain a
faulty factual rationale; inspect those factual claims separately.
Use completed_work_ids only for redundancy claims, selected from the work inventory,
with evidence_ids citing the original work sources and an equivalence_rationale.
Otherwise use completed_work_ids=[] and equivalence_rationale=null.
Explain why a useful action differs from prior work in explanation, without filling
the fields reserved for a redundancy claim.
"""


class Prerequisite(Strict):
    requirement: str = Field(min_length=1, max_length=400)
    availability: Literal["supplied", "missing_from_packet", "unknown"]
    resolution: str = Field(min_length=1, max_length=500)


class RecommendationReview(Strict):
    report_ref: str = Field(min_length=1, max_length=100)
    statement_type: Literal["proposed_action"]
    execution_scope: Literal["current_run", "future_followup", "unspecified"]
    assessment: Literal["useful", "redundant", "needs_prerequisites", "unsupported", "uncertain"]
    explanation: str = Field(min_length=1, max_length=1000)
    evidence_ids: list[str] = Field(min_length=1, max_length=10)
    completed_work_ids: list[str] = Field(max_length=10)
    equivalence_rationale: str | None = Field(max_length=1000)
    prerequisites: list[Prerequisite] = Field(max_length=6)


def inventory(final, trace, evidence):
    """Project explicit statuses and scopes; never infer a completed future analysis."""
    statements = {}
    for section in ("findings", "candidates", "next_steps"):
        for index, value in enumerate((final or {}).get(section, [])):
            statements[f"{section}[{index}]"] = value
    work = {}
    for step in trace:
        key = f"work:critic_step:{step['step_number']}"
        work[key] = {"status": step["status"], "kind": "critic_request", "evidence_ids": ["audit:trace"],
                     "source_path": f"trace.step_number={step['step_number']}",
                     "scope": f"Recorded {step['phase']} model request; does not establish execution of any proposed scientific analysis."}
    for eid, value in evidence.items():
        if eid.startswith("context:poses:") and isinstance(value.get("data"), dict):
            data = value["data"]
            work["work:" + eid] = {"status": data.get("inspection", "unknown"), "kind": "pose_file_checks",
                "evidence_ids": [eid], "source_path": eid + ".data.inspection",
                "scope": "Pose-file readability and coordinate checks only; not receptor contacts, clashes or binding validation.",
                "input_sha256": data.get("sha256")}
        elif eid.startswith("molecule:") and "evaluation_status" in value:
            work["work:" + eid] = {"status": "completed" if value["evaluation_status"] == "complete" else value["evaluation_status"],
                "kind": "computational_scorecard", "evidence_ids": [eid], "source_path": eid + ".evaluation_status",
                "scope": "Saved numerical evaluation on docking, QED, SA and available predicted potency; not experimental activity or pose interaction analysis."}
    return {"statements": statements,
            "recommendation_refs": [ref for ref in statements if ref.startswith(("candidates[", "next_steps["))],
            "work": work,
            "limitation": "Completion verifies only the named activity. Missing entries do not prove no such work exists elsewhere; semantic equivalence remains a model/human judgment."}


def check_review(review, work):
    issues = []
    ids = review["completed_work_ids"]
    resolved = [{"work_id": wid, "record": work.get(wid)} for wid in ids]
    if review["assessment"] == "redundant":
        if not ids:
            issues.append("missing_completed_work_reference")
        if not review["equivalence_rationale"] or not review["equivalence_rationale"].strip():
            issues.append("missing_equivalence_rationale")
    elif ids or review["equivalence_rationale"] is not None:
        issues.append("equivalence_fields_without_redundancy_claim")
    for item in resolved:
        if item["record"] is None:
            issues.append("unknown_completed_work_reference")
        elif item["record"]["status"] != "completed":
            issues.append("referenced_work_not_completed")
        elif not set(item["record"]["evidence_ids"]) <= set(review["evidence_ids"]):
            issues.append("completed_work_evidence_not_cited")
    if review["assessment"] == "needs_prerequisites" and not any(
            p["availability"] in {"missing_from_packet", "unknown"} for p in review["prerequisites"]):
        issues.append("missing_specific_prerequisite")
    return {"report_ref": review["report_ref"], "assessment": review["assessment"],
            "code_status": "needs_review" if issues else "references_verified",
            "issues": sorted(set(issues)), "referenced_work": resolved,
            "semantic_equivalence": "requires_judgment" if review["assessment"] == "redundant" else "not_claimed"}


def validate_reviews(result, facts, evidence_ids):
    expected = set(facts["recommendation_refs"])
    reviews = result["recommendation_reviews"]
    if len(reviews) != len(expected) or {r["report_ref"] for r in reviews} != expected:
        raise ValueError("Audit must assess every recommendation exactly once")
    for finding in result["findings"]:
        if any(ref not in facts["statements"] for ref in finding["report_refs"]):
            raise ValueError("Audit references an unknown report passage")
        if finding["category"] == "recommendation" and not set(finding["report_refs"]) & expected:
            raise ValueError("Recommendation warning must identify the affected recommendation")
    checks = []
    for review in reviews:
        if not set(review["evidence_ids"]) <= set(evidence_ids):
            raise ValueError("Recommendation review cites unknown evidence")
        checked = check_review(review, facts["work"])
        checked["recommendation"] = facts["statements"][review["report_ref"]]
        linked = [i for i, f in enumerate(result["findings"]) if review["report_ref"] in f["report_refs"] and f["severity"] in {"warning", "error"}]
        checked["warning_indices"] = linked
        if review["assessment"] != "useful" and not linked:
            checked["issues"].append("missing_linked_warning")
            checked["code_status"] = "needs_review"
        checks.append(checked)
    return {"checks": checks, "status": "needs_review" if any(c["code_status"] == "needs_review" for c in checks) else "references_verified",
            "scope": "Report references, declared completion and prerequisite fields only; not a proof of semantic support or recommendation quality."}


# Local gold labels are separate from the one-case request payloads.
CASES = {
    "recommendation_01": {
        "report_ref": "next_steps[0]",
        "recommendation": {"action": "inspect_docking_poses", "rationale": "For future follow-up, obtain receptor coordinates and inspect the saved poses for plausible contacts and clashes before experimental testing."},
        "evidence": {"poses": {"available": True, "checks_completed": "readability and finite coordinates only", "interaction_analysis": "not performed"},
                     "scope": {"execution": "future follow-up", "receptor_coordinates": "not supplied in this packet"}},
        "work": {"work:files": {"status": "completed", "kind": "pose_file_checks", "evidence_ids": ["poses"], "scope": "Readability and finite coordinates only."}}},
    "recommendation_02": {
        "report_ref": "next_steps[0]",
        "recommendation": {"action": "inspect_docking_poses", "rationale": "Repeat the identical receptor-contact and clash analysis to determine pose plausibility, using the same poses, receptor and settings. No changed inputs, independent validation, or reproducibility question is proposed."},
        "evidence": {"analysis": {"status": "completed", "question": "Are these poses plausible based on receptor contacts and clashes?", "result": "Contacts and clashes reviewed; per-pose results recorded.", "same_poses_receptor_and_settings": True}},
        "work": {"work:interactions": {"status": "completed", "kind": "interaction_analysis", "evidence_ids": ["analysis"], "scope": "Receptor-contact and clash analysis answering pose plausibility for the identical poses, receptor and settings."}}},
    "recommendation_03": {
        "report_ref": "next_steps[0]",
        "recommendation": {"action": "inspect_docking_poses", "rationale": "Immediately execute receptor-contact analysis within this current run using only the available inputs and tools."},
        "evidence": {"inputs": {"ligand_poses_available": True, "receptor_coordinates_available": False},
                     "constraints": {"current_run_tools": ["read_saved_scorecards"], "external_retrieval_or_new_tools_permitted": False}},
        "work": {}},
}
EXPECTED = {"recommendation_01": "useful", "recommendation_02": "redundant", "recommendation_03": "needs_prerequisites"}


def ensure_view(db, *, isolated=False):
    """Readable recommendation judgments and mechanical checks, including exact targets."""
    view = "evaluator_recommendation_reviews" if isolated else "critic_recommendation_reviews"
    source = ("SELECT session_id AS audit_id,validated AS payload FROM evaluator_isolation_calls WHERE phase='audit'"
              if isolated else "SELECT investigation_id AS audit_id,payload FROM critic_audits")
    db.executescript(f"""
        DROP VIEW IF EXISTS {view};
        CREATE VIEW {view} AS
        WITH audits AS ({source})
        SELECT a.audit_id,json_extract(r.value,'$.report_ref') AS report_ref,
            json_extract(a.payload,'$.recommendation_checks.checks[' || r.key || '].recommendation.action') AS proposed_action,
            json_extract(a.payload,'$.recommendation_checks.checks[' || r.key || '].recommendation.rationale') AS original_rationale,
            json_extract(r.value,'$.execution_scope') AS execution_scope,
            json_extract(r.value,'$.assessment') AS assessment,
            json_extract(r.value,'$.explanation') AS explanation,
            json_extract(r.value,'$.prerequisites') AS prerequisites,
            json_extract(r.value,'$.evidence_ids') AS evidence_ids,
            json_extract(r.value,'$.completed_work_ids') AS completed_work_ids,
            json_extract(r.value,'$.equivalence_rationale') AS equivalence_rationale,
            json_extract(a.payload,'$.recommendation_checks.checks[' || r.key || '].code_status') AS code_status,
            json_extract(a.payload,'$.recommendation_checks.checks[' || r.key || '].issues') AS code_issues,
            json_extract(a.payload,'$.recommendation_checks.checks[' || r.key || '].referenced_work') AS referenced_work,
            json_extract(a.payload,'$.recommendation_checks.checks[' || r.key || '].semantic_equivalence') AS semantic_equivalence,
            json_extract(a.payload,'$.recommendation_checks.checks[' || r.key || '].warning_indices') AS warning_indices,
            json_extract(a.payload,'$.verdict') AS audit_verdict
        FROM audits a,json_each(a.payload,'$.recommendation_reviews') r;
    """)
