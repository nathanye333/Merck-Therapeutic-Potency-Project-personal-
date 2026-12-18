"""Build JSON/CSV summaries from the saved experiment state."""
import csv
import io
import json

from .state import encode, write_json, write_text


def _best(rows, field):
    measured = [r for r in rows if r.get(field)]
    if not measured:
        return None
    signatures = {(r[field]["endpoint"], r[field]["units"], r[field]["direction"]) for r in measured}
    if len(signatures) != 1:
        raise ValueError("Cannot rank measurements with different endpoints, units, or directions")
    direction = measured[0][field]["direction"]
    chosen = min(measured, key=lambda r: (r[field]["score"] * (1 if direction == "minimize" else -1),
                                         r["candidate_id"]))
    return {"candidate_id": chosen["candidate_id"], "canonical_smiles": chosen["canonical_smiles"],
            "measurement": chosen[field]}


def _improvement(attempt, baseline):
    """Positive means better; missing, failed, or incompatible measurements stay unknown."""
    if attempt.get("status") != "completed" or baseline.get("status") != "completed":
        return None
    measurement, reference = attempt["measurement"], baseline["measurement"]
    if not all(measurement[k] == reference[k] for k in ("endpoint", "units", "direction")):
        return None
    return round((reference["score"] - measurement["score"]) *
                 (1 if measurement["direction"] == "minimize" else -1), 6)


