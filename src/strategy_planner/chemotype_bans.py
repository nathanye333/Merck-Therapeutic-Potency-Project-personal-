"""Hard chemotype bans for QED-pen explore / selection (not soft prompt hints)."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

# Sulfonamide (incl. sulfonylureas / SO2N) and adamantane cage — common explore junk.
DEFAULT_QED_PEN_HARD_BAN_SMARTS: tuple[str, ...] = (
    "S(=O)(=O)[#7]",  # sulfonamide / sulfonyl-N
    "C1C2CC3CC1CC(C2)C3",  # adamantane
)


def resolve_hard_ban_smarts(
    planner_settings: Mapping[str, Any] | None,
    *,
    defaults: Sequence[str] = DEFAULT_QED_PEN_HARD_BAN_SMARTS,
) -> list[str]:
    """Return configured hard-ban SMARTS, or QED-pen defaults when unset."""
    settings = planner_settings if isinstance(planner_settings, Mapping) else {}
    raw = settings.get("hard_ban_smarts")
    if raw is None:
        return [str(p) for p in defaults if str(p).strip()]
    if not isinstance(raw, (list, tuple)):
        return [str(p) for p in defaults if str(p).strip()]
    out = [str(p).strip() for p in raw if str(p).strip()]
    return out


def _compile_queries(smarts_list: Sequence[str]):
    from rdkit import Chem

    queries = []
    for pattern in smarts_list:
        q = Chem.MolFromSmarts(pattern)
        if q is not None:
            queries.append((pattern, q))
    return queries


def banned_smarts_hit(smiles: str | None, smarts_list: Sequence[str]) -> str | None:
    """Return the first matching ban SMARTS, or None if clean / unparseable."""
    if not smiles or not smarts_list:
        return None
    from rdkit import Chem

    mol = Chem.MolFromSmiles(str(smiles))
    if mol is None:
        return None
    for pattern, query in _compile_queries(smarts_list):
        if mol.HasSubstructMatch(query):
            return pattern
    return None


def filter_banned_chemotypes(
    scored: list,
    *,
    smarts_list: Sequence[str],
) -> tuple[list, dict[str, Any]]:
    """Drop scored rows whose canonical SMILES hit a hard-ban SMARTS.

    Unparseable / missing SMILES pass through (other stages handle validity).
    """
    patterns = [str(p).strip() for p in smarts_list if str(p).strip()]
    if not patterns:
        return scored, {
            "smarts": [],
            "n_input": len(scored),
            "n_kept": len(scored),
            "n_skipped": 0,
            "hits": {},
        }

    kept: list = []
    hits: dict[str, int] = {}
    n_skip = 0
    for row in scored:
        if not isinstance(row, dict):
            kept.append(row)
            continue
        smi = row.get("canonical_smiles") or row.get("smiles")
        hit = banned_smarts_hit(smi if isinstance(smi, str) else None, patterns)
        if hit is not None:
            n_skip += 1
            hits[hit] = hits.get(hit, 0) + 1
            continue
        kept.append(row)
    info = {
        "smarts": patterns,
        "n_input": len(scored),
        "n_kept": len(kept),
        "n_skipped": n_skip,
        "hits": hits,
    }
    return kept, info
