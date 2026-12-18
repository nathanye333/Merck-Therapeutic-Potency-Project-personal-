"""Conservative structural facts for Planner memory; no agent text or SAR inference.

The legacy note remains the authority for candidate selection and evaluations.
Structures travel separately so neither SMILES nor aggregate notes are truncated.
"""
from __future__ import annotations

import json
import re
from typing import Any

MAX_STRUCTURE_CHARS = 9000
MAX_STRUCTURE_ROWS = 6
MAX_STRUCTURE_SMILES = 256
_SOURCES = {"molecule", "planning_worker", "planning_pool", "planning_pick"}


def canonical_smiles(value: Any) -> str | None:
    """Strict SMILES only: disallow names/CXSMILES, whitespace and atom maps."""
    if (not isinstance(value, str) or not value or len(value) > 2000
            or re.search(r"\s|[|<>]", value)):
        return None
    from rdkit import Chem, rdBase
    params = Chem.SmilesParserParams()
    params.parseName = False
    params.allowCXSMILES = False
    with rdBase.BlockLogs():
        mol = Chem.MolFromSmiles(value, params)
    if mol is None or not mol.GetNumHeavyAtoms() or any(a.GetAtomMapNum() for a in mol.GetAtoms()):
        return None
    return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)


def structural_change(parent: str | None, candidate: str | None) -> str:
    """Exact bounded edits, with symmetry-equivalent sites collapsed."""
    from .verified_edits import describe_edit
    return describe_edit(parent, candidate)["label"]


def parent_structure_index(db, before_round: int, parent_ids: set[str]) -> dict:
    """Index only saved identity bindings; never scan Designer free text or files.

    molecule records must predate the child's round; a planning snapshot may be
    from that round (planning precedes generation). All are before the request.
    Conflicting valid structures for one ID fail closed at resolution time.
    """
    index: dict[str, list[tuple[int, str, str]]] = {}

    def add(cid, smiles, rid, source):
        if not isinstance(cid, str) or cid not in parent_ids:
            return
        canonical = canonical_smiles(smiles)
        if canonical:
            index.setdefault(cid, []).append((rid, source, canonical))

    for cid, rid, payload in db.execute(
        "SELECT id,first_round,payload FROM molecules WHERE first_round < ?", (before_round,)
    ):
        value = json.loads(payload)
        if isinstance(value, dict):
            add(cid, value.get("canonical_smiles"), rid, "molecule")
    for rid, payload in db.execute(
        "SELECT round_id,payload FROM stages WHERE name='planning' "
        "AND status='completed' AND round_id < ? ORDER BY round_id", (before_round,)
    ):
        value = json.loads(payload)
        if not isinstance(value, dict):
            continue
        for worker in value.get("workers") or []:
            if isinstance(worker, dict):
                add(worker.get("seed_id"), worker.get("smiles"), rid, "planning_worker")
        req = value.get("_planner_request") or {}
        if not isinstance(req, dict):
            continue
        for key in ("elite_pool", "backtrack_pool"):
            for item in req.get(key) or []:
                if isinstance(item, dict):
                    add(item.get("seed_id"), item.get("smiles"), rid, "planning_pool")
        picks = req.get("dockstring_seed_picks") or {}
        if isinstance(picks, dict):
            for key in ("candidates", "diverse", "explore"):
                for item in picks.get(key) or []:
                    if isinstance(item, dict):
                        add(item.get("seed_id"), item.get("smiles"), rid, "planning_pick")
    return index


def resolve_parent_structure(index, parent_id, child_round):
    bindings = [x for x in index.get(parent_id, [])
                if 0 <= x[0] <= child_round and (x[1] != "molecule" or x[0] < child_round)]
    if not bindings:
        return None, "unavailable", None
    if len({x[2] for x in bindings}) != 1:
        return None, "conflicting_sources", None
    rid, source, smiles = sorted(bindings)[0]
    return smiles, source, rid


def _evaluation(line: str) -> str:
    if " | dock=" in line:
        return "docked"
    if " | dock_status=failed" in line:
        return "docking_failed"
    if " | dock_status=interrupted" in line:
        return "docking_interrupted"
    if " | pred=" in line:
        return "prediction_only"
    if " | pred_status=failed" in line:
        return "prediction_failed"
    if " | pred_status=interrupted" in line:
        return "prediction_interrupted"
    return "missing"


def _bounded_structure(smiles):
    canonical = canonical_smiles(smiles)
    if canonical is None:
        return None, "unavailable_or_invalid"
    if len(canonical) > MAX_STRUCTURE_SMILES:
        return None, "omitted_length_limit"
    return canonical, "available"


def _facts(candidate, parent):
    from docking_selection.fingerprints import Fingerprinter
    scaffold = Fingerprinter().scaffold(candidate, generic=True) if candidate else None
    scaffold_status = "unavailable" if scaffold is None else "acyclic" if scaffold == "" else "available"
    if scaffold is not None and len(scaffold) > MAX_STRUCTURE_SMILES:
        scaffold, scaffold_status = None, "omitted_length_limit"
    return scaffold, scaffold_status, structural_change(parent, candidate)


