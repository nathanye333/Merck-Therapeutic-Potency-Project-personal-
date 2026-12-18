"""Read-only experiment metadata retrieval using the existing controller SQLite store.

This is a storage/query adapter, *not* agent memory reasoning. It does not write to
SQLite, assign chemical hypotheses, rank molecules, or change the controller.

A ``before_round`` cutoff is mandatory, so a Planner preparing round N cannot
accidentally access results from round N or any subsequent round.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from docking_selection.provenance import designer_record

if TYPE_CHECKING:
    from workflow_controller.state import ExperimentStore


def _validate_cutoff(before_round: int, limit: int) -> None:
    if type(before_round) is not int or before_round < 1:
        raise ValueError("before_round must be a positive integer")
    if type(limit) is not int or not 1 <= limit <= 1000:
        raise ValueError("limit must be an integer in [1, 1000]")


def _generation_provenance(payload: Any) -> dict[str, dict[str, Any]]:
    """Index saved Designer metadata by SMILES without inferring missing modes."""
    found: dict[str, dict[str, Any]] = {}
    if not isinstance(payload, dict):
        return found
    for response in payload.get("designer_responses") or []:
        if not isinstance(response, dict):
            continue
        for candidate in response.get("candidates") or []:
            if not isinstance(candidate, dict):
                continue
            smiles = candidate.get("smiles")
            if not isinstance(smiles, str):
                continue
            mode = candidate.get("mode") or response.get("mode")
            found.setdefault(smiles, {
                "mode": mode if mode in ("local", "diverse", "explore") else None,
                "seed_id": candidate.get("parent_seed_id") or response.get("seed_id"),
                "note": candidate.get("note"),
            })
    return found


def _measurement_score(value: Any) -> float | None:
    """Only return a recorded numeric score; never synthesize missing measurements."""
    if not isinstance(value, dict):
        return None
    score = value.get("score")
    return float(score) if type(score) in (int, float) else None


def experiment_history(
    store: ExperimentStore,
    *,
    before_round: int,
    parent_id: str | None = None,
    candidate_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Retrieve earlier proposals with lineage, prediction, and docking metadata.

    Source of truth: saved ``screening`` stages, ``generation`` provenance,
    per-candidate ``prediction:<id>`` stages, and ``attempts`` in ``state.sqlite``.
    Includes invalid/filtered proposals; missing predictions/dockings remain ``None``.
    Returns newest rounds first and retains original proposal order within rounds.

    This does not require an external reference dataset, ChemProp, or agent calls.
    """
    _validate_cutoff(before_round, limit)
    if parent_id is not None and (not isinstance(parent_id, str) or not parent_id):
        raise ValueError("parent_id must be a non-empty string or None")
    if candidate_id is not None and (not isinstance(candidate_id, str) or not candidate_id):
        raise ValueError("candidate_id must be a non-empty string or None")

    attempts: dict[tuple[int, str], dict[str, Any]] = {}
    for row in store.db.execute(
        "SELECT round_id, candidate_id, payload FROM attempts "
        "WHERE round_id < ? ORDER BY rowid", (before_round,)
    ):
        attempts[(row["round_id"], row["candidate_id"])] = json.loads(row["payload"])

    history: list[dict[str, Any]] = []
    rounds = store.db.execute(
        "SELECT round_id, payload FROM stages "
        "WHERE name='screening' AND status='completed' AND round_id < ? "
        "ORDER BY round_id DESC", (before_round,)
    ).fetchall()

    for stage in rounds:
        round_id = stage["round_id"]
        rows = json.loads(stage["payload"])
        if not isinstance(rows, list):
            raise ValueError(f"Round {round_id} screening payload must be a list")
        provenance = _generation_provenance(store.payload(round_id, "generation", {}))
        for row in rows:
            if not isinstance(row, dict):
                continue
            proposal = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
            pid = proposal.get("parent_id") or row.get("parent_id")
            cid = row.get("candidate_id")
            if parent_id is not None and pid != parent_id:
                continue
            if candidate_id is not None and cid != candidate_id:
                continue
            original_smiles = proposal.get("smiles") or row.get("original_smiles")
            canonical_smiles = row.get("canonical_smiles")
            meta = designer_record(row, provenance) or {}
            mode = row.get("mode") or proposal.get("mode") or meta.get("mode")
            if mode not in ("local", "diverse", "explore"):
                mode = None  # Do not assume local merely because parent_id is present.
            prediction_stage = store.stage(round_id, f"prediction:{cid}") if cid else None
            prediction = (prediction_stage or {}).get("payload")
            prediction_ok = prediction_stage is not None and prediction_stage["status"] == "completed"
            attempt = attempts.get((round_id, cid)) if isinstance(cid, str) else None
            dock = attempt.get("measurement") if attempt and attempt.get("status") == "completed" else None
            history.append({
                "round_id": round_id,
                "proposal_id": row.get("proposal_id"),
                "candidate_id": cid,
                "parent_id": pid,
                "seed_id": row.get("seed_id") or proposal.get("seed_id") or meta.get("seed_id"),
                "mode": mode,
                "generation_source": proposal.get("generation_source") or ("designer" if meta else None),
                "original_smiles": original_smiles,
                "canonical_smiles": canonical_smiles,
                "note": proposal.get("note") or meta.get("note"),
                "hypothesis": proposal.get("hypothesis"),  # Raw proposed text, NOT verified evidence.
                "status": row.get("status"),
                "reasons": row.get("reasons"),
                "eligible": row.get("eligible"),
                "prediction_status": prediction_stage["status"] if prediction_stage else None,
                "predicted_score": _measurement_score(prediction) if prediction_ok else None,
                "prediction": prediction if prediction_ok else None,
                "docking_status": attempt.get("status") if attempt else None,
                "docking_score": _measurement_score(dock),
                "docking": dock,
            })
            if len(history) >= limit:
                return history
    return history


def children_of(
    store: ExperimentStore,
    parent_id: str,
    *,
    before_round: int,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Convenience retrieval for all earlier child proposals of one parent ID."""
    return experiment_history(store, before_round=before_round, parent_id=parent_id, limit=limit)


def recent_rounds(
    store: ExperimentStore,
    *,
    before_round: int,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Read previously saved round summaries, newest first (no new analysis)."""
    _validate_cutoff(before_round, limit)
    rows = store.db.execute(
        "SELECT id, status, started, updated, summary FROM rounds "
        "WHERE id < ? ORDER BY id DESC LIMIT ?", (before_round, limit)
    ).fetchall()
    return [
        {"round_id": row["id"], "status": row["status"],
         "started": row["started"], "updated": row["updated"],
         "summary": json.loads(row["summary"]) if row["summary"] is not None else None}
        for row in rows
    ]
