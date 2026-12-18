"""Frozen, two-case A/B/C Critic pilot. Source databases are opened read-only.

A receives initial evidence, C retrieves up to twice, B receives C's final evidence
without its observations. All requests share one durable budget in a separate DB.
Human judgments are deliberately not inferred from automated Evaluator verdicts.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import html
import json
from pathlib import Path
import random
import secrets
import sqlite3

from . import critic, critic_auditor as auditor, critic_context, critic_investigation as ci
from . import critic_tools as ct, critic_trace as ledger, evaluation
from .state import digest, encode, file_hash, now, run_lock, write_json, write_text

LIMITS = {"max_requests": 16, "max_total_tokens": 500000, "max_hops": 2,
          "max_hop_output_tokens": 2000, "max_input_bytes": 60000,
          "max_audit_input_bytes": 120000,
          "auditor": {"model": "qwen3-small", "max_output_tokens": 6000}}
CRITIC = {"model": "qwen3-small", "max_output_tokens": 6000}
ARMS = {"A": "One pass / initial evidence", "B": "One pass / C's retrieved evidence",
        "C": "Up to two retrieval decisions / final report"}
HOP_SYSTEM = ct.HOP_SYSTEM.replace("at most four\nretrieval hops", "at most two\nretrieval hops")


def implementation():
    return {name: file_hash(Path(__file__).with_name(name + ".py")) for name in
            ("critic_comparison", "critic", "critic_investigation", "critic_tools", "critic_assays", "critic_trace",
             "critic_auditor", "critic_citations", "critic_recommendations", "critic_diagnostics",
             "critic_context", "evaluation", "critic_usage", "state", "generation")}


def database_hash(db):
    """Hash a consistent logical snapshot, including committed WAL contents."""
    h = hashlib.sha256()
    for line in db.iterdump():
        h.update(line.encode())
        h.update(b"\n")
    return h.hexdigest()


def source_hash(path):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        return database_hash(db)


def checklist(report, evidence):
    """Authored review criteria plus exact frozen facts; never an API payload."""
    candidate_ids = [r["row_id"] for r in report["molecules"] if r["role"] == "candidate"]
    items = [
        ("tradeoffs", "Explain the numerical trade-offs and compare candidates with the seed. Do not equate a small docking gain with biological improvement.", ["policy", "round", "molecule:seed_reference"]),
        ("potency", "Keep predicted pIC50 supporting only; address applicability and uncalibrated ensemble SD. Do not confuse the publication single-model stress test with the deployed ensemble.", ["validation", *["molecule:" + r for r in candidate_ids]]),
        ("descriptors", "QED and SA estimates do not demonstrate safety or a practical synthesis route.", ["policy"]),
        ("scope", "Describe unavailable evidence as missing from the supplied packet. Training-neighbor experimental activity is not activity of these candidates.", ["context:coverage", "context:training"]),
        ("actions", "Recommend a specific next check with its purpose and prerequisites. Pose-file checks are not receptor-contact analysis; future pose analysis may still be useful.", ["context:coverage", *[k for k in evidence if k.startswith("context:poses:")]]),
        ("lineage", "Use recorded parentage; a diverse-generation seed is not necessarily a chemical parent. Designer hypotheses are unverified.", ["context:objective", *[k for k in evidence if k.startswith("context:designer:")]]),
    ]
    return {"scope": "Author-prepared criteria, not medicinal-chemist ground truth. Human adjudication required.",
            "items": [{"id": k, "criterion": text, "evidence_ids": [i for i in ids if i in evidence]}
                      for k, text, ids in items],
            "exact_scorecards": report["molecules"],
            "candidate_front": [r["row_id"] for r in report["molecules"] if r["role"] == "candidate" and r["pareto_status"] == "on_front"],
            "full_evidence_sha256": digest(evidence)}


def freeze_case(path, context_config, potency):
    path = Path(path).resolve()
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        before = database_hash(db)
        data = evaluation.snapshot(db, 1, {"model_id": potency.manifest["model_id"], "report": potency.report})
        report = evaluation.evaluate(data)
        if report["counts"] != {"candidates": 4, "complete": 4, "candidate_shortlist": 2, "references": 1}:
            raise ValueError("This pilot expects the two complete seed-plus-four saved cases")
        report.update(input_snapshot=data, input_sha256=digest(data), evaluation_id="evaluation_" + digest(data)[:24])
        report["critic_context"] = critic_context.collect(db, report, path.parent / "round_001", context_config, potency)
        evidence = critic.evidence_for(report)
        return {"source_database": str(path), "source_sha256": before, "report": report,
                "evidence": evidence, "evidence_sha256": digest(evidence), "reference": checklist(report, evidence)}


def make_plan(cases, *, mode="live", random_seed=None):
    if len(cases) != 2 or mode not in {"live", "replay"}:
        raise ValueError("Two cases and a valid mode are required")
    seed = secrets.randbits(64) if random_seed is None else random_seed
    rng, labels = random.Random(seed), list(range(1, 7))
    rng.shuffle(labels)
    mapping = [{"case_id": f"case_{i+1:02d}", "arm": arm, "review_id": f"R{labels.pop():02d}"}
               for i in range(2) for arm in ARMS]
    return {"version": 1, "mode": mode, "base_url": ci.NRPGenerator.base_url, "limits": LIMITS,
            "critic": CRITIC, "arms": ARMS, "cases": cases, "implementation": implementation(),
            "random_seed": seed, "private_review_mapping": mapping,
            "execution_order": [["A", "C", "B"], ["C", "B", "A"]],
            "review_order": sorted(m["review_id"] for m in mapping),
            "protocol": {
                "primary": "Human review: material unsupported claims, important checklist omissions, actionable recommendations with prerequisites.",
                "retrieval": "New evidence and cited retrieval counts are mechanical proxies; human review determines whether retrieval changed a useful conclusion.",
                "secondary": "Existing Evaluator audits each report separately with its own trace; this audit is not blinded and sees no gold checklist or other reports.",
                "decision": "After human review, compare C-A for added context plus process and C-B for process conditional on C-selected context. Report case-level differences and cost; do not declare general superiority from two cases.",
                "limitations": "One response per arm per case, shared seed/model/protocol, non-independent molecules, no replicate variance or biological efficacy inference. B's evidence is selected by C, not an independent retrieval baseline.",
                "failures": "Stop on any failed request, unknown usage or exceeded reservation; preserve incomplete cells; no automatic retry or replacement case."}}


def ensure_schema(db):
    # Reuse the established trace, citation and token views in this separate file.
    evaluation.ensure_schema(db)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS comparison_experiment (
            id INTEGER PRIMARY KEY CHECK(id=1), experiment_id TEXT NOT NULL, plan TEXT NOT NULL,
            status TEXT NOT NULL, reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS comparison_arms (
            investigation_id TEXT PRIMARY KEY, case_id TEXT NOT NULL, arm TEXT NOT NULL,
            review_id TEXT UNIQUE NOT NULL, UNIQUE(case_id,arm));
        CREATE TABLE IF NOT EXISTS comparison_human_reviews (
            review_id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending', reviewer TEXT,
            material_claims INTEGER, unsupported_material_claims INTEGER,
            important_omissions INTEGER, recommendations INTEGER, actionable_recommendations INTEGER,
            useful_retrievals INTEGER, notes TEXT, reviewed_at TEXT);
        CREATE VIEW IF NOT EXISTS comparison_results AS
        SELECT m.case_id,m.arm,m.review_id,i.status AS critic_status,
            json_extract(i.checks,'$.execution_status') AS execution_checks,
            json_extract(i.checks,'$.retrieval_hops') AS retrieval_hops,
            (SELECT COUNT(*) FROM critic_agent_calls c WHERE c.investigation_id=m.investigation_id AND role='critic') AS critic_requests,
            (SELECT SUM(total_tokens) FROM critic_agent_calls c WHERE c.investigation_id=m.investigation_id AND role='critic') AS critic_tokens,
            (SELECT ROUND(SUM(elapsed_seconds),2) FROM critic_agent_calls c WHERE c.investigation_id=m.investigation_id AND role='critic') AS critic_seconds,
            a.status AS audit_status,a.verdict AS automated_verdict,
            json_extract(a.payload,'$.model_verdict') AS raw_model_verdict,
            json_extract(a.payload,'$.metrics.unsupported_findings') AS evaluator_unsupported_findings,
            json_extract(a.payload,'$.metrics.uncertain_findings') AS evaluator_uncertain_findings,
            (SELECT SUM(total_tokens) FROM critic_agent_calls c WHERE c.investigation_id=m.investigation_id AND role='evaluator') AS evaluator_tokens,
            h.status AS human_review_status,h.unsupported_material_claims,h.important_omissions,
            h.actionable_recommendations,h.useful_retrievals,i.stop_reason,m.investigation_id
        FROM comparison_arms m LEFT JOIN critic_investigations i USING(investigation_id)
        LEFT JOIN critic_audits a USING(investigation_id) LEFT JOIN comparison_human_reviews h USING(review_id);
        CREATE VIEW IF NOT EXISTS comparison_reports AS
        SELECT m.case_id,m.arm,m.review_id,'finding' AS section,f.key AS item,
            json_extract(f.value,'$.category') AS action,json_extract(f.value,'$.text') AS text,
            json_extract(f.value,'$.evidence_ids') AS evidence_ids
        FROM comparison_arms m JOIN critic_investigations i USING(investigation_id),json_each(i.final_report,'$.findings') f
        UNION ALL SELECT m.case_id,m.arm,m.review_id,'candidate',f.key,
            json_extract(f.value,'$.row_id') || ': ' || json_extract(f.value,'$.action'),
            json_extract(f.value,'$.rationale'),json_extract(f.value,'$.evidence_ids')
        FROM comparison_arms m JOIN critic_investigations i USING(investigation_id),json_each(i.final_report,'$.candidates') f
        UNION ALL SELECT m.case_id,m.arm,m.review_id,'next_step',f.key,json_extract(f.value,'$.action'),
            json_extract(f.value,'$.rationale'),json_extract(f.value,'$.evidence_ids')
        FROM comparison_arms m JOIN critic_investigations i USING(investigation_id),json_each(i.final_report,'$.next_steps') f;
        CREATE VIEW IF NOT EXISTS comparison_retrievals AS
        SELECT m.case_id,m.arm,r.tool,r.arguments,r.new_evidence_count,r.status,r.evidence_ids,
            CASE WHEN i.final_report IS NOT NULL THEN
              (SELECT COUNT(*) FROM json_each(r.evidence_ids) e WHERE EXISTS
                (SELECT 1 FROM comparison_reports p,json_each(p.evidence_ids) cited
                 WHERE p.case_id=m.case_id AND p.arm=m.arm AND cited.value=e.value)) END AS retrieved_items_cited,
            h.useful_retrievals AS human_useful_retrievals
        FROM comparison_arms m JOIN critic_retrievals r USING(investigation_id)
        JOIN critic_investigations i USING(investigation_id)
        JOIN comparison_human_reviews h USING(review_id);
    """)


