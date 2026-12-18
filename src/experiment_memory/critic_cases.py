"""Bounded historical examples for the F2 Critic. Only read finalized inputs."""
from __future__ import annotations

from collections import Counter
import json
import math
import re

from .structure_context import canonical_smiles, parent_structure_index, resolve_parent_structure
from .verified_edits import describe_edit

PREFIX = "context:edit_case:"
CURRENT_PREFIX = "context:current_edit:"
SOURCE = "SQLite screening, prediction:<candidate_id>, planning, molecules and docking attempts"
MAX_ROWS = 3
MAX_PROPOSALS = 64
LIMITATION = ("Selected computational example. Scores in kcal/mol, lower is better. "
              "A single comparison does not establish an edit effect or experimental activity.")


def _id(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,96}", value)


def _score(measurement):
    if not isinstance(measurement, dict):
        return None
    if tuple(measurement.get(k) for k in ("endpoint", "units", "direction")) != (
        "F2_docking_score", "kcal/mol", "minimize"
    ):
        return None
    score = measurement.get("score")
    return score if type(score) in (int, float) and math.isfinite(score) else None


def _attempt(db, rid, cid, smiles, *, earlier=False):
    # Require one attributable attempt. Repeats with conflicting settings or
    # outcomes need adjudication; selecting the best would bias the comparison.
    condition = "<" if earlier else "="
    rows = db.execute(f"SELECT round_id,status,payload FROM attempts WHERE round_id {condition} ? "
                      "AND candidate_id=? LIMIT 2", (rid, cid)).fetchall()
    if not rows:
        return "not_recorded", None, None
    if len(rows) != 1:
        return "multiple_attempts", None, None
    observed, status, payload = rows[0]
    attempt = json.loads(payload)
    if (not isinstance(attempt, dict) or attempt.get("candidate_id") != cid
            or attempt.get("round_id") != observed or attempt.get("status") != status
            or canonical_smiles(attempt.get("canonical_smiles")) != smiles):
        return "incompatible_record", None, None
    if status in ("failed", "interrupted"):
        return status, None, observed
    score = _score(attempt.get("measurement"))
    if status != "completed" or attempt.get("is_synthetic") is not False or score is None:
        return "unusable", None, observed
    return "docked", score, observed


def comparison_readout(case):
    """Interpret the two vetted differences at the same precision as the raw case."""
    parent_delta = case["parent_minus_child_dock"]
    parent_result = "not_comparable"
    if parent_delta is not None:
        if parent_delta > 0:
            parent_result = "child_better"
        elif parent_delta < 0:
            parent_result = "child_worse"
        else:
            parent_result = "equal_at_reported_precision"

    residual = case["prediction_minus_child_dock"]
    prediction_result = "not_comparable"
    if residual is not None:
        if residual > 0:
            prediction_result = "native_score_lower"
        elif residual < 0:
            prediction_result = "native_score_higher"
        else:
            prediction_result = "equal_at_reported_precision"
    return {"child_vs_chemical_parent_native_docking": parent_result,
            "child_native_docking_vs_own_prediction": prediction_result}


def historical_cases(db, prior, *, before_round, components):
    """Select at most three distinct outcome categories from a prior round."""
    if type(prior) is not int or type(before_round) is not int or not 1 <= prior < before_round:
        raise ValueError("Critic historical examples require prior < reviewed round")
    return _round_cases(db, prior, components, visible=None)


def current_cases(db, report, components):
    """Post-round evidence for docked candidates actually visible to this Critic."""
    rid = report["round_id"]
    state = db.execute("SELECT status FROM rounds WHERE id=?", (rid,)).fetchone()
    if (not state or state[0] != "completed"
            or report["input_snapshot"].get("round_status") != "completed"):
        return {}
    visible = {}
    for row in report["molecules"]:
        if row.get("role") == "candidate":
            score = (row.get("metrics") or {}).get("docking_score")
            if type(score) in (int, float) and math.isfinite(score):
                visible[(row["row_id"], row["molecule_id"], canonical_smiles(row.get("smiles")))] = score
    return _round_cases(db, rid, components, visible) if visible else {}


