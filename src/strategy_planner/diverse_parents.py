"""Select strong non-leader Murcko elites as preferred enum parents."""

from __future__ import annotations

from typing import Any


def diverse_enum_parents(
    *,
    elite_smiles: list[str],
    elite_scores: dict[str, float] | None = None,
    leader_smiles: str | None = None,
    dock_ceiling: float = -13.5,
    max_parents: int = 8,
) -> list[str]:
    """Return elites with dock ≤ dock_ceiling whose Murcko ≠ leader.

    Soft-fails to [] on RDKit errors.
    """
    if not elite_smiles:
        return []
    scores = elite_scores or {}
    try:
        from docking_selection.fingerprints import Fingerprinter
        from rdkit import Chem
    except Exception:
        return []

    fp = Fingerprinter()

    def _canon(s: str) -> str | None:
        mol = Chem.MolFromSmiles(s)
        if mol is None:
            return None
        try:
            return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
        except Exception:
            return None

    def _murcko(s: str) -> str:
        try:
            return fp.scaffold(s, generic=True) or ""
        except Exception:
            return ""

    leader_m = _murcko(leader_smiles) if leader_smiles else ""
    if not leader_m and elite_smiles:
        # Best (most negative) scored elite as leader.
        best_smi = None
        best_sc = None
        for raw in elite_smiles:
            sc = scores.get(raw)
            if sc is None:
                continue
            if best_sc is None or float(sc) < best_sc:
                best_sc = float(sc)
                best_smi = raw
        if best_smi:
            leader_m = _murcko(best_smi)

    ranked: list[tuple[float, str]] = []
    seen: set[str] = set()
    for raw in elite_smiles:
        smi = _canon(raw)
        if not smi or smi in seen:
            continue
        seen.add(smi)
        sc = scores.get(raw, scores.get(smi))
        if sc is None:
            continue
        if float(sc) > float(dock_ceiling):
            continue
        if leader_m and _murcko(smi) == leader_m:
            continue
        ranked.append((float(sc), smi))

    ranked.sort(key=lambda t: t[0])  # minimize dock
    return [s for _, s in ranked[: max(0, int(max_parents))]]


def leader_smiles_from_elites(
    elite_smiles: list[str],
    elite_scores: dict[str, float] | None,
) -> str | None:
    scores = elite_scores or {}
    best = None
    best_sc = None
    for smi in elite_smiles:
        sc = scores.get(smi)
        if sc is None:
            continue
        if best_sc is None or float(sc) < best_sc:
            best_sc = float(sc)
            best = smi
    return best