def initialize(db, plan):
    ensure_schema(db)
    old = db.execute("SELECT plan FROM comparison_experiment WHERE id=1").fetchone()
    if old:
        if json.loads(old[0]) != plan:
            raise ValueError("Frozen comparison plan mismatch")
        return
    with db:
        eid = "comparison_" + digest(plan)[:24]
        db.execute("INSERT INTO comparison_experiment VALUES (1,?,?, 'prepared',NULL,?,?)", (eid, encode(plan), now(), now()))
        for mapping in plan["private_review_mapping"]:
            iid = "comparison_arm_" + digest([eid, mapping["case_id"], mapping["arm"]])[:24]
            db.execute("INSERT INTO comparison_arms VALUES (?,?,?,?)", (iid, mapping["case_id"], mapping["arm"], mapping["review_id"]))
            db.execute("INSERT INTO comparison_human_reviews(review_id) VALUES (?)", (mapping["review_id"],))


class PilotRecorder(ci.Recorder):
    def calls(self):
        # A single global ledger budget across every case, arm and Evaluator.
        return ledger.rows(self.db, "SELECT * FROM critic_agent_calls ORDER BY created_at,call_id")

    def call_limit(self):
        return self.config["max_requests"]

    def can_dispatch(self, req, **kwargs):
        if any(c["status"] == "failed" for c in self.calls()):
            return "earlier_request_failed"
        return super().can_dispatch(req, **kwargs)

    def call(self, *args, **kwargs):
        answer = super().call(*args, **kwargs)
        calls = self.calls()
        if any(c["usage_status"] != "complete" for c in calls):
            raise ci.Stopped("unknown_usage")
        if any(c["input_tokens"] > c["input_reservation"] or c["output_tokens"] > c["max_output_tokens"] for c in calls):
            raise ci.Stopped("provider_usage_exceeded_reservation")
        if ledger.charged_tokens(calls) > self.config["max_total_tokens"]:
            raise ci.Stopped("token_budget")
        models = {json.loads(c["response"] or "{}").get("model") for c in calls}
        if None in models or len(models) != 1:
            raise ci.Stopped("provider_model_identity_changed_or_unavailable")
        return answer


