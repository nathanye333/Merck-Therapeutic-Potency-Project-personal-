"""Matched initial Designer calls from Week 8 live_run. Dry by default, no scoring."""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import platform
import sqlite3
import tempfile
from importlib.metadata import version

from chemistry_scoring.filters import BasicFilterConfig
from docking_selection.fingerprints import Fingerprinter, internal_diversity, tanimoto
from experiment_memory.designer_context import worker_lineages
from experiment_memory.structure_context import canonical_smiles
from experiment_memory.verified_edits import describe_edit
from molecular_designer.designer import load_nrp_client, parse_designer_response, NRP_BASE_URL
from molecular_designer.prompts import build_designer_messages
from molecular_designer.schemas import DesignerRequest
from scripts.compare_critic_memory import read, reconstruct, save, sha
from workflow_controller.state import ExperimentStore, digest

# Distinct historical parents, first attempt only. No conditioning on future outputs.
CASES = ((2, 1), (3, 2))


def runtime():
    root = Path(__file__).resolve().parents[1]
    files = ["scripts/compare_designer_memory.py", "scripts/compare_critic_memory.py",
             "workflow_controller/team_generation.py", "workflow_controller/controller.py",
             "workflow_controller/state.py", "workflow_controller/generation.py",
             "src/docking_selection/fingerprints.py"]
    files += [f"src/experiment_memory/{s}.py" for s in ("critic_cases","designer_context","structure_context","verified_edits")]
    for module in ("molecular_designer", "chemistry_scoring"):
        files.extend(str(p.relative_to(root)) for p in (root/"src"/module).glob("*.py"))
    return {"files":{name:sha(root/name) for name in files}, "python":platform.python_version(),
            "sqlite":sqlite3.sqlite_version, "packages":{k:version(k) for k in
            ("rdkit","numpy","pydantic","pydantic-core","openai","httpx")}}


def freeze(root):
    cases, sources = {}, {}
    def archived(path):
        sources[str(path.relative_to(root))] = sha(path)
        return read(path)

    for rid, number in CASES:
        folder = root/f"round_{rid:03d}"
        cfg = archived(folder/"config.json")
        plan = archived(folder/"round_spec.json")
        worker = plan["workers"][number-1]
        stage = folder/"generation"/f"worker_{number:03d}"
        request = DesignerRequest.model_validate(archived(stage/"designer_request.json"))
        control = archived(stage/"attempt_01/request.json")
        manifest = cfg["run_manifest"]
        gen = manifest["components"]["generator"]
        expected_wire = {"messages":build_designer_messages(request), "model":gen["model"],
                         "temperature":gen["temperature"], "max_tokens":gen["max_output_tokens"],
                         "extra_body":{"chat_template_kwargs":{"enable_thinking":False}}}
        if (cfg["round"]["round_id"] != rid or plan["round_id"] != f"r{rid}"
                or request.round_id != folder.name or worker["mode"] != request.seed.mode
                or worker["seed_id"] != request.seed.seed_id or worker["smiles"] != request.seed.smiles
                or worker["instruction"] != request.seed.instruction or worker["n_propose"] != request.n_for_this_seed
                or request.lineage or control != expected_wire or gen["enable_thinking"] is not False
                or gen["base_url"] != NRP_BASE_URL):
            raise ValueError("Historical assignment or actual first request mismatch")
        with tempfile.TemporaryDirectory() as tmp:
            store = ExperimentStore(Path(tmp)/"replay.sqlite")
            try:
                sources.update(reconstruct(store, root, rid-1))
                previous = read(root/f"round_{rid-1:03d}"/"config.json")
                if previous["run_manifest"] != manifest or previous["round"]["run_id"] != cfg["round"]["run_id"]:
                    raise ValueError("Cross-run history")
                store.db.execute("PRAGMA query_only=ON")
                lineage = worker_lineages(store.db, [worker], before_round=rid,
                                          components=manifest["components"])[worker["worker_id"]]
                history = set()
                for (data,) in store.db.execute("SELECT payload FROM stages WHERE name='screening' AND round_id<?", (rid,)):
                    for row in json.loads(data):
                        smi = canonical_smiles((row.get("proposal") or {}).get("smiles"))
                        if smi:
                            history.add(smi)
            finally:
                store.db.close()
        on = DesignerRequest.model_validate(request.model_dump() | {"lineage":lineage})
        treated = control | {"messages":build_designer_messages(on)}
        cases[f"R{rid}_{worker['worker_id']}"] = {"request":request.model_dump(mode="json"), "lineage":lineage,
                "assignment":worker, "filters":manifest["components"]["chemistry"]["filters"],
                "observed_prior_proposals":sorted(history), "arms":{"OFF":control,"ON":treated}}
    return {"source_sha256":sources, "runtime":runtime(), "cases":cases, "endpoint":NRP_BASE_URL}