def _round_cases(db, prior, components, visible):
    docker = components.get("docker") or {}
    if docker.get("is_synthetic") is not False:
        return {}
    pred = components.get("predictor") or {}
    row = db.execute("SELECT payload FROM stages WHERE round_id=? AND name='screening' "
                     "AND status='completed'", (prior,)).fetchone()
    if not row:
        return {}
    proposals = json.loads(row[0])
    if not isinstance(proposals, list):
        return {}
    counts = Counter(p['candidate_id'] for p in proposals if isinstance(p, dict) and _id(p.get('candidate_id')))
    candidates = []
    for index, p in enumerate(proposals[:MAX_PROPOSALS], 1):
        if not isinstance(p, dict) or p.get("eligible") is not True:
            continue
        cid = p.get("candidate_id")
        proposal = p.get("proposal")
        if not _id(cid) or counts[cid] != 1 or not isinstance(proposal, dict):
            continue
        pid = proposal.get("parent_id")
        if not _id(pid) or pid == cid or p.get("parent_id") not in (None, pid):
            continue
        child = canonical_smiles(p.get("canonical_smiles"))
        row_id = p.get("proposal_id") or f"proposal_{index:04d}"
        if visible is not None and (row_id, cid, child) not in visible:
            continue
        if child and len(child) <= 256:
            candidates.append((cid, pid, child, row_id))
    if not candidates:
        return {}
    parents = parent_structure_index(db, prior + 1, {pid for _, pid, _, _ in candidates})
    best = {}
    comparable = []
    for cid, pid, child, row_id in candidates:
        parent, source, source_round = resolve_parent_structure(parents, pid, prior)
        if parent and len(parent) > 256:
            parent, source, source_round = None, "omitted_length_limit", None
        status, dock, _ = _attempt(db, prior, cid, child)
        if visible is not None and (dock is None or dock != visible[(row_id, cid, child)]):
            continue
        prediction = db.execute("SELECT status,payload FROM stages WHERE round_id=? AND name=?", (prior, "prediction:" + cid)).fetchone()
        predicted = (_score(json.loads(prediction[1])) if prediction and prediction[0] == "completed" and
                     pred.get("is_synthetic") is False else None)
        predictor_type = "ChemProp docking surrogate" if pred.get("backend") == "team_chemprop_batch_v1" else "run docking surrogate"
        prediction_status = prediction[0] if prediction and prediction[0] in ("completed", "failed", "interrupted") else "unavailable"
        parent_status, baseline, measured_round = (_attempt(db, prior, pid, parent, earlier=True)
                                                   if parent else ("structure_unavailable", None, None))
        delta = round(baseline - dock, 8) if dock is not None and baseline is not None else None
        if delta is not None:
            category = "lower_child_score" if delta > 0 else "equal_or_higher_child_score"
        elif status == "docked":
            category = "docked_without_comparable_parent"
        elif status == "not_recorded" and predicted is not None:
            category = "prediction_only"
        else:
            category = status
        edit = describe_edit(parent, child)
        # Prefer identifiable edits within category, then source order; never rank by gain.
        rank = (edit["label"].startswith(("unknown", "complex")) or edit["label"] == "no_change",
                "ambiguous" in edit["label"])
        case = dict(round_id=prior, candidate_id=cid, parent_id=pid, candidate_smiles=child,
                    parent_smiles=parent, parent_structure_source=source, parent_structure_round=source_round,
                    edit=edit, evaluation=category, child_attempt_status=status, child_dock=dock,
                    parent_attempt_status=parent_status, parent_dock=baseline, parent_attempt_round=measured_round,
                    parent_minus_child_dock=delta, predicted_dock=predicted,
                    predictor=predictor_type, prediction_stage_status=prediction_status,
                    prediction_minus_child_dock=round(predicted-dock, 8) if predicted is not None and dock is not None else None,
                    limitation=LIMITATION)
        case["comparison"] = comparison_readout(case)
        if visible is not None:
            case["scorecard_evidence_id"] = "molecule:" + row_id
            if delta is not None:
                comparable.append((rank, case))
        if category not in best or rank < best[category][0]:
            best[category] = (rank, case)
    order = ("lower_child_score", "equal_or_higher_child_score", "failed", "interrupted", "prediction_only",
             "docked_without_comparable_parent", "multiple_attempts", "incompatible_record", "unusable", "not_recorded")
    selected = [best[category][1] for category in order if category in best][:MAX_ROWS]
    # Spare current-round slots can show distinct observed edits with the same outcome.
    labels = {c["edit"]["label"] for c in selected}
    for rank, case in sorted(comparable, key=lambda entry: entry[0]):
        if len(selected) >= MAX_ROWS:
            break
        label = case["edit"]["label"]
        if not any(rank) and label not in labels:
            selected.append(case)
            labels.add(label)
    prefix = PREFIX if visible is None else CURRENT_PREFIX
    return {f"{prefix}{case['candidate_id']}:{prior}": case for case in selected}