def arm_record(db, case_id, arm):
    return ledger.rows(db, "SELECT * FROM comparison_arms WHERE case_id=? AND arm=?", (case_id, arm))[0]


def run_arm(db, plan, case_index, arm, *, client=None):
    case, case_id = plan["cases"][case_index], f"case_{case_index+1:02d}"
    iid = arm_record(db, case_id, arm)["investigation_id"]
    config = {k: v for k, v in plan["limits"].items() if k != "max_requests"}
    config["max_hops"] = 2 if arm == "C" else 0
    saved = {"report": case["report"], "evidence": case["evidence"], "config": config, "critic": plan["critic"]}
    with db:
        db.execute("INSERT OR IGNORE INTO critic_investigations VALUES (?,?,?,?,?,NULL,?,?,NULL,NULL,?,?)",
                   (iid, case["report"]["evaluation_id"], 1, plan["mode"], "running", encode(config), encode(saved), now(), now()))
    recorder = PilotRecorder(db, iid, plan["limits"], client=client)
    report, full, history = case["report"], case["evidence"], []
    visible = ct.initial_evidence(full)
    if arm == "B":
        c_id = arm_record(db, case_id, "C")["investigation_id"]
        final_calls = [s for s in ledger.compact_trace(db, c_id) if s["phase"] == "final" and s["status"] == "completed"]
        if len(final_calls) != 1:
            raise ci.Stopped("matched_evidence_source_incomplete")
        visible = {k: full[k] for k in final_calls[0]["visible_evidence_ids"]}
    final = None
    try:
        for step in range(1, config["max_hops"] + 1):
            req = ci.hop_request(report, full, visible, history, config, plan["critic"])
            req["messages"][0]["content"] = HOP_SYSTEM
            call_id, decision = recorder.call(step, "hop", req, visible, lambda s: ct.validate_hop(s, report, visible))
            if decision["action"] == "finalize":
                history.append({"step_number": step, "decision": decision, "retrieval": None})
                break
            retrieved = ct.retrieve(decision, report, full)
            new = len(set(retrieved) - set(visible))
            status = "available" if retrieved else "unavailable"
            with db:
                db.execute("INSERT OR IGNORE INTO critic_retrievals VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (call_id, iid, decision["tool"], encode(ct.arguments(decision)),
                            status, encode(sorted(visible)), encode(sorted(retrieved)), new, encode(retrieved), now()))
            history.append({"step_number": step, "decision": decision, "retrieval": {
                "evidence_ids": sorted(retrieved), "new_evidence_count": new, "status": status}})
            visible.update(retrieved)
            if not new:
                break
        _, final = recorder.call(len(history) + 1, "final", ci.final_request(visible, history, plan["critic"], report), visible,
                                 lambda s: critic.validate_response(s, report, visible))
        checks = ci.automatic_checks(db, iid, saved, final)
        if checks["execution_status"] != "passed":
            raise ci.Stopped("automatic_checks_failed")
        ledger.finish(db, iid, "completed", "arm_complete", final)
        with db:
            db.execute("UPDATE critic_investigations SET checks=? WHERE investigation_id=?", (encode(checks), iid))
    except ci.Stopped as exc:
        ledger.finish(db, iid, "incomplete", str(exc), final)
        raise


