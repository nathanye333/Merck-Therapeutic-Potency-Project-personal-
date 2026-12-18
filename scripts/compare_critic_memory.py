"""Frozen, single-final-call Critic comparison. No generation, docking, audits or hops."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import platform
import re
from pathlib import Path
import sqlite3
import tempfile
from importlib.metadata import version

from experiment_memory import critic_cases, structure_context, verified_edits
from experiment_memory.critic_cases import CURRENT_PREFIX, PREFIX
from workflow_controller import critic, critic_context, critic_investigation as ci, critic_scorecard, critic_tools, evaluation
from workflow_controller import critic_audit_wire, critic_comparison, generation, molecule_metrics, state
from workflow_controller.critic_comparison import database_hash
from workflow_controller.generation import read_api_key, NRPGenerator
from workflow_controller.state import ExperimentStore, digest, encode


def save(path, data):
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def reconstruct(store, root, last_round, *, selector=False):
    """Rebuild only recorded fields. Missing descriptor and potency tables stay absent."""
    provenance = {}
    def archived(folder, name):
        path = folder / (name + ".json")
        provenance[str(path.relative_to(root))] = sha(path)
        return read(path)

    manifest = None
    run_id = None
    if selector:
        base = root/"selector/B_ON"
        first = archived(base/"round_001", "config")
        # The two Week 8 exports split the *same* run across two archive folders.
        run = "memory_ablation_B_on_214349c0ca28"
        companion = root/"memory/early_AB/runs"/run
        ledger = archived(companion, "multi_round_report")
        if (archived(companion/"round_001","config") != first or first["round"]["run_id"] != run
                or ledger["run_id"] != run or ledger["rounds_completed"] != 2 or last_round != 2):
            raise ValueError("Selector companion run mismatch")
    else:
        base = root
    for rid in range(1, last_round + 1):
        folder = base / f"round_{rid:03d}"
        rows = archived(folder, "candidates")
        if selector:
            analysis = archived(folder, "docking_analysis")
            entries = [x["metrics"] for x in ledger["history"] if x["round_id"] == rid]
            observed = {r["candidate_id"]:r["docking"]["measurement"]["score"] for r in rows
                        if (r.get("docking") or {}).get("status") == "completed"}
            ranked = {r["candidate_id"]:r["score"] for r in analysis["ranking"]}
            if (len(entries) != 1 or entries[0]["status"] != "completed" or entries[0]["proposed"] != len(rows)
                    or entries[0]["docked_ok"] != len(observed) or analysis["run_id"] != run
                    or analysis["round_id"] != rid or observed != ranked):
                raise ValueError("Selector ranking/candidate/ledger mismatch")
            identifiers = first["round"] if rid == 1 else {"round_id":rid,"run_id":run}
            config = {"round":identifiers, "run_manifest":first["run_manifest"]}
            summary = {"round_id":rid,"run_id":run,"status":entries[0]["status"]}
            plan_folder = companion/f"round_{rid:03d}"
        else:
            config = archived(folder, "config")
            summary = archived(folder, "summary")
            plan_folder = folder
        identifiers = config["round"]
        if manifest is None:
            manifest, run_id = config["run_manifest"], identifiers["run_id"]
            store.db.execute("INSERT INTO run VALUES (1,?)", (encode(manifest),))
        if (config["run_manifest"] != manifest or identifiers["run_id"] != run_id or
            summary["run_id"] != run_id or identifiers["round_id"] != rid or summary["round_id"] != rid):
            raise ValueError("Frozen round identity or component manifest mismatch")
        store.db.execute("INSERT INTO rounds VALUES (?,?,?,'','',?)",
                         (rid, encode(identifiers), summary["status"], encode(summary)))
        store.set_stage(rid, "screening", "completed", rows)
        if not selector or rid == 2:
            plan = archived(plan_folder, "round_spec")
            plan["_planner_request"] = archived(plan_folder, "planner_request")
            if plan["round_id"] != f"r{rid}" or plan["_planner_request"]["round_id"] != f"r{rid}":
                raise ValueError("Mismatched planning round")
            store.set_stage(rid, "planning", "completed", plan)
        for row in rows:
            cid = row.get("candidate_id")
            if cid and row.get("canonical_smiles"):
                store.add_molecule(rid, row)
            status = row.get("prediction_status")
            if cid and status and status != "not_requested":
                store.set_stage(rid, "prediction:" + cid, status, row.get("prediction"))
            dock = row.get("docking")
            if dock:
                if dock["round_id"] != rid or dock["candidate_id"] != cid:
                    raise ValueError("Ambiguous reconstructed attempt")
                # Archive row key, not an original SQLite cache key.
                store.db.execute("INSERT INTO attempts VALUES (?,?,?,?,?)",
                                 (f"archive_r{rid}_{cid}", rid, cid, dock["status"], encode(dock)))
    store.db.commit()
    return provenance


def runtime_identity():
    modules = (critic, critic_context, critic_tools, ci, evaluation, critic_scorecard,
               critic_cases, structure_context, verified_edits, critic_audit_wire,
               critic_comparison, generation, molecule_metrics, state)
    paths = {m.__name__: Path(m.__file__).resolve() for m in modules}
    paths["comparison_script"] = Path(__file__).resolve()
    return {"implementation": {name: sha(path) for name, path in paths.items()},
            "versions": {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                         **{k:version(k) for k in ("rdkit","pydantic","pydantic-core","numpy","openai","httpx")}}}


def grounding_request(control, report, model):
    """Rebuild a v2 final request, allowing only the declared grounding treatment."""
    payload = json.loads(control["messages"][1]["content"])
    evidence = payload["evidence"]
    settings = {"model": model, "max_output_tokens": 6000}
    legacy = ci.final_request(evidence, [], settings, report)
    legacy["messages"][0]["content"] = legacy["messages"][0]["content"].removesuffix(critic.GROUNDING_RULES)
    if legacy != control:
        raise ValueError("Control differs from v2 final request")
    expected_scores = {"molecule:" + r["row_id"]: r for r in report["molecules"]}
    if {k:v for k,v in evidence.items() if k.startswith("molecule:")} != expected_scores:
        raise ValueError("Control scorecard mismatch")
    revised = dict(evidence)
    current = False
    for key, wrapped in evidence.items():
        if not key.startswith((CURRENT_PREFIX, PREFIX)):
            continue
        row = wrapped["data"]
        is_current = key.startswith(CURRENT_PREFIX)
        prefix = CURRENT_PREFIX if is_current else PREFIX
        rid = report["round_id"] if is_current else report["round_id"] - 1
        if (key != f"{prefix}{row['candidate_id']}:{rid}" or row["round_id"] != rid
                or digest(row) != wrapped["source_snapshot_sha256"] or "comparison" in row):
            raise ValueError("Invalid v2 edit case identity")
        dock = row["child_dock"]
        parent = row["parent_dock"]
        predicted = row["predicted_dock"]
        if ((dock is not None) != (row["child_attempt_status"] == "docked")
                or (parent is not None) != (row["parent_attempt_status"] == "docked")
                or (parent is not None and not 1 <= row["parent_attempt_round"] < rid)
                or (predicted is not None and row["prediction_stage_status"] != "completed")):
            raise ValueError("Incompatible v2 comparison operands")
        for other, field in ((parent, "parent_minus_child_dock"), (predicted, "prediction_minus_child_dock")):
            expected = None if other is None or dock is None else round(other - dock, 8)
            if row[field] != expected:
                raise ValueError("Inconsistent v2 difference")
        if is_current:
            score = expected_scores.get(row["scorecard_evidence_id"], {})
            if (score.get("role") != "candidate" or score.get("molecule_id") != row["candidate_id"]
                    or dock is None or score["metrics"]["docking_score"] != dock):
                raise ValueError("Current edit differs from scorecard")
            current = True
        data = row | {"comparison": critic_cases.comparison_readout(row)}
        revised[key] = wrapped | {"data": data, "source_snapshot_sha256": digest(data)}
    if not current:
        raise ValueError("Grounding comparison requires a current edit case")
    return ci.final_request(revised, [], settings, report)


def verify_pair(case, contrast, model):
    """Recheck the exact treatment, scorecard, schema and transport in both arms."""
    report = case["validator_report"]
    rid = report["round_id"]
    if contrast == "grounding":
        control = case["arms"]["OFF"]["request"]
        treated = case["arms"]["ON"]["request"]
        if (grounding_request(control, report, model) != treated
                or case["fixed_history"] != {"tool":"history","round_id":rid-1,"row_id":None}
                or any(ci.input_size(r) > critic_tools.DEFAULTS["max_input_bytes"] for r in (control, treated))):
            raise ValueError("Frozen grounding treatment mismatch or size limit")
        return
    prefix = {"history":PREFIX, "current":CURRENT_PREFIX}[contrast]
    if case["fixed_history"] != {"tool":"history", "round_id":rid-1, "row_id":None}:
        raise ValueError("Frozen history selector mismatch")
    requests = {}
    for arm in ("OFF","ON"):
        req = case["arms"][arm]["request"]
        evidence = json.loads(req["messages"][1]["content"])["evidence"]
        expected = ci.final_request(evidence, [], {"model":model, "max_output_tokens":6000}, report)
        if req != expected or ci.input_size(req) > critic_tools.DEFAULTS["max_input_bytes"]:
            raise ValueError("Frozen wire request mismatch")
        scores = {k:v for k,v in evidence.items() if k.startswith("molecule:")}
        if scores != {"molecule:"+r["row_id"]:r for r in report["molecules"]}:
            raise ValueError("Frozen validator scorecard mismatch")
        requests[arm] = evidence
    off,on = requests["OFF"],requests["ON"]
    added = [k for k in on if k.startswith(prefix)]
    if (not added or sorted(added) != sorted(case["added"])
            or {k:v for k,v in on.items() if k not in added} != off):
        raise ValueError("Frozen treatment contrast mismatch")
    for key in added:
        item = on[key]["data"]
        expected_round = rid if contrast == "current" else rid-1
        if (item["round_id"] != expected_round or key != f"{prefix}{item['candidate_id']}:{expected_round}"
                or on[key]["source_snapshot_sha256"] != digest(item)):
            raise ValueError("Frozen evidence identity mismatch")
        if contrast == "current":
            scored = scores.get(item["scorecard_evidence_id"], {})
            if (scored.get("molecule_id") != item["candidate_id"] or item["child_dock"] is None
                    or scored["metrics"]["docking_score"] != item["child_dock"]):
                raise ValueError("Current case differs from scored candidate")


def freeze(db, rid, root, model, saved_report=None, *, contrast="history", derive_descriptors=False, partial_selector=False):
    if saved_report is None:
        data = evaluation.snapshot(db, rid)
        if derive_descriptors:
            for row in data["molecules"]:
                if row.get("canonical_smiles"):
                    row["descriptors"] = molecule_metrics.calculate_metrics(row["canonical_smiles"])
        report = evaluation.evaluate(data) | {"input_snapshot": data, "evaluation_id": "freeze_" + digest(data)[:24]}
        if derive_descriptors:
            report["limitations"].append("QED and SA were recomputed retrospectively from archived SMILES. Docking is archived.")
        if partial_selector:
            report["limitations"].append("Partial archival reconstruction: R2 settings include only run/round IDs. "
                                         "Component identity comes from the same run's R1 manifest. The R1 planning snapshot is unavailable.")
        report = critic_scorecard.highlight_scorecard(report, critic_scorecard.settings(None))
    else:
        report = saved_report
        data = report["input_snapshot"]
        if report["round_id"] != rid or data["round_id"] != rid:
            raise ValueError("Saved scorecard round mismatch")
        stored = db.execute("SELECT payload FROM round_evaluations WHERE evaluation_id=? AND round_id=?",
                            (report["evaluation_id"], rid)).fetchone()
        if not stored or json.loads(stored[0])["input_snapshot"] != data:
            raise ValueError("Saved scorecard does not match this database evaluation")
        expected = critic_scorecard.highlight_scorecard(json.loads(stored[0]), report.get("critic_scorecard_settings"))
        for field in ("molecules", "counts", "policy", "highlight", "limitations", "conclusion"):
            if report.get(field) != expected[field]:
                raise ValueError("Saved scorecard content differs from its database evaluation")
    model = critic.validate_settings({"model": model, "max_output_tokens": 6000})["model"]
    fixed_history = {"tool": "history", "round_id": rid-1, "row_id": None}
    arms = {}
    for arm in ("OFF", "ON"):
        config = critic_context.settings({"structural_history": contrast == "current" or arm == "ON",
                                         "current_structural_outcomes": contrast == "current" and arm == "ON",
                                         "history_rounds": 1})
        ctx = critic_context.collect(db, report, root/f"round_{rid:03d}", config)
        view = report | {"critic_context": ctx}
        all_evidence = critic.evidence_for(view)
        visible = critic_tools.initial_evidence(all_evidence)
        visible.update(critic_tools.retrieve(fixed_history, view, all_evidence))
        req = ci.final_request(visible, [], {"model": model, "max_output_tokens": 6000}, view)
        if ci.input_size(req) > critic_tools.DEFAULTS["max_input_bytes"]:
            raise ValueError("Request exceeds production investigation byte limit")
        arms[arm] = {"request": req, "context_id": ctx["context_id"]}
    prefix = CURRENT_PREFIX if contrast == "current" else PREFIX
    treatment = json.loads(arms["ON"]["request"]["messages"][1]["content"])["evidence"]
    validator = {k: report[k] for k in ("round_id", "molecules")}
    validator["critic_context"] = {"configured": True}
    case = {"validator_report": validator, "arms": arms, "added": [k for k in treatment if k.startswith(prefix)],
            "current_snapshot_sha256": digest(data), "fixed_history": fixed_history}
    verify_pair(case, contrast, model)
    return case


def prepare(args):
    if args.selector_evidence and args.rounds != [2]:
        raise ValueError("Selector archive supports only --rounds 2")
    if args.derive_descriptors and not (args.archive or args.selector_evidence):
        raise ValueError("Retrospective descriptors are only supported for archive reconstruction")
    out = args.out
    out.mkdir(parents=True, exist_ok=False)
    cases = {}
    with tempfile.TemporaryDirectory() as temp:
        if args.archive or args.selector_evidence:
            archive_root = (args.archive or args.selector_evidence).resolve()
            root = archive_root/"selector/B_ON" if args.selector_evidence else archive_root
            store = ExperimentStore(Path(temp)/"state.sqlite")
            db = store.db
            source = {"type": "archive_reconstruction",
                      "files_sha256": reconstruct(store, archive_root, max(args.rounds), selector=bool(args.selector_evidence))}
            if args.selector_evidence:
                source["type"] = "selector_B_ON_partial_reconstruction"
                source["missing"] = ["Round 1 plan", "Round 2 config beyond run and round identifiers"]
        else:
            path = args.database.resolve()
            root = path.parent
            db = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True)
            source = {"type": "saved_database"}
        with closing(db):
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            if args.database:
                source["logical_sha256"] = database_hash(db)
            for rid in args.rounds:
                path = out/f"R{rid}.json"
                saved_report = None
                if args.database:
                    scorecard = root/f"round_{rid:03d}"/"critic_scorecard.json"
                    saved_report = read(scorecard)
                    source.setdefault("scorecards_sha256", {})[scorecard.parent.name] = sha(scorecard)
                save(path, freeze(db, rid, root, args.model, saved_report, contrast=args.contrast,
                                  derive_descriptors=args.derive_descriptors, partial_selector=bool(args.selector_evidence)))
                cases[path.name] = sha(path)
    if args.derive_descriptors:
        source["retrospective_descriptors"] = molecule_metrics.metric_provenance()
    manifest = {"format":2, "status":"prepared_no_model_calls", "cases":cases,
                "source":source, "base_url":NRPGenerator.base_url, "model":args.model,
                "contrast":args.contrast, "expected_response_model":args.expected_model, **runtime_identity()}
    save(out/"manifest.json", manifest)
    (out/"manifest.sha256").write_text(sha(out/"manifest.json")+"\n")


def prepare_grounding(args):
    """Replay archived evidence without recalculating descriptors or opening a database."""
    root = args.from_v2
    manifest_path = root / "manifest.json"
    manifest = read(manifest_path)
    if ((root / "manifest.sha256").read_text().strip() != sha(manifest_path)
            or manifest.get("format") != 2 or manifest.get("contrast") != "current"
            or manifest.get("base_url") != NRPGenerator.base_url or not manifest["cases"]
            or set(manifest["cases"]) != {p.name for p in root.glob("R*.json")}):
        raise ValueError("Invalid v2 current-outcomes freeze")
    prepared = {}
    for name, expected in manifest["cases"].items():
        path = root / name
        if not re.fullmatch(r"R[1-9][0-9]*\.json", name) or path.is_symlink() or sha(path) != expected:
            raise ValueError("Changed v2 frozen case")
        old = read(path)
        report = old["validator_report"]
        if name != f"R{report['round_id']}.json" or report['round_id'] < 2:
            raise ValueError("Invalid frozen round identity")
        control = old["arms"]["ON"]["request"]
        treated = grounding_request(control, report, manifest["model"])
        case = {k:old[k] for k in ("validator_report", "fixed_history", "current_snapshot_sha256")}
        case["arms"] = {"OFF":{"request":control}, "ON":{"request":treated}}
        verify_pair(case, "grounding", manifest["model"])
        prepared[name] = case
    args.out.mkdir(parents=True, exist_ok=False)
    for name, case in prepared.items():
        save(args.out/name, case)
    result = manifest | {"contrast":"grounding", "cases":{n:sha(args.out/n) for n in prepared},
                         "source":{"type":"frozen_v2_current_ON", "manifest_sha256":sha(manifest_path),
                                   "v2_manifest":manifest}, **runtime_identity()}
    save(args.out/"manifest.json", result)
    (args.out/"manifest.sha256").write_text(sha(args.out/"manifest.json") + "\n")


def validate_prepared(folder):
    path = folder/"manifest.json"
    receipt = folder/"manifest.sha256"
    if not receipt.is_file() or receipt.read_text().strip() != sha(path):
        raise ValueError("Missing or changed manifest receipt; prepare a new comparison")
    manifest = read(path)
    if (manifest.get("format") != 2 or manifest.get("base_url") != NRPGenerator.base_url
            or manifest.get("contrast") not in ("history","current","grounding")):
        raise ValueError("Invalid comparison manifest")
    for key, local in runtime_identity().items():
        if manifest.get(key) != local:
            raise ValueError(f"Local {key} mismatch; prepare again in this environment")
    provenance = manifest["source"].get("retrospective_descriptors")
    if provenance is not None and provenance != molecule_metrics.metric_provenance():
        raise ValueError("Descriptor calculator provenance mismatch")
    cases = {}
    if not manifest["cases"] or set(manifest["cases"]) != {p.name for p in folder.glob("R*.json")}:
        raise ValueError("Frozen case inventory mismatch")
    for name, expected in manifest["cases"].items():
        path = folder/name
        if not re.fullmatch(r"R[1-9][0-9]*\.json", name) or path.is_symlink() or sha(path) != expected:
            raise ValueError("Frozen file mismatch")
        case = read(path)
        rid = case["validator_report"]["round_id"]
        if type(rid) is not int or rid < 2 or name != f"R{rid}.json":
            raise ValueError("Frozen round identity mismatch")
        verify_pair(case, manifest["contrast"], manifest["model"])
        cases[rid] = case
    return manifest, cases


def schedule(rounds, pairs):
    for pair in range(1, pairs+1):
        for i,rid in enumerate(rounds):
            arms = ("OFF","ON") if (pair+i)%2 else ("ON","OFF")
            for arm in arms:
                yield pair, rid, arm


def summarize(calls, contrast="history"):
    rows = []
    for pair, rid in sorted({(v["pair"], v["round"]) for v in calls}):
        legs = {c["arm"]: c for c in calls if (c["pair"],c["round"]) == (pair,rid)}
        row = {"round": rid, "pair": pair, "status": {k:v["status"] for k,v in legs.items()}}
        if all(legs.get(k,{}).get("status") == "validated" for k in ("OFF","ON")):
            a,b = legs["OFF"],legs["ON"]
            if not a["raw"].get("model") or a["raw"]["model"] != b["raw"].get("model"):
                row["comparison"] = "provider_model_mismatch_or_missing"
            else:
                def actions(c):
                    return {v["row_id"]:v["action"] for v in c["parsed"]["candidates"]}
                before, after = actions(a), actions(b)
                row["changed_candidate_actions"] = {k:[v,after[k]] for k,v in before.items() if after[k]!=v}
                row["chemical_grounding_review"] = {
                    "status":"pending_human_review", "supported_edit_and_site":None,
                    "correct_comparator_and_score_direction":None, "prediction_only_respected":None,
                    "unsupported_causal_claims":None, "changed_next_step_with_supported_reason":None,
                    "evidence_ids_and_quotes":[]}

                row["next_steps"] = {k:[s["action"] for s in v["parsed"]["next_steps"]] for k,v in legs.items()}
                row["claims_for_review"] = {k:[item for field in ("findings","candidates","next_steps")
                                                for item in v["parsed"][field]] for k,v in legs.items()}
                if contrast != "grounding":
                    row["new_evidence_citations_ON"] = sorted({key for item in row["claims_for_review"]["ON"]
                                                              for key in item["evidence_ids"] if key.startswith(CURRENT_PREFIX if contrast == "current" else PREFIX)})
        rows.append(row)
    return rows


def execute(args, client=None):
    manifest, cases = validate_prepared(args.prepared)
    if args.live and client is None:
        from openai import OpenAI
        client = OpenAI(base_url=NRPGenerator.base_url, api_key=read_api_key(args.env_file),
                        timeout=180, max_retries=0)
    args.out.mkdir(parents=True, exist_ok=False)
    save(args.out/"source_manifest.json", manifest)
    calls = []
    pinned_model = manifest.get("expected_response_model")
    for pair,rid,arm in schedule(sorted(cases), args.pairs):
        case = cases[rid]
        request = case["arms"][arm]["request"]
        evidence = json.loads(request["messages"][1]["content"])["evidence"]
        directory = args.out/f"R{rid}_pair{pair}_{arm}"
        directory.mkdir()
        save(directory/"request.json", request)
        record = {"round":rid, "pair":pair, "arm":arm, "request_sha256":digest(request),
                  "input_bytes":ci.input_size(request), "status":"not_run", "raw":None, "parsed":None}
        if args.live:
            record["status"] = "reserved"
            save(directory/"record.json", record)
            try:
                raw = client.chat.completions.create(**request).model_dump(mode="json")
                record["raw"] = raw
                resolved = raw.get("model")
                if not isinstance(resolved, str) or not resolved or (pinned_model and resolved != pinned_model):
                    record["model_mismatch"] = {"expected":pinned_model, "returned":resolved}
                    raise ValueError("Resolved model mismatch")
                pinned_model = resolved
                record["parsed"] = critic.validate_response(ci._content(raw), case["validator_report"], evidence)
                record["status"] = "validated"
            except Exception as exc:
                record.update(status="failed", error_type=type(exc).__name__)
        save(directory/"record.json", record)
        calls.append(record)
        save(args.out/"summary.json", summarize(calls, manifest["contrast"]))
    print(f"{len(calls)} {'live attempts' if args.live else 'prepared cells, zero API calls'}; {args.out}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prep = sub.add_parser("prepare")
    source = prep.add_mutually_exclusive_group(required=True)
    source.add_argument("--archive", type=Path, help="Week 8 evidence/memory/live_run directory")
    source.add_argument("--selector-evidence", type=Path, help="Week 8 evidence directory (B_ON with matched early_AB companion)")
    source.add_argument("--database", type=Path, help="existing run's state.sqlite")
    prep.add_argument("--rounds", type=int, nargs="+", default=[2,3])
    prep.add_argument("--contrast", choices=("history","current"), default="history",
                      help="Toggle historical examples, or toggle current outcomes with history ON in both arms")
    prep.add_argument("--derive-descriptors", action="store_true",
                      help="Reconstruct QED/SA in memory from archived SMILES for both arms")
    prep.add_argument("--expected-model", help="Optional provider model ID. Otherwise pin the first returned ID across this run.")
    prep.add_argument("--model", default="qwen3-small")
    grounding = sub.add_parser("prepare-grounding", help="v2 current ON vs clarified, same evidence")
    grounding.add_argument("--from-v2", type=Path, required=True)
    run = sub.add_parser("run")
    run.add_argument("--prepared", type=Path, required=True)
    run.add_argument("--live", action="store_true")
    run.add_argument("--env-file", type=Path)
    run.add_argument("--pairs", type=int, choices=range(1,6), default=3)
    for p in (prep,grounding,run):
        p.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "prepare":
        if min(args.rounds)<2 or len(set(args.rounds))!=len(args.rounds):
            parser.error("Use distinct review rounds >=2")
        prepare(args)
    elif args.command == "prepare-grounding":
        prepare_grounding(args)
    else:
        execute(args)
