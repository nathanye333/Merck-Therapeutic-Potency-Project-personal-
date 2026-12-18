"""Recover each candidate's search mode (local / diverse / explore) and originating seed.

Only ``local`` proposals carry a ``parent_id``. The Designer's per-seed responses, which the
controller keeps in the saved ``generation`` payload as ``designer_responses``, do record
``mode`` and ``seed_id`` for every accepted candidate, so provenance is rebuilt from them.
When they are absent (fixed or single-call generators) the only available signal is
``parent_id``, and anything without one is reported as ``unknown`` rather than guessed.
"""
from __future__ import annotations

MODES = ("local", "diverse", "explore")
UNKNOWN = "unknown"


def provenance_lookup(generation):
    """Map canonical SMILES to ``{"mode", "seed_id"}`` from a saved generation payload.

    The first occurrence of a molecule wins, matching the controller, which keeps the first
    proposal of a duplicate molecule as the eligible one.
    """
    lookup: dict[str, dict] = {}
    if not isinstance(generation, dict):
        return lookup
    for response in generation.get("designer_responses") or []:
        if not isinstance(response, dict):
            continue
        for candidate in response.get("candidates") or []:
            if not isinstance(candidate, dict) or not isinstance(candidate.get("smiles"), str):
                continue
            mode = candidate.get("mode") or response.get("mode")
            if mode not in MODES:
                continue
            lookup.setdefault(candidate["smiles"], {
                "mode": mode, "seed_id": candidate.get("parent_seed_id") or response.get("seed_id")})
    return lookup


def _parent_id(row):
    proposal = row.get("proposal")
    return proposal.get("parent_id") if isinstance(proposal, dict) else row.get("parent_id")


def designer_record(row, lookup):
    """Match the proposal's SMILES to its Designer record.

    The Designer's candidate SMILES is exactly what became the proposal's ``smiles``; the controller's
    ``canonical_smiles`` can differ from it when its chemistry adapter re-standardizes (for example
    neutralizing a carboxylate), so the proposal text is the more reliable key.
    """
    if not lookup:
        return None
    proposal = row.get("proposal")
    if isinstance(proposal, dict):
        if proposal.get("generation_source") not in (None, "designer"):
            return None
        smiles = proposal.get("smiles")
        if isinstance(smiles, str):
            hit = lookup.get(smiles)
            if hit is not None or proposal.get("generation_source") == "designer":
                return hit
    # Older artifacts may record only the standardized SMILES.
    return lookup.get(row.get("canonical_smiles"))


def mode_for(row, lookup=None):
    """Search mode for one screened candidate row: recorded provenance, else ``parent_id``, else unknown."""
    proposal = row.get("proposal")
    explicit = proposal.get("search_mode") if isinstance(proposal, dict) else None
    if explicit in MODES:
        return explicit
    hit = designer_record(row, lookup)
    if hit:
        return hit["mode"]
    return "local" if _parent_id(row) else UNKNOWN


def seed_for(row, lookup=None):
    """Seed ID the candidate was generated from, when known."""
    hit = designer_record(row, lookup)
    if hit:
        return hit["seed_id"]
    return _parent_id(row) or None