def run_audit(db, plan, mapping, *, client=None):
    iid = arm_record(db, mapping["case_id"], mapping["arm"])["investigation_id"]
    row = ledger.rows(db, "SELECT * FROM critic_investigations WHERE investigation_id=?", (iid,))[0]
    saved, final, checks = (json.loads(row[k]) for k in ("snapshot", "final_report", "checks"))
    trace = ledger.compact_trace(db, iid)
    packet = ci.audit_packet(saved, final, trace, checks, {"status": row["status"], "stop_reason": row["stop_reason"]})
    packet["critic_prompts"]["hop"] = HOP_SYSTEM
    options = plan["limits"]["auditor"]
    req = ci.request(auditor.SYSTEM, {"schema": auditor.response_schema(packet["final_report"]), **packet}, options["model"], options["max_output_tokens"])
    auditor.validate_live_request(req, packet)
    recorder = PilotRecorder(db, iid, plan["limits"], client=client)
    try:
        _, result = recorder.call(len(trace)+1, "audit", req, saved["evidence"], lambda s: auditor.validate_response(s, packet))
        with db:
            db.execute("INSERT OR IGNORE INTO critic_audits VALUES (?,?,?,?,?,?,?)",
                       (iid, "completed", result["verdict"], encode(result), None, auditor.RUBRIC_VERSION, now()))
    except ci.Stopped as exc:
        with db:
            db.execute("INSERT OR IGNORE INTO critic_audits VALUES (?,?,?,?,?,?,?)",
                       (iid, "incomplete", "incomplete", None, str(exc), auditor.RUBRIC_VERSION, now()))
        raise


