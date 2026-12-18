"""Verified local analogs already attempted from this worker's chemical parent."""
from __future__ import annotations

from collections import Counter, defaultdict
import json

from .critic_cases import _attempt, _id, _score
from .structure_context import canonical_smiles, parent_structure_index, resolve_parent_structure
from .verified_edits import describe_edit

MAX_ROUNDS = 3
MAX_ROWS = 3
MAX_CHARS = 1800


def _entry(db, rid, row, child, parent, components):
    cid = row["candidate_id"]
    pid = row["proposal"]["parent_id"]
    status, dock, _ = _attempt(db, rid, cid, child)
    _, baseline, parent_round = _attempt(db, rid, pid, parent, earlier=True)
    if baseline is not None and not db.execute(
        "SELECT 1 FROM rounds WHERE id=? AND status='completed'", (parent_round,)
    ).fetchone():
        baseline = None
    predictor = components.get("predictor") or {}
    prediction = None
    if predictor.get("backend") == "team_chemprop_batch_v1" and predictor.get("is_synthetic") is False:
        saved = db.execute("SELECT payload FROM stages WHERE round_id=? AND name=? AND status='completed'",
                           (rid, "prediction:" + cid)).fetchone()
        if saved:
            prediction = _score(json.loads(saved[0]))
    edit = describe_edit(parent, child)
    label = edit["label"]
    site = ""
    for side in ("parent", "candidate"):
        if edit[side + "_environment"]:
            site += f" {side}_fragment={edit[side + '_environment']}"
    outcome = "no comparable native pair"
    if dock is not None and baseline is None:
        outcome += " (THIS SEED.dock is not a verified same-run parent baseline for this child)"
    if dock is not None and baseline is not None:
        diff = round(baseline - dock, 8)
        direction = "better" if diff > 0 else "worse" if diff < 0 else "equal"
        outcome = f"child {direction} vs chemical parent (same-run R{parent_round} native {baseline:g} kcal/mol)"
    detail = f"R{rid} {cid} | {label}{site} | native={status}, {outcome}"
    if prediction is not None:
        detail += " | chemprop=child docking prediction"
    entry = {"note":detail, "smiles":child, "dock":dock, "chemprop":prediction}
    return label, status, entry


def designer_lineages(db, workers, *, before_round, components):
    """Return LineageEntry-compatible observations, keyed by (seed ID, canonical structure).

    Same-run completed rounds only. The current assignment can confirm, never supply,
    a missing historical parent binding. Neither retrieval nor selection uses score rank.
    """
    if type(before_round) is not int or before_round < 1:
        raise ValueError("before_round must be a positive integer")
    seeds = {(w["seed_id"], smi) for w in workers if w.get("mode") == "local" and _id(w.get("seed_id"))
             and (smi := canonical_smiles(w.get("smiles")))}
    if not seeds or (components.get("docker") or {}).get("is_synthetic") is not False:
        return {}
    index = parent_structure_index(db, before_round, {pid for pid, _ in seeds})
    rounds = db.execute("SELECT r.id,s.payload,p.payload FROM rounds r JOIN stages s ON s.round_id=r.id "
                        "JOIN stages p ON p.round_id=r.id AND p.name='planning' AND p.status='completed' "
                        "WHERE r.id>=1 AND r.id<? AND r.status='completed' AND s.name='screening' "
                        "AND s.status='completed' ORDER BY r.id DESC LIMIT ?", (before_round, MAX_ROUNDS))
    matches = defaultdict(list)
    for rid, payload, plan_payload in rounds:
        # Seed registrations can have first_round=0. Require a contemporaneous
        # local assignment as an independent binding in the child's round.
        plan = json.loads(plan_payload)
        if not isinstance(plan, dict) or not isinstance(plan.get("workers"), list):
            continue
        local = {(w["seed_id"], canonical_smiles(w.get("smiles"))) for w in plan.get("workers", [])
                 if isinstance(w, dict) and w.get("mode") == "local" and _id(w.get("seed_id"))}
        rows = json.loads(payload)
        if not isinstance(rows, list):
            continue
        counts = Counter(r["candidate_id"] for r in rows if isinstance(r, dict) and _id(r.get("candidate_id")))
        for row in rows:
            if not isinstance(row, dict) or row.get("eligible") is not True:
                continue
            proposal = row.get("proposal")
            if not isinstance(proposal, dict):
                continue
            pid, cid = proposal.get("parent_id"), row.get("candidate_id")
            if not _id(pid) or not _id(cid) or pid == cid or counts[cid] != 1 or row.get("parent_id") not in (None, pid):
                continue
            parent = resolve_parent_structure(index, pid, rid)[0]
            if (pid, parent) not in seeds or (pid, parent) not in local:
                continue
            if resolve_parent_structure(index, pid, before_round)[0] != parent:
                continue
            child = canonical_smiles(row.get("canonical_smiles"))
            if not child or child == parent or len(child) > 256 or canonical_smiles(proposal.get("smiles")) != child:
                continue
            matches[pid, parent].append(_entry(db, rid, row, child, parent, components))
    result = {}
    for seed, items in matches.items():
        chosen, seen, kinds = [], set(), set()
        # Known edits first; ties retain descending round and original screening order.
        for label, status, entry in sorted(items, key=lambda x: x[0].startswith(("complex", "unknown"))):
            kind = (label, status, entry["chemprop"] is not None)
            if kind in kinds or entry["smiles"] in seen:
                continue
            if not chosen:
                scope = (f"Selected eligible analogs from this seed (up to {MAX_ROWS}). "
                         "Unlisted edits may already have been tried. Single examples do not establish SAR. ")
                entry = dict(entry, note=scope + entry["note"])
            if len(json.dumps(chosen + [entry], indent=2)) > MAX_CHARS:
                continue
            chosen.append(entry)
            seen.add(entry["smiles"])
            kinds.add(kind)
            if len(chosen) == MAX_ROWS:
                break
        if chosen:
            result[seed] = chosen
    return result


def worker_lineages(db, workers, *, before_round, components):
    """Resolve once on the controller thread before dispatching independent workers."""
    entries = designer_lineages(db, workers, before_round=before_round, components=components)
    return {w["worker_id"]: rows for w in workers if w.get("mode") == "local"
            and (rows := entries.get((w.get("seed_id"), canonical_smiles(w.get("smiles")))))}
