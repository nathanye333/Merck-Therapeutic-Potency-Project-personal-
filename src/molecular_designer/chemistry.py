"""Designer batch validation on top of shared chemistry_scoring.

RDKit canonicalize / property analysis / basic filters live in
``chemistry_scoring``. This module only:

- shapes Designer Candidate objects
- enforces exact requested count for the repair loop
- records keep/avoid SMARTS mismatches as soft warnings (not hard rejects)
"""

from __future__ import annotations

from dataclasses import dataclass, field

from chemistry_scoring.filters import BasicFilterConfig, apply_basic_filters
from chemistry_scoring.preprocessing import preprocess_candidates
from molecular_designer.schemas import Candidate, DesignerRequest, SearchMode


@dataclass
class RejectedCandidate:
    smiles: str
    reason: str


@dataclass
class BatchValidationResult:
    accepted: list[Candidate] = field(default_factory=list)
    rejected: list[RejectedCandidate] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    # keep/avoid SMARTS are soft guidance: mismatches are recorded, not rejected.
    soft_warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.reasons


def standardize_smiles(smiles: str) -> str | None:
    """
    Canonical SMILES if RDKit-valid and passing structural basic filters.

    MW is not applied here (callers that need MW use validate_candidate_batch).
    """
    if not isinstance(smiles, str) or not smiles.strip():
        return None

    record = apply_basic_filters(
        preprocess_candidates([{"smiles": smiles}]),
        BasicFilterConfig(mw_range=None),
    )[0]

    if (
        record.get("valid")
        and record.get("passes_basic_filter")
        and not record.get("duplicate")
    ):
        return record.get("canonical_smiles")
    return None


def _rejection_reason(record: dict) -> str:
    smiles_in = str(record.get("smiles") or "")
    canonical = record.get("canonical_smiles")

    if not record.get("valid", False):
        return f"RDKit rejected: {smiles_in!r}"

    if record.get("duplicate"):
        return f"duplicate after canonicalize: {canonical}"

    reasons = record.get("filter_reasons") or []
    mw = record.get("molecular_weight")
    for reason in reasons:
        if reason.startswith("molecular_weight_out_of_range") and mw is not None:
            # Keep a compact, repair-friendly MW message.
            return f"MW {mw:.1f} outside range: {canonical or smiles_in}"
        if reason == "multiple_fragments":
            return f"RDKit rejected: {smiles_in!r}"
        if reason.startswith("disallowed_atomic_numbers"):
            return f"RDKit rejected: {smiles_in!r}"

    if reasons:
        return f"{'; '.join(reasons)}: {canonical or smiles_in}"
    return f"filtered: {smiles_in!r}"


def _smarts_soft_warnings(canonical: str, request: DesignerRequest) -> list[str]:
    """Describe keep/avoid SMARTS mismatches without rejecting the molecule."""
    from rdkit import Chem

    warnings: list[str] = []
    mol = Chem.MolFromSmiles(canonical)
    if mol is None:
        return warnings

    for pattern in request.seed.keep_smarts:
        query = Chem.MolFromSmarts(pattern)
        if query is None or not mol.HasSubstructMatch(query):
            warnings.append(f"soft keep miss {pattern!r}: {canonical}")

    for pattern in [*request.seed.avoid_smarts, *request.global_constraints.avoid_smarts]:
        query = Chem.MolFromSmarts(pattern)
        if query is not None and mol.HasSubstructMatch(query):
            warnings.append(f"soft avoid hit {pattern!r}: {canonical}")
    return warnings


def validate_candidate_batch(
    raw_candidates: list[dict],
    request: DesignerRequest,
    filter_config: BasicFilterConfig | None = None,
    *,
    require_exact_count: bool = True,
    retained: list[Candidate] | None = None,
) -> BatchValidationResult:
    """Standardize, dedupe, filter via chemistry_scoring, check count."""
    result = BatchValidationResult(accepted=list(retained or ()))
    retained_smiles = {candidate.smiles for candidate in result.accepted}
    has_nominee = any(candidate.designer_nominee for candidate in result.accepted)
    mode: SearchMode = request.seed.mode
    seed_id = request.seed.seed_id
    mw_lo, mw_hi = request.global_constraints.mw

    if not isinstance(raw_candidates, list):
        result.reasons.append("candidates is not a list")
        return result

    prepared: list[dict] = []
    for idx, item in enumerate(raw_candidates):
        if not isinstance(item, dict):
            reason = f"candidates[{idx}] is not an object"
            result.rejected.append(RejectedCandidate(smiles="", reason=reason))
            continue

        smiles_in = item.get("smiles")
        if not isinstance(smiles_in, str) or not smiles_in.strip():
            reason = f"candidates[{idx}] missing smiles"
            result.rejected.append(
                RejectedCandidate(smiles=str(smiles_in or ""), reason=reason)
            )
            continue

        note = item.get("note") or ""
        if not isinstance(note, str):
            note = str(note)

        prepared.append({"smiles": smiles_in, "note": note,
                         "designer_nominee": item.get("designer_nominee") is True})

    if prepared:
        filtered = apply_basic_filters(
            preprocess_candidates(prepared),
            filter_config or BasicFilterConfig(
                mw_range=(float(mw_lo), float(mw_hi)),
                avoid_elements=frozenset(
                    request.global_constraints.avoid_elements
                ),
            ),
        )

        for record in filtered:
            if (
                record.get("valid")
                and not record.get("duplicate")
                and record.get("passes_basic_filter")
            ):
                if record["canonical_smiles"] in retained_smiles:
                    result.rejected.append(RejectedCandidate(
                        smiles=record["canonical_smiles"],
                        reason="duplicate of a retained candidate",
                    ))
                    continue
                soft = _smarts_soft_warnings(record["canonical_smiles"], request)
                result.soft_warnings.extend(soft)
                nominee = request.nominate_local_candidate and not has_nominee and record.get("designer_nominee", False)
                has_nominee |= nominee
                result.accepted.append(
                    Candidate(
                        smiles=record["canonical_smiles"],
                        parent_seed_id=seed_id,
                        mode=mode,
                        note=record.get("note") or "",
                        designer_nominee=nominee,
                    )
                )
            else:
                result.rejected.append(
                    RejectedCandidate(
                        smiles=str(record.get("smiles") or ""),
                        reason=_rejection_reason(record),
                    )
                )

    n = request.n_for_this_seed
    if len(result.accepted) > n:
        result.accepted = result.accepted[:n]

    if require_exact_count and len(result.accepted) != n:
        result.reasons.append(
            f"need exactly {n} valid unique SMILES, got {len(result.accepted)} "
            f"({len(result.rejected)} rejected)"
        )
        if result.rejected:
            examples = "; ".join(r.reason for r in result.rejected[:5])
            result.reasons.append(f"rejected examples: {examples}")

    return result