def assess(text, case):
    request = DesignerRequest.model_validate(case["request"])
    parsed = parse_designer_response(text, request, BasicFilterConfig(**case["filters"]))
    fp = Fingerprinter()
    parent = canonical_smiles(request.seed.smiles)
    prior = set(case["observed_prior_proposals"])
    rows = []
    for c in parsed.validation.accepted:
        rows.append({"smiles":c.smiles, "unverified_note":c.note, "same_as_seed":c.smiles == parent,
                     "seen_in_prior_proposals":c.smiles in prior, "verified_edit":describe_edit(parent,c.smiles),
                     "parent_similarity":tanimoto(fp.fingerprint(parent), fp.fingerprint(c.smiles)),
                     "generic_scaffold":fp.scaffold(c.smiles, generic=True)})
    return {"batch_valid":parsed.ok, "reasons":parsed.reasons, "accepted":rows,
            "rejected":[asdict(r) for r in parsed.validation.rejected],
            "soft_warnings":parsed.validation.soft_warnings,
            "diversity":internal_diversity([fp.fingerprint(r["smiles"]) for r in rows]),
            "distinct_ring_scaffolds":len({r["generic_scaffold"] for r in rows if r["generic_scaffold"]})}


def run(args):
    # Rebuild from immutable source, including the original wire prompt; reject stale
    # input, renderer, filters or environment before opening a client.
    data = freeze(args.archive)
    if args.command == "prepare":
        args.out.mkdir(parents=True, exist_ok=False)
        save(args.out/"freeze.json", data)
        return
    if data != read(args.prepared/"freeze.json"):
        raise ValueError("Frozen inputs, code, dependencies or archive changed")
    args.out.mkdir(parents=True, exist_ok=False)
    save(args.out/"identity.json", {"freeze_sha256":sha(args.prepared/"freeze.json"),"live":args.live})
    client = load_nrp_client(args.env_file) if args.live else None
    summary = []
    for pair in range(1,args.pairs+1):
        for i,(name,case) in enumerate(data["cases"].items()):
            legs = {}
            for arm in (("OFF","ON") if (pair+i)%2 else ("ON","OFF")):
                directory = args.out/f"{name}_pair{pair}_{arm}"
                directory.mkdir()
                wire = case["arms"][arm]
                save(directory/"request.json",wire)
                record = {"pair":pair,"case":name,"arm":arm,"request_sha256":digest(wire),
                          "status":"reserved" if args.live else "not_run","raw":None,"assessment":None}
                save(directory/"record.json",record)
                if client is not None:
                    try:
                        raw = client.chat.completions.create(**wire).model_dump(mode="json")
                        record["raw"] = raw
                        choices = raw.get("choices") or []
                        if len(choices)!=1 or choices[0].get("finish_reason")!="stop":
                            raise ValueError("Incomplete completion")
                        msg = choices[0]["message"]
                        if msg.get("tool_calls") or msg.get("refusal") or not isinstance(msg.get("content"),str):
                            raise ValueError("Unexpected completion")
                        record["assessment"] = assess(msg["content"],case)
                        record["status"] = "assessed"
                    except Exception as exc:
                        record.update(status="failed",error_type=type(exc).__name__)
                    save(directory/"record.json",record)
                raw = record["raw"] or {}
                result = record["assessment"]
                legs[arm] = {"status":record["status"], "model":raw.get("model"),
                             "fingerprint":raw.get("system_fingerprint")}
                if result is not None:
                    rows = result["accepted"]
                    legs[arm].update(batch_valid=result["batch_valid"], accepted=len(rows),
                                     prior_repeats=sum(r["seen_in_prior_proposals"] for r in rows),
                                     seed_copies=sum(r["same_as_seed"] for r in rows),
                                     diversity=result["diversity"], scaffolds=result["distinct_ring_scaffolds"])
            matched = all(legs[a]["status"] == "assessed" for a in legs)
            for key in ("model", "fingerprint"):
                matched = matched and bool(legs["OFF"][key]) and legs["OFF"][key] == legs["ON"][key]
            summary.append({"pair":pair, "case":name, "arms":legs, "same_backend_verified":matched,
                            "chemical_claims_review":"pending" if args.live else "not_run"})
            save(args.out/"summary.json", summary)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command",required=True)
    prep, execute = subs.add_parser("prepare"), subs.add_parser("run")
    for cmd in (prep,execute):
        cmd.add_argument("--archive",type=Path,required=True,help="Week 8 evidence/memory/live_run")
        cmd.add_argument("--out",type=Path,required=True)
    execute.add_argument("--prepared",type=Path,required=True)
    execute.add_argument("--pairs",type=int,choices=(1,2,3),default=1)
    execute.add_argument("--env-file",type=Path)
    execute.add_argument("--live",action="store_true")
    run(parser.parse_args())