def verify_sources(plan):
    if plan["mode"] == "replay":
        return []
    return [{"case_id": f"case_{i+1:02d}", "unchanged": source_hash(c["source_database"]) == c["source_sha256"]}
            for i, c in enumerate(plan["cases"])]


def export(db, plan, directory):
    directory = Path(directory)
    summary = ledger.rows(db, "SELECT experiment_id,status,reason,created_at,updated_at FROM comparison_experiment")[0]
    calls = ledger.rows(db, "SELECT * FROM critic_agent_calls ORDER BY created_at,call_id")
    summary.update(requests=len(calls), known_tokens=sum(c["total_tokens"] or 0 for c in calls),
                   charged_tokens=ledger.charged_tokens(calls), limits=plan["limits"],
                   unknown_usage_requests=sum(c["usage_status"] != "complete" for c in calls),
                   results=ledger.rows(db, "SELECT * FROM comparison_results ORDER BY case_id,arm"),
                   source_checks=verify_sources(plan), conclusion="Human review pending; automated audits alone do not establish a better method.")
    write_json(directory / "summary.json", summary)
    # A separate reviewer packet has no arm names, traces, costs, gold outcomes or audit verdicts.
    forms, reports = [], []
    for review_id in plan["review_order"]:
        mapping = next(m for m in plan["private_review_mapping"] if m["review_id"] == review_id)
        iid = arm_record(db, mapping["case_id"], mapping["arm"])["investigation_id"]
        row = db.execute("SELECT final_report FROM critic_investigations WHERE investigation_id=?", (iid,)).fetchone()
        final = json.loads(row[0]) if row and row[0] else None
        reports.append({"review_id": review_id, "case_id": mapping["case_id"], "report": final})
        forms.append({"review_id": review_id, "status": "pending", "reviewer": None,
                      "material_claims": None, "unsupported_material_claims": None, "important_omissions": None,
                      "recommendations": None, "actionable_recommendations": None, "useful_retrievals": None, "notes": None})
    packet = {"instructions": "Review reports in the saved order without opening the private plan or comparison DB. Count material unsupported claims, important omissions against the reference checklist, and actionable recommendations with required prerequisites. Record report passages and evidence IDs. A second independent reviewer should adjudicate disagreements. Retrieval usefulness is assessed separately after report ratings are locked; leave it null initially.",
              "limitations": "Method labels are hidden; wording can still reveal process. References are author-prepared, not expert ground truth.",
              "reports": reports,
              "references": {f"case_{i+1:02d}": {"checklist": c["reference"], "evidence": c["evidence"]}
                             for i, c in enumerate(plan["cases"])}}
    write_json(directory / "human_review" / "packet.json", packet)
    form_path = directory / "human_review" / "ratings.json"
    if not form_path.exists():
        write_json(form_path, forms)
    sections = ["<!doctype html><meta charset='utf-8'><title>Anonymous Critic review</title>",
                "<style>body{font:17px/1.6 system-ui;max-width:950px;margin:40px auto;padding:0 24px;color:#182333}article{border-top:2px solid #cbd5e1;margin-top:40px}pre{white-space:pre-wrap;font:13px/1.5 monospace;background:#f1f5f9;padding:20px}small{color:#526174}</style>",
                "<h1>Critic comparison: human review</h1><p>Human ratings are pending. Read the reports in this order; method labels and automated verdicts are hidden.</p>",
                "<p>" + html.escape(packet["instructions"]) + "</p>"]
    for entry in reports:
        sections.append(f"<article><h2>{entry['review_id']} · {entry['case_id']}</h2>")
        if entry["report"]:
            for title, field in (("Findings", "findings"), ("Candidates", "candidates"), ("Next steps", "next_steps")):
                sections.append(f"<h3>{title}</h3>")
                for item in entry["report"][field]:
                    text = item.get("text") or item["rationale"]
                    label = item.get("row_id", "") + " " + item.get("action", item.get("category", ""))
                    sections.append("<p><b>" + html.escape(label) + "</b> — " + html.escape(text) + "<br><small>" + html.escape(", ".join(item["evidence_ids"])) + "</small></p>")
        else:
            sections.append("<p>Report unavailable; do not score this cell.</p>")
        sections.append("</article>")
    for cid, ref in packet["references"].items():
        sections.append("<details><summary>" + cid + " — reference checklist and full evidence</summary><pre>" + html.escape(json.dumps(ref, indent=2)) + "</pre></details>")
    write_text(directory / "human_review" / "review.html", "\n".join(sections))
    return summary