def build_structure_observations(store, records, note: str, *, before_round: int) -> str | None:
    """Add facts for exactly the legacy-selected rows, in the same order."""
    from .agent_context import _record_line, _identifier
    by_line = {_record_line(r): r for r in records
               if type(r.get("round_id")) is int and 1 <= r["round_id"] < before_round
               and _identifier(r.get("candidate_id"))}
    selected = [(line, by_line[line]) for line in note.splitlines() if line in by_line][:6]
    index = parent_structure_index(store.db, before_round, {
        r["parent_id"] for _, r in selected if isinstance(r.get("parent_id"), str)
    })
    rows = []
    for line, record in selected:
        candidate, status = _bounded_structure(record.get("canonical_smiles") or record.get("original_smiles"))
        parent, source, source_round = resolve_parent_structure(index, record.get("parent_id"), record["round_id"])
        parent, parent_status = _bounded_structure(parent)
        scaffold, scaffold_status, change = _facts(candidate, parent)
        from .verified_edits import describe_edit
        edit_details = describe_edit(parent, candidate)
        rows.append({
            "round_id": record["round_id"], "candidate_id": _identifier(record["candidate_id"]),
            "parent_id": _identifier(record.get("parent_id")),
            "candidate_smiles": candidate, "candidate_structure_status": status,
            "parent_smiles": parent, "parent_structure_status": parent_status,
            "parent_source": source, "parent_source_round": source_round,
            "structural_change": change, "edit_details": edit_details, "murcko_scaffold": scaffold,
            "murcko_scaffold_status": scaffold_status,
            "evaluation": _evaluation(line),
        })
    payload = json.dumps(rows, separators=(",", ":"), ensure_ascii=True)
    return payload if rows and len(payload) <= MAX_STRUCTURE_CHARS else None


def structure_observations_from_hint(payload: Any, note: str | None, *, before_round: int) -> str | None:
    """Revalidate at LLM boundary; reconstruct facts, discard all arbitrary fields.

    The note gates membership/round/evaluation. SMILES and parent provenance are
    validated again. Serialized claims about edits or scaffolds are never trusted.
    """
    from .agent_context import candidate_observations_from_hint
    if not isinstance(payload, str) or len(payload) > MAX_STRUCTURE_CHARS:
        return None
    observations = candidate_observations_from_hint(note, before_round=before_round)
    if not observations:
        return None
    try:
        raw = json.loads(payload)
    except (ValueError, TypeError):
        return None
    if not isinstance(raw, list) or len(raw) > MAX_STRUCTURE_ROWS:
        return None
    allowed = {}
    for line in observations.splitlines()[1:]:
        parts = line.split(" | ")
        ids = parts[1].split(" -> ")
        allowed[(int(parts[0][1:]), ids[-1])] = (ids[0] if len(ids) == 2 else None, line)
    clean, seen = [], set()
    for row in raw:
        if not isinstance(row, dict) or type(row.get("round_id")) is not int or not isinstance(row.get("candidate_id"), str):
            continue
        key = row["round_id"], row["candidate_id"]
        if key not in allowed or key in seen:
            continue
        parent_id, line = allowed[key]
        if row.get("parent_id") != parent_id:
            continue
        seen.add(key)
        candidate, status = _bounded_structure(row.get("candidate_smiles"))
        if candidate is None and row.get("candidate_structure_status") == "omitted_length_limit":
            status = "omitted_length_limit"
        source, rid = row.get("parent_source"), row.get("parent_source_round")
        valid_source = (parent_id is not None and isinstance(source, str) and source in _SOURCES
                        and type(rid) is int and 0 <= rid <= key[0] < before_round
                        and (source != "molecule" or rid < key[0]))
        parent, parent_status = _bounded_structure(row.get("parent_smiles") if valid_source else None)
        if parent is None and valid_source and row.get("parent_structure_status") == "omitted_length_limit":
            parent_status = "omitted_length_limit"
        if not valid_source:
            source, rid = ("conflicting_sources" if source == "conflicting_sources" else "unavailable"), None
        scaffold, scaffold_status, change = _facts(candidate, parent)
        from .verified_edits import describe_edit
        edit_details = describe_edit(parent, candidate)
        clean.append({"round_id": key[0], "candidate_id": key[1], "parent_id": parent_id,
                      "candidate_smiles": candidate, "candidate_structure_status": status,
                      "parent_smiles": parent, "parent_structure_status": parent_status,
                      "parent_source": source, "parent_source_round": rid,
                      "structural_change": change, "edit_details": edit_details, "murcko_scaffold": scaffold,
                      "murcko_scaffold_status": scaffold_status,
                      "evaluation": _evaluation(line)})
    result = json.dumps(clean, separators=(",", ":"), ensure_ascii=True)
    return result if clean and len(result) <= MAX_STRUCTURE_CHARS else None


def render_structure_observations(payload: str) -> str:
    """Render only the revalidated JSON returned by structure_observations_from_hint."""
    lines = []
    for row in json.loads(payload):
        def structure(key, status):
            value = row[key]
            return value if value is not None else "unavailable (" + row[status] + ")"
        lines.append(f"r{row['round_id']} | {row['candidate_id']} | evaluation={row['evaluation']}")
        lines.append("  candidate_smiles=" + structure('candidate_smiles', 'candidate_structure_status'))
        lines.append("  parent_smiles=" + structure('parent_smiles', 'parent_structure_status'))
        lines.append("  structural_change=" + row['structural_change'])
        detail = row['edit_details']
        for side in ('parent', 'candidate'):
            if detail[side + '_sites']:
                sites=','.join(str(x) for x in detail[side + '_sites'])
                env=detail[side + '_environment'] or 'unavailable'
                lines.append(f"  {side}_site={sites}; local_fragment={env}")
        lines.append("  murcko_scaffold=" + (row['murcko_scaffold'] if row['murcko_scaffold'] else row['murcko_scaffold_status']))
    result = '\n'.join(lines)
    return result if len(result) <= MAX_STRUCTURE_CHARS else ''