def export_results(store, config, directory, manifest, status, error_type=None):
    """Rebuild readable outputs from saved state without calling scientific components."""
    rid = config.round_id
    rows = store.payload(rid, "screening", [])
    selection = store.payload(rid, "selection", [])
    selected = {
        s["candidate_id"]: s.get("reason")
        for s in selection
        if isinstance(s, dict) and isinstance(s.get("candidate_id"), str)
    }
    attempts = store.attempts()
    # Budget scope is explicit; best-in-run always uses the whole ledger.
    current_attempts = [a for a in attempts if a["round_id"] == rid]
    attempt_map = {a["candidate_id"]: a for a in attempts}
    candidate_attempts = [a for a in current_attempts if a.get("evaluation_role") != "seed_baseline"]
    baseline_attempts = [a for a in current_attempts if a.get("evaluation_role") == "seed_baseline"]
    reference = store.payload(rid, "seed_baseline", {})
    baseline = None
    if reference:
        baseline_attempt = next((a for a in attempts if a["candidate_id"] == reference["candidate_id"]
                                 and a["round_id"] <= rid), {})
        baseline = {**reference, "status": "not_attempted", "measurement": None, "artifacts": {},
                    **baseline_attempt}
    enriched = []
    for row in rows:
        cid = row["candidate_id"]
        prediction_stage = (store.stage(rid, f"prediction:{cid}") if cid else None) or {
            "status": "not_requested", "payload": {}}
        prediction = prediction_stage["payload"] if prediction_stage["status"] == "completed" else None
        # Rejected/duplicate proposals must not inherit a seed's or sibling's docking.
        attempt = attempt_map.get(cid, {}) if row["eligible"] else {}
        parent = row["proposal"].get("parent_id") if isinstance(row["proposal"], dict) else None
        parent_result = attempt_map.get(parent, {})
        improvement = None
        if attempt.get("status") == parent_result.get("status") == "completed":
            # Compare like-for-like measurements. Positive improvement always means better.
            m, p = attempt["measurement"], parent_result["measurement"]
            if all(m[k] == p[k] for k in ("endpoint", "units", "direction")):
                improvement = (p["score"] - m["score"]) * (1 if m["direction"] == "minimize" else -1)
        enriched.append({**row, "prediction": prediction,
                         "prediction_status": prediction_stage["status"],
                         "prediction_error_type": prediction_stage["payload"].get("error_type"),
                         "selected": row["eligible"] and cid in selected,
                         "selection_reason": selected.get(cid) if row["eligible"] else None, "docking": attempt or None,
                         "parent_improvement": improvement})
        if config.dock_seed_baseline:
            enriched[-1].update(seed_baseline_id=reference.get("candidate_id"),
                                seed_baseline_improvement=_improvement(attempt, baseline or {}))
    generation = store.payload(rid, "generation", {})
    generation_usage = generation.get("usage", {})
    team_usage_path = directory / "generation/usage.json"
    if not generation_usage and team_usage_path.exists():
        generation_usage = json.loads(team_usage_path.read_text())
    if not generation_usage and (directory / "generation/request.json").exists():
        # A failed generation stage may still have a saved API response with token usage.
        response_path = directory / "generation/response.json"
        response = json.loads(response_path.read_text()) if response_path.exists() else {}
        choices = response.get("choices")
        choice = (choices[0] if isinstance(choices, list) and len(choices) == 1
                  and isinstance(choices[0], dict) else {})
        generation_usage = {"api_calls": 1, "tokens": response.get("usage"),
                            "response_id": response.get("id"), "response_model": response.get("model"),
                            "finish_reason": choice.get("finish_reason")}
    successful = [a for a in candidate_attempts if a["status"] == "completed"]
    events = [e for e in store.events() if e["round_id"] == rid]
    valid = [r for r in rows if r["canonical_smiles"] is not None]
    unique = {r["canonical_smiles"] for r in valid}
    runtimes = [e["payload"]["seconds"] for e in events if e["kind"] == "stage_runtime"]
    summary = {
        "run_id": config.run_id, "round_id": rid, "status": status, "error_type": error_type,
        "is_synthetic": any(manifest["components"][name].get("is_synthetic", False) for name in ("predictor", "docker")),
        "counts": {"proposed": len(rows), "valid_proposals": len(valid), "unique_valid_molecules": len(unique),
                   "duplicates": sum(r["status"] == "duplicate" for r in rows),
                   "filtered": sum(r["status"] == "filtered" for r in rows),
                   "invalid": sum(r["status"] == "invalid" for r in rows),
                   "eligible": sum(r["eligible"] for r in rows),
                   "predicted": sum(r["prediction"] is not None and r["eligible"] for r in enriched),
                   "prediction_failed": sum(r["prediction_status"] == "failed" and r["eligible"] for r in enriched),
                   "selected": len(selection), "docking_attempts": len(candidate_attempts),
                   "docking_succeeded": len(successful),
                   "docking_failed_or_interrupted": sum(a["status"] in {"failed", "interrupted"} for a in candidate_attempts)},
        "validity_rate": len(valid) / len(rows) if rows else None,
        "uniqueness_rate_among_valid": len(unique) / len(valid) if valid else None,
        "budget": {"limit": config.docking_budget,
                   "used": len(current_attempts) if config.docking_budget_scope == "round" else len(attempts),
                   "remaining": store.remaining(config.docking_budget, config.budget_round_id),
                   "unit": "docking_attempts", "scope": config.docking_budget_scope},
        "generation_usage": generation_usage,
        "best_predicted": _best([r for r in enriched if r["eligible"]], "prediction"),
        "best_docked_this_round": _best(successful, "measurement"),
        "best_docked_in_run": _best([a for a in attempts if a["status"] == "completed"
                                    and a.get("evaluation_role") != "seed_baseline"], "measurement"),
        "compute_seconds_recorded": sum(runtimes),
        "comparison_note": "Parent improvement is reported only for successful docking with the same run settings. Missing comparisons remain null.",
        "interpretation": "Predictions and docking are computational proxies, not experimental potency measurements.",
    }
    if config.dock_seed_baseline:
        summary["seed_baseline"] = baseline
        summary["counts"].update(
            seed_baseline_attempts=len(baseline_attempts),
            seed_baseline_succeeded=sum(a["status"] == "completed" for a in baseline_attempts),
            seed_baseline_failed_or_interrupted=sum(a["status"] in {"failed", "interrupted"}
                                                   for a in baseline_attempts),
            total_docking_attempts=len(current_attempts))
        write_json(directory / "seed_baseline.json", baseline)
    write_json(directory / "config.json", {"round": config.to_dict(), "run_manifest": manifest})
    write_json(directory / "candidates.json", enriched)
    write_json(directory / "summary.json", summary)
    fields = ["proposal_id", "candidate_id", "original_smiles", "canonical_smiles", "parent_id", "hypothesis",
              "status", "reasons", "prediction_status", "prediction_error_type", "predicted_score", "prediction_endpoint", "prediction_units", "prediction_direction",
              "selected", "selection_reason", "docking_status", "docking_score", "docking_endpoint", "docking_units",
              "parent_improvement"]
    if any(isinstance(row["proposal"], dict) and "generation_source" in row["proposal"] for row in enriched):
        fields.append("generation_source")
    if config.dock_seed_baseline:
        fields += ["seed_baseline_id", "seed_baseline_improvement"]
    flat = []
    for row in enriched:
        proposal = row["proposal"] if isinstance(row["proposal"], dict) else {}
        pred, dock = row["prediction"] or {}, row["docking"] or {}
        measurement = dock.get("measurement") or {}
        flat.append({**row, "original_smiles": proposal.get("smiles"),
                     "parent_id": proposal.get("parent_id"), "hypothesis": proposal.get("hypothesis"),
                     "generation_source": proposal.get("generation_source"),
                     "reasons": encode(row["reasons"]), "predicted_score": pred.get("score"),
                     **{f"prediction_{key}": pred.get(key) for key in ("endpoint", "units", "direction")},
                     "docking_status": dock.get("status", "not_selected"),
                     **{f"docking_{key}": measurement.get(key) for key in ("score", "endpoint", "units")}})
    _write_csv(directory / "candidates.csv", fields, flat)
    docking_fields = ["candidate_id", "canonical_smiles", "status", "measurement", "artifacts", "error_type", "elapsed_seconds"]
    if config.dock_seed_baseline:
        docking_fields.append("evaluation_role")
    _write_csv(directory / "docking_results.csv", docking_fields,
               [{k: encode(v) if isinstance(v, dict) else v for k, v in a.items()} for a in current_attempts])
    write_text(directory / "events.jsonl", "".join(encode(e) + "\n" for e in events))
    from .molecule_metrics import export_metrics
    export_metrics(store.db, directory, rid)
    from .potency import export_predictions
    export_predictions(store.db, directory, rid)
    return summary


def _write_csv(path, fields, rows):
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore")
    writer.writeheader()
    writer.writerows(rows)
    write_text(path, buffer.getvalue())