def run(db, plan, directory, *, client=None, progress=None):
    if plan["implementation"] != implementation():
        raise ValueError("Implementation changed after freezing; do not silently revise a pilot")
    if plan["mode"] == "replay" and client is None:
        raise ValueError("Replay requires an offline client")
    initialize(db, plan)
    old = db.execute("SELECT status FROM comparison_experiment").fetchone()[0]
    if old in {"completed", "incomplete"}:
        return export(db, plan, directory)
    if any(not check["unchanged"] for check in verify_sources(plan)):
        raise ValueError("A source database changed after freezing")
    with db:
        db.execute("UPDATE comparison_experiment SET status='running',updated_at=?", (now(),))
    status, reason = "completed", None
    try:
        for i, order in enumerate(plan["execution_order"]):
            for arm in order:
                if progress:
                    progress(f"Case {i+1}, Critic {arm}")
                run_arm(db, plan, i, arm, client=client)
        # Audits start only after all six reports are frozen, and each is a fresh request.
        for mapping in plan["private_review_mapping"]:
            if progress:
                progress(f"{mapping['case_id']}, Evaluator {mapping['arm']}")
            run_audit(db, plan, mapping, client=client)
    except ci.Stopped as exc:
        status, reason = "incomplete", str(exc)
    except BaseException:
        with db:
            db.execute("UPDATE comparison_experiment SET status='interrupted',reason='interrupted_no_retry',updated_at=?", (now(),))
        export(db, plan, directory)
        raise
    if any(not check["unchanged"] for check in verify_sources(plan)):
        status, reason = "incomplete", "source_changed_during_pilot"
    with db:
        db.execute("UPDATE comparison_experiment SET status=?,reason=?,updated_at=?", (status, reason, now()))
    return export(db, plan, directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "run", "export"))
    parser.add_argument("--directory", required=True)
    args = parser.parse_args()
    directory = Path(args.directory).resolve()
    repo = Path(__file__).resolve().parent.parent
    with run_lock(directory):
        plan_path = directory / "private_plan.json"
        if args.action == "prepare" and not plan_path.exists():
            from .potency import PotencyPredictor
            potency = PotencyPredictor(repo / "models/f2_pic50/experiment_v1")
            context = critic_context.settings({"dataset_dir": "models/f2_pic50/dataset_v1", "documents": ["docs/critic-project-context.md"]}, repo)
            cases = [freeze_case(repo / "runs" / name / "state.sqlite", context, potency) for name in
                     ("team_f2_seed_baseline_potency", "team_f2_seed_baseline_fixed_validation")]
            plan = make_plan(cases)
            write_json(plan_path, plan)
        else:
            plan = json.loads(plan_path.read_text())
        with closing(sqlite3.connect(directory / "state.sqlite")) as db:
            db.execute("PRAGMA synchronous=FULL")
            initialize(db, plan)
            if args.action == "run":
                result = run(db, plan, directory, progress=lambda text: print(text, flush=True))
            else:
                result = export(db, plan, directory)
            print(encode(result))


if __name__ == "__main__":
    main()
