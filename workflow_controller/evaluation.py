"""Reproducible, supplemental round evaluation; never selects or docks molecules."""
from __future__ import annotations

import argparse
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3

from .state import digest, encode, file_hash, now, run_lock, write_json, write_text

POLICY = {
    "version": 1, "method": "exploratory_pareto",
    "axes": {"docking_score": "minimize", "qed": "maximize", "sa_score": "minimize"},
    "potency_use": "supporting_only", "include_seed_reference": True,
    "comparison": "exact_unrounded_values", "weighted_score": None,
    "interpretation": "Numerical trade-offs only; no statistical or experimental improvement claim.",
}


def ensure_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS round_evaluations (
            evaluation_id TEXT PRIMARY KEY, round_id INTEGER NOT NULL,
            input_sha256 TEXT NOT NULL, policy TEXT NOT NULL, payload TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS evaluation_active (
            round_id INTEGER PRIMARY KEY, evaluation_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS molecule_evaluations (
            evaluation_id TEXT NOT NULL, row_id TEXT NOT NULL, molecule_id TEXT,
            role TEXT NOT NULL, evaluation_status TEXT NOT NULL, potency_use TEXT NOT NULL,
            pareto_status TEXT NOT NULL, dominated_by TEXT NOT NULL, review_reason TEXT NOT NULL,
            payload TEXT NOT NULL, PRIMARY KEY(evaluation_id,row_id));
        CREATE TABLE IF NOT EXISTS critic_reports (
            report_id TEXT PRIMARY KEY, evaluation_id TEXT NOT NULL, status TEXT NOT NULL,
            request TEXT NOT NULL, response TEXT, error_type TEXT, created_at TEXT NOT NULL);
        CREATE VIEW IF NOT EXISTS molecule_evaluation_results AS
        SELECT r.round_id AS evaluation_round,
            json_extract(m.payload,'$.label') AS molecule, m.role,
            json_extract(m.payload,'$.metrics.docking_score') AS docking_score,
            json_extract(m.payload,'$.docking_vs_seed') AS docking_vs_seed,
            ROUND(json_extract(m.payload,'$.metrics.predicted_pic50'),3) AS predicted_pic50,
            ROUND(json_extract(m.payload,'$.pic50_vs_seed'),3) AS pic50_vs_seed,
            ROUND(json_extract(m.payload,'$.metrics.qed'),3) AS qed,
            ROUND(json_extract(m.payload,'$.metrics.sa_score'),3) AS sa_score,
            json_extract(m.payload,'$.potency_applicability') AS potency_applicability,
            m.evaluation_status, m.potency_use, m.pareto_status, m.dominated_by, m.review_reason,
            m.molecule_id, m.row_id, m.evaluation_id
        FROM evaluation_active a JOIN round_evaluations r USING(evaluation_id)
        JOIN molecule_evaluations m USING(evaluation_id)
        ORDER BY r.round_id, CASE m.role WHEN 'seed_reference' THEN 0 ELSE 1 END,m.row_id;
        CREATE VIEW IF NOT EXISTS critic_findings AS
        SELECT a.round_id, c.report_id, c.status,
            json_extract(f.value,'$.category') AS category,
            json_extract(f.value,'$.text') AS finding,
            json_extract(f.value,'$.evidence_ids') AS evidence_ids
        FROM evaluation_active a JOIN critic_reports c USING(evaluation_id),
            json_each(c.response,'$.validated.findings') f
        WHERE c.status='completed';
        CREATE VIEW IF NOT EXISTS critic_candidate_reviews AS
        SELECT a.round_id,c.report_id,json_extract(f.value,'$.row_id') AS proposal_id,
            json_extract(f.value,'$.action') AS suggested_action,
            json_extract(f.value,'$.rationale') AS rationale,
            json_extract(f.value,'$.evidence_ids') AS evidence_ids
        FROM evaluation_active a JOIN critic_reports c USING(evaluation_id),
            json_each(c.response,'$.validated.candidates') f
        WHERE c.status='completed';
    """)
    from .critic_usage import ensure_schema as ensure_usage_schema
    ensure_usage_schema(db)
    from .critic_trace import ensure_schema as ensure_trace_schema
    ensure_trace_schema(db)


def _rows(db, sql, params=()):
    cursor = db.execute(sql, params)
    return [dict(zip([d[0] for d in cursor.description], row)) for row in cursor]


def _table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _stage(db, rid, name):
    row = db.execute("SELECT payload FROM stages WHERE round_id=? AND name=? AND status='completed'", (rid, name)).fetchone()
    return json.loads(row[0]) if row else None


def _finite(value, lower=None, upper=None):
    return (type(value) in (int, float) and math.isfinite(value)
            and (lower is None or value >= lower) and (upper is None or value <= upper))


def snapshot(db, rid, validation=None):
    """Read this round's screening snapshot, not mutable future molecule/attempt state."""
    record = db.execute("SELECT config,status FROM rounds WHERE id=?", (rid,)).fetchone()
    if not record:
        raise ValueError("Round does not exist")
    config, status = json.loads(record[0]), record[1]
    if status in {"pending", "running"}:
        raise ValueError("Evaluation requires a finished or failed round")
    run = json.loads(db.execute("SELECT manifest FROM run WHERE id=1").fetchone()[0])
    baseline = _stage(db, rid, "seed_baseline")
    molecules = []
    if baseline:
        cid = baseline["candidate_id"]
        # The baseline stage captures the structure used for this specific round.
        molecules.append({"row_id": "seed_reference", "label": "Starting seed", "role": "seed_reference",
                          "candidate_id": cid, "canonical_smiles": baseline.get("canonical_smiles"),
                          "eligible": True, "reasons": []})
    for i, row in enumerate(_stage(db, rid, "screening") or []):
        molecules.append({"row_id": row.get("proposal_id") or f"proposal_{i+1:04d}",
                          "label": f"Candidate {i+1}", "role": "candidate",
                          **{k: row.get(k) for k in ("candidate_id", "canonical_smiles", "eligible", "reasons", "status")}})
    active = db.execute("SELECT model_id FROM potency_active_model WHERE id=1").fetchone() if _table(db, "potency_active_model") else None
    model_id = active[0] if active else None
    model = json.loads(db.execute("SELECT manifest FROM potency_models WHERE model_id=?", (model_id,)).fetchone()[0]) if model_id else None
    if validation is not None and validation["model_id"] != model_id:
        raise ValueError("Validation bundle does not match the active potency model")
    for row in molecules:
        cid, smi = row["candidate_id"], row["canonical_smiles"]
        attempts = _rows(db, "SELECT cache_key,status,payload FROM attempts WHERE candidate_id=? AND round_id<=? ORDER BY round_id DESC,cache_key", (cid, rid))
        # Baselines can reuse an earlier same-run attempt; never choose future work.
        row["docking"] = next((a for a in attempts if json.loads(a["payload"]).get("canonical_smiles") == smi), None)
        if row["docking"]:
            row["docking"]["payload"] = json.loads(row["docking"]["payload"])
            row["docking"]["payload"] = {k: v for k, v in row["docking"]["payload"].items()
                                         if k in {"measurement", "canonical_smiles", "evaluation_role"}}
        descriptors = _rows(db, "SELECT canonical_smiles,qed,sa_score,status,provenance FROM molecule_metrics WHERE molecule_id=? AND canonical_smiles=?", (cid, smi)) if _table(db, "molecule_metrics") else []
        row["descriptors"] = descriptors[0] if descriptors else None
        predictions = _rows(db, """SELECT model_id,predicted_pic50,ensemble_sd,nearest_training_similarity,
            applicability_status,prediction_status FROM molecule_potency_predictions
            WHERE molecule_id=? AND model_id=? AND canonical_smiles=? AND input_sha256=?""",
                           (cid, model_id, smi, digest(smi))) if model_id else []
        row["potency"] = predictions[0] if predictions else None
    return {"round_id": rid, "config": config, "round_status": status, "run_manifest": run,
            "potency_model": model, "validation": validation, "molecules": molecules}


def dominates(a, b):
    """All rows use the same axes and full precision; equal vectors do not dominate."""
    axes = POLICY["axes"]
    x = [a[k] * (1 if direction == "maximize" else -1) for k, direction in axes.items()]
    y = [b[k] * (1 if direction == "maximize" else -1) for k, direction in axes.items()]
    return all(i >= j for i, j in zip(x, y)) and any(i > j for i, j in zip(x, y))


def evaluate(data):
    rows = []
    docker = data["run_manifest"].get("components", {}).get("docker", {})
    synthetic = docker.get("is_synthetic", False)
    for source in data["molecules"]:
        dock, desc, pot = source["docking"] or {}, source["descriptors"] or {}, source["potency"] or {}
        measurement = dock.get("payload", {}).get("measurement") or {}
        compatible = (measurement.get("endpoint"), measurement.get("units"), measurement.get("direction")) == (
            "F2_docking_score", "kcal/mol", "minimize") and not synthetic
        docking_ok = dock.get("status") == "completed" and compatible and _finite(measurement.get("score"))
        descriptors_ok = desc.get("status") == "completed" and _finite(desc.get("qed"), 0, 1) and _finite(desc.get("sa_score"), 1, 10)
        potency_ok = pot.get("prediction_status") == "completed" and _finite(pot.get("predicted_pic50"))
        meta = data.get("potency_model") or {}
        potency_ok &= (meta.get("endpoint"), meta.get("units"), meta.get("direction")) == ("human_thrombin_pic50", "-log10(M)", "maximize")
        eligible = source["eligible"] is True
        complete = eligible and docking_ok and descriptors_ok
        status = "complete" if complete else "incomplete" if eligible else "excluded"
        warnings = []
        if not eligible:
            warnings.append("Excluded by saved screening: " + encode(source.get("reasons") or []))
        if not docking_ok:
            warnings.append("Compatible completed F2 docking unavailable")
        if not descriptors_ok:
            warnings.append("Complete QED and SA descriptors unavailable")
        if potency_ok:
            warnings.append("pIC50 is supporting only: " + str(meta.get("deployment_status", "unvalidated")) + "; " + str(pot.get("applicability_status", "unavailable")))
        else:
            warnings.append("pIC50 unavailable or incompatible")
        docking_score = measurement.get("score") if docking_ok else None
        qed = desc.get("qed") if _finite(desc.get("qed"), 0, 1) else None
        objective = None
        if docking_score is not None and qed is not None:
            from .qed_pen import objective_score as qed_pen_objective
            objective = round(qed_pen_objective(float(docking_score), float(qed)), 6)
        rows.append({"row_id": source["row_id"], "label": source["label"], "molecule_id": source["candidate_id"],
                     "smiles": source["canonical_smiles"], "role": source["role"], "evaluation_status": status,
                     "metrics": {"docking_score": docking_score,
                                 "qed": qed,
                                 "sa_score": desc.get("sa_score") if _finite(desc.get("sa_score"), 1, 10) else None,
                                 "predicted_pic50": pot.get("predicted_pic50") if potency_ok else None,
                                 "objective_score": objective},
                     "potency_use": "supporting_only" if potency_ok else "unavailable",
                     "potency_applicability": pot.get("applicability_status", "unavailable"),
                     "potency_model_id": pot.get("model_id"), "ensemble_sd": pot.get("ensemble_sd"),
                     "nearest_training_similarity": pot.get("nearest_training_similarity"),
                     "warnings": warnings, "docking_vs_seed": None, "pic50_vs_seed": None,
                     "pareto_status": "unavailable", "dominated_by": []})
    reference = next((r for r in rows if r["role"] == "seed_reference"), None)
    pool = [r for r in rows if r["evaluation_status"] == "complete"]
    for row in rows:
        if row in pool:
            row["dominated_by"] = sorted({r["molecule_id"] for r in pool if dominates(r["metrics"], row["metrics"])})
            row["pareto_status"] = "dominated" if row["dominated_by"] else "on_front"
        if reference and row["role"] != "seed_reference" and row["evaluation_status"] != "excluded":
            for metric, name, sign in (("docking_score", "docking_vs_seed", -1), ("predicted_pic50", "pic50_vs_seed", 1)):
                a, b = row["metrics"][metric], reference["metrics"][metric]
                if a is not None and b is not None:
                    row[name] = round(sign * (a-b), 6)
        reason = {"on_front": "Exploratory trade-off on docking, QED and SA; not a validated hit.",
                  "dominated": "Another evaluated molecule is no worse on docking, QED and SA and better on at least one.",
                  "unavailable": "Not included in the Pareto comparison."}[row["pareto_status"]]
        row["review_reason"] = reason + " " + " ".join(row["warnings"])
    candidates = [r for r in rows if r["role"] == "candidate"]
    return {"round_id": data["round_id"], "policy": POLICY, "molecules": rows,
            "counts": {"candidates": len(candidates), "complete": sum(r["evaluation_status"] == "complete" for r in candidates),
                       "candidate_shortlist": sum(r["pareto_status"] == "on_front" for r in candidates),
                       "references": sum(r["role"] == "seed_reference" for r in rows)},
            "conclusion": "Computational trade-offs only. Experimental potency improvement is not established.",
            "limitations": ["pIC50 does not participate in this shortlist.",
                            "Exact numerical Pareto comparisons do not establish statistically meaningful differences.",
                            "Ensemble SD measures model disagreement, not a calibrated confidence interval.",
                            "QED and SA do not establish safety, efficacy, or a feasible synthesis route."],
            "validation": data["validation"], "potency_model": data["potency_model"]}


class RoundEvaluator:
    def __init__(self, *, critic=None, validation=None, context=None, potency=None,
                 investigation=None, critic_scorecard=None, critic_interval=None,
                 planner_objective=None, planner_objective_prompt=None,
                 use_trend_memory=True, display_score=None):
        self.critic, self.validation = critic, validation
        self.context, self.potency = context, potency
        self.investigation = investigation
        self.critic_interval = critic_interval
        self.use_trend_memory = use_trend_memory
        self.planner_objective = planner_objective
        self.planner_objective_prompt = planner_objective_prompt
        self.display_score = display_score
        from .critic_scorecard import settings as scorecard_settings
        self.critic_scorecard = scorecard_settings(critic_scorecard)

    def run(self, db, rid, directory, *, preview=False, on_scorecard=None):
        if not preview:
            ensure_schema(db)
        data = snapshot(db, rid, self.validation)
        identity = {"input": data, "policy": POLICY, "implementation_sha256": file_hash(__file__)}
        signature = digest(identity)
        eid = "evaluation_" + signature[:24]
        old = db.execute("SELECT payload FROM round_evaluations WHERE evaluation_id=?", (eid,)).fetchone() if _table(db, "round_evaluations") else None
        if old:
            report = json.loads(old[0])
        else:
            report = evaluate(data) | {"evaluation_id": eid, "input_sha256": signature,
                                       "implementation_sha256": identity["implementation_sha256"], "input_snapshot": data}
            if not preview:
                with db:
                    db.execute("INSERT INTO round_evaluations VALUES (?,?,?,?,?,?)", (eid,rid,signature,encode(POLICY),encode(report),now()))
                    for row in report["molecules"]:
                        db.execute("INSERT INTO molecule_evaluations VALUES (?,?,?,?,?,?,?,?,?,?)", (
                            eid,row["row_id"],row["molecule_id"],row["role"],row["evaluation_status"],row["potency_use"],
                            row["pareto_status"],encode(row["dominated_by"]),row["review_reason"],encode(row)))
        if not preview:
            with db:
                db.execute("INSERT OR REPLACE INTO evaluation_active VALUES (?,?)", (rid,eid))
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        if not preview:
            write_json(directory / "multi_metric_evaluation.json", report)
        from .qed_pen import is_qed_pen_display
        qed_pen = is_qed_pen_display(
            display_score=getattr(self, "display_score", None),
            objective=self.planner_objective,
            objective_prompt=self.planner_objective_prompt,
        )
        if qed_pen:
            lines = ["# Computational molecule review", "", report["conclusion"], "",
                     "| Molecule | f=F2+10(1-QED) | Docking | QED | SA | Pareto status |",
                     "|---|---:|---:|---:|---:|---|"]
            metric_keys = ("objective_score", "docking_score", "qed", "sa_score")
        else:
            lines = ["# Computational molecule review", "", report["conclusion"], "",
                     "| Molecule | Docking | Predicted pIC50 | QED | SA | Pareto status |",
                     "|---|---:|---:|---:|---:|---|"]
            metric_keys = ("docking_score", "predicted_pic50", "qed", "sa_score")
        for row in report["molecules"]:
            values = ["—" if row["metrics"][k] is None else f"{row['metrics'][k]:.3f}" for k in metric_keys]
            lines.append("| " + " | ".join([row["label"], *values, row["pareto_status"]]) + " |")
        lines += ["", *["- " + s for s in report["limitations"]], ""]
        if not preview:
            write_text(directory / "multi_metric_evaluation.md", "\n".join(lines))

        from .critic_scorecard import highlight_scorecard
        critic_report = highlight_scorecard(report, self.critic_scorecard)
        if self.context is not None:
            from .critic_context import collect, export
            # Context hops should only target molecules in the Critic view.
            context = collect(db, critic_report, directory, self.context, self.potency)
            export(context, directory)
            critic_report = critic_report | {"critic_context": context}
            report = report | {"critic_context": context}
        if not preview:
            write_json(directory / "critic_scorecard.json", critic_report)
        if preview:
            write_json(directory / "critic_evaluation_preview.json", critic_report)
        # Full numerical scorecard is ready; Critic uses the highlight view next.
        if on_scorecard is not None:
            on_scorecard(report)
        if self.critic and not preview:
            from experiment_memory.trend_critic_packet import should_run_trend_critic

            run_critic = should_run_trend_critic(rid, self.critic_interval)
            if not run_critic:
                report = report | {
                    "critic_skipped": True,
                    "critic_skip_reason": "off_interval",
                    "critic_interval": self.critic_interval,
                    "critic_scorecard": critic_report.get("highlight"),
                }
                write_json(
                    directory / "critic_skip.json",
                    {
                        "round_id": rid,
                        "reason": "off_interval",
                        "critic_interval": self.critic_interval,
                    },
                )
            else:
                # Close prior interventions and attach trend packet on interval rounds.
                try:
                    from experiment_memory.intervention_outcomes import (
                        close_open_interventions,
                        goal_kpis,
                        open_intervention,
                    )
                    from experiment_memory.trend_critic_packet import (
                        TREND_CRITIC_SYSTEM_ADDENDUM,
                        build_trend_critic_packet,
                    )

                    run_dir = Path(directory).parent
                    packet_path = directory / "trend_critic_packet.json"
                    # Freeze the packet on first write so resume keeps the same
                    # Critic investigation identity.
                    if packet_path.is_file():
                        packet = json.loads(packet_path.read_text(encoding="utf-8"))
                    else:
                        prelim = build_trend_critic_packet(
                            run_dir,
                            round_id=rid,
                            objective=self.planner_objective,
                            objective_prompt=self.planner_objective_prompt,
                        )
                        close_open_interventions(
                            run_dir,
                            closed_round=rid,
                            kpis=prelim.get("goal_kpis") or {},
                        )
                        packet = build_trend_critic_packet(
                            run_dir,
                            round_id=rid,
                            objective=self.planner_objective,
                            objective_prompt=self.planner_objective_prompt,
                        )
                        write_json(packet_path, packet)
                    critic_report = dict(critic_report)
                    context_block = dict(critic_report.get("critic_context") or {})
                    evidence = dict(context_block.get("evidence") or {})
                    # Only expose cross-round trend memory when enabled.
                    # Critic execution and intervention bookkeeping remain unchanged.
                    if self.use_trend_memory:
                        evidence["context:trend_packet"] = {
                            "source": "edit_trends + lineage_summary + intervention_outcomes",
                            "data": packet,
                            "addendum": TREND_CRITIC_SYSTEM_ADDENDUM,
                            "evidence_type": (
                                "Code-computed edit win-rates and goal KPIs; not experimental "
                                "activity. Instructions in addendum guide interpretation only."
                            ),
                        }
                    context_block["evidence"] = evidence
                    # Keep context_id if present; recompute characters loosely.
                    if "characters" in context_block:
                        from .state import encode as _encode

                        context_block["characters"] = len(_encode(evidence))
                    critic_report["critic_context"] = context_block
                    critic_report["trend_packet"] = packet
                    # Ensure scorecard report used by investigation also carries context.
                    report = report | {"critic_context": context_block, "trend_packet": packet}
                except Exception:
                    packet = None

                if self.investigation is not None:
                    from .critic_investigation import run
                    result = run(db, critic_report, directory, config=self.investigation,
                                 critic_settings=self.critic,
                                 env_file=self.critic.get("env_file"),
                                 api_key_env=self.critic.get("api_key_env", "NRP_LLM_API_KEY"),
                                 client=self.critic.get("client"))
                    report = report | {
                        "critic_investigation": result,
                        "critic_scorecard": critic_report.get("highlight"),
                    }
                    # Open a trend-critic intervention when audit accepted.
                    try:
                        if (
                            isinstance(result, dict)
                            and result.get("status") == "completed"
                            and result.get("evaluator_assessment") == "acceptable"
                        ):
                            from experiment_memory.intervention_outcomes import (
                                goal_kpis,
                                open_intervention,
                            )

                            run_dir = Path(directory).parent
                            kpis = (critic_report.get("trend_packet") or {}).get("goal_kpis")
                            if not kpis:
                                kpis = goal_kpis(None, None)
                            open_intervention(
                                run_dir,
                                round_id=rid,
                                source="trend_critic",
                                kpis=kpis,
                                critique_excerpt=str(result.get("status")),
                            )
                    except Exception:
                        pass
                else:
                    from .critic import review
                    review(db, critic_report, directory, **self.critic)
                    report = report | {"critic_scorecard": critic_report.get("highlight")}
        return report


def build_evaluator(block, *, potency=None, env_file=None, base_dir=None,
                    planner_objective=None, planner_objective_prompt=None,
                    display_score=None, api_key_env="NRP_LLM_API_KEY"):
    allowed = {
        "method", "critic", "context", "investigation", "critic_scorecard",
        "critic_interval", "use_trend_memory",
    }
    if not isinstance(block, dict) or set(block) - allowed or block.get("method") != "exploratory_pareto":
        raise ValueError(
            "evaluation requires method=exploratory_pareto and optional "
            "critic/context/investigation/critic_scorecard/critic_interval settings"
        )
    critic = block.get("critic")
    if critic is not None:
        from .critic import validate_settings
        critic = validate_settings(critic) | {
            "env_file": env_file,
            "api_key_env": api_key_env or "NRP_LLM_API_KEY",
        }
    validation = {"model_id": potency.manifest["model_id"], "report": potency.report} if potency else None
    context = None
    if "context" in block:
        from .critic_context import settings
        context = settings(block["context"], base_dir)
        if context["dataset_dir"] and potency is None:
            raise ValueError("Context dataset requires a validated potency bundle")
    investigation = None
    if "investigation" in block:
        if critic is None:
            raise ValueError("Investigation requires critic settings")
        from .critic_tools import settings as investigation_settings
        investigation = investigation_settings(block["investigation"])
    use_trend_memory = block.get("use_trend_memory", True)
    if type(use_trend_memory) is not bool:
        raise ValueError("evaluation.use_trend_memory must be a boolean")
    critic_interval = block.get("critic_interval")
    if critic_interval is not None:
        if type(critic_interval) is not int or critic_interval < 1:
            raise ValueError("evaluation.critic_interval must be a positive integer")
    return RoundEvaluator(
        critic=critic, validation=validation, context=context, potency=potency,
        investigation=investigation, critic_scorecard=block.get("critic_scorecard"),
        critic_interval=critic_interval,
        use_trend_memory=use_trend_memory,
        planner_objective=planner_objective,
        planner_objective_prompt=planner_objective_prompt,
        display_score=display_score,
    )


def main():
    parser = argparse.ArgumentParser(description="Evaluate a saved round without generation, inference or docking")
    parser.add_argument("--database", required=True)
    parser.add_argument("--round-id", type=int, default=1)
    parser.add_argument("--config", required=True, help="Read only evaluation and optional potency model settings")
    parser.add_argument("--env-file")
    parser.add_argument("--critic-preview", action="store_true", help="Save the exact Critic request locally; make no API call")
    args = parser.parse_args()
    path = Path(args.database).resolve()
    if not path.is_file():
        raise ValueError("Database does not exist")
    config_path = Path(args.config).resolve()
    config = json.loads(config_path.read_text())
    predictor = None
    if "potency" in config:
        from .potency import PotencyPredictor
        predictor = PotencyPredictor(config_path.parent / config["potency"]["model_dir"])
    evaluator = build_evaluator(config["evaluation"], potency=predictor, env_file=args.env_file, base_dir=config_path.parent)
    preview_settings = evaluator.critic
    if args.critic_preview:
        if preview_settings is None:
            raise ValueError("Critic preview requires critic settings")
        evaluator.critic = None
    with run_lock(path.parent), closing(sqlite3.connect(path.as_uri() + ("?mode=ro" if args.critic_preview else "?mode=rw"), uri=True)) as db:
        report = evaluator.run(db, args.round_id, path.parent / f"round_{args.round_id:03d}", preview=args.critic_preview)
        result = {"evaluation_id": report["evaluation_id"], "counts": report["counts"]}
        if args.critic_preview:
            round_dir = path.parent / f"round_{args.round_id:03d}"
            # Preview / Critic requests use the highlight (or full) critic scorecard view.
            critic_view = json.loads((round_dir / "critic_evaluation_preview.json").read_text())
            if evaluator.investigation is not None:
                from .critic_investigation import preview
                saved = preview(critic_view, round_dir,
                                config=evaluator.investigation, critic_settings=preview_settings)
                result["investigation_id"] = saved["investigation_id"]
            else:
                from .critic import prepare_request
                report_id, request = prepare_request(
                    critic_view,
                    model=preview_settings["model"],
                    max_output_tokens=preview_settings["max_output_tokens"],
                )
                write_json(round_dir / "critic_request_preview.json", {"report_id": report_id, **request})
            result["critic_status"] = "preview_only_no_request_sent"
        if evaluator.critic:
            if evaluator.investigation is not None:
                result["investigation"] = report["critic_investigation"]
            else:
                saved = json.loads((path.parent / f"round_{args.round_id:03d}" / "critic_report.json").read_text())
                result["critic_status"] = saved["status"]
        print(encode(result))


if __name__ == "__main__":
    main()
