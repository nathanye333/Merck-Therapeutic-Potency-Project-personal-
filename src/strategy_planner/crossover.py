"""Deterministic BRICS crossover planner tool."""

from __future__ import annotations

from typing import Any

from strategy_planner.schemas import CrossoverChild, CrossoverPicks

TOOL_NAME = "brics_crossover"
DEFAULT_MAX_PER_PAIR = 3
DEFAULT_PARENT_TANIMOTO_MAX = 0.70


def _canonical(smiles: str) -> str | None:
    from rdkit import Chem

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    try:
        return Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
    except Exception:
        return None


def _mw_ok(smiles: str, mw_band: tuple[float, float] | None) -> bool:
    if mw_band is None:
        return True
    from rdkit import Chem
    from rdkit.Chem import Descriptors

    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return False
    mw = float(Descriptors.MolWt(mol))
    return float(mw_band[0]) <= mw <= float(mw_band[1])


def _tanimoto(smiles_a: str, smiles_b: str, fingerprinter) -> float | None:
    from rdkit import DataStructs

    try:
        fp_a = fingerprinter.fingerprint(smiles_a)
        fp_b = fingerprinter.fingerprint(smiles_b)
    except ValueError:
        return None
    return float(DataStructs.TanimotoSimilarity(fp_a, fp_b))


def _brics_children_for_pair(
    smiles_a: str,
    smiles_b: str,
    *,
    max_per_pair: int,
) -> list[str]:
    """Enumerate BRICS recombinations from the union of parent fragments."""
    from rdkit import Chem
    from rdkit.Chem import BRICS

    mol_a = Chem.MolFromSmiles(smiles_a)
    mol_b = Chem.MolFromSmiles(smiles_b)
    if mol_a is None or mol_b is None:
        return []
    try:
        frags = set(BRICS.BRICSDecompose(mol_a)) | set(BRICS.BRICSDecompose(mol_b))
    except Exception:
        return []
    frag_mols = []
    for frag in sorted(frags):
        mol = Chem.MolFromSmiles(frag)
        if mol is not None:
            frag_mols.append(mol)
    if len(frag_mols) < 2:
        return []

    parents = {_canonical(smiles_a), _canonical(smiles_b)}
    parents.discard(None)
    seen: set[str] = set()
    out: list[str] = []
    try:
        builder = BRICS.BRICSBuild(frag_mols, scrambleReagents=False)
    except Exception:
        return []
    for mol in builder:
        if len(out) >= max_per_pair:
            break
        try:
            Chem.SanitizeMol(mol)
            smi = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
        except Exception:
            continue
        if not smi or "." in smi or smi in parents or smi in seen:
            continue
        seen.add(smi)
        out.append(smi)
    return out


def _pair_allowed(
    smiles_a: str,
    smiles_b: str,
    cluster_a: int | None,
    cluster_b: int | None,
    *,
    fingerprinter,
    max_tanimoto: float,
) -> bool:
    if smiles_a == smiles_b:
        return False
    if cluster_a is not None and cluster_b is not None:
        return cluster_a != cluster_b
    sim = _tanimoto(smiles_a, smiles_b, fingerprinter)
    if sim is None:
        return False
    return sim <= max_tanimoto


def _qed(smiles: str) -> float | None:
    from rdkit.Chem import MolFromSmiles, QED

    mol = MolFromSmiles(smiles)
    if mol is None:
        return None
    try:
        value = float(QED.qed(mol))
    except Exception:
        return None
    if not (0.0 <= value <= 1.0):
        return None
    return value


def build_parent_pairs(
    *,
    elite_smiles: list[str],
    niche_smiles: list[str] | None = None,
    shortlist_smiles: list[str] | None = None,
    cluster_by_smiles: dict[str, int | None] | None = None,
    fingerprinter=None,
    max_tanimoto: float = DEFAULT_PARENT_TANIMOTO_MAX,
    max_pairs: int = 32,
    prefer_qed_f2_bridge: bool = False,
    qed_bridge_floor: float = 0.70,
    qed_partner_floor: float = 0.35,
) -> list[tuple[str, str]]:
    """Fixed pairing: optional QED×dock bridge, then (run-best, niche/shortlist), adjacent elites.

    When ``prefer_qed_f2_bridge`` is set, prioritize high-QED parents (≥ floor) paired with
    OK-QED partners only (≥ partner floor, < bridge floor) so crossover combines druglike
    and potency-carrier chemotypes instead of two greasy naphs.
    """
    from docking_selection.fingerprints import Fingerprinter

    fp = fingerprinter or Fingerprinter()
    clusters = cluster_by_smiles or {}
    elites = [s for s in elite_smiles if isinstance(s, str) and s.strip()]
    if len(elites) < 1:
        return []
    run_best = elites[0]
    pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(a: str, b: str) -> None:
        if len(pairs) >= max_pairs:
            return
        ca, cb = _canonical(a), _canonical(b)
        if not ca or not cb or ca == cb:
            return
        key = (ca, cb) if ca <= cb else (cb, ca)
        if key in seen:
            return
        if not _pair_allowed(
            ca,
            cb,
            clusters.get(a, clusters.get(ca)),
            clusters.get(b, clusters.get(cb)),
            fingerprinter=fp,
            max_tanimoto=max_tanimoto,
        ):
            return
        seen.add(key)
        pairs.append((ca, cb))

    niche = [s for s in (niche_smiles or []) if isinstance(s, str) and s.strip()]
    shortlist = [s for s in (shortlist_smiles or []) if isinstance(s, str) and s.strip()]

    if prefer_qed_f2_bridge:
        pool: list[str] = []
        for smiles in elites + niche + shortlist:
            if smiles not in pool:
                pool.append(smiles)
        qeds = {s: _qed(s) for s in pool}
        high = [
            s
            for s in pool
            if qeds.get(s) is not None and float(qeds[s]) >= float(qed_bridge_floor)
        ]
        partners = [
            s
            for s in pool
            if qeds.get(s) is not None
            and float(qed_partner_floor) <= float(qeds[s]) < float(qed_bridge_floor)
        ]
        # Niches may join as partners only when they clear the OK-QED floor
        # (no greasy niche×high-QED bridges).
        for smiles in niche:
            q = qeds.get(smiles)
            if q is None:
                continue
            if (
                float(qed_partner_floor) <= float(q) < float(qed_bridge_floor)
                and smiles not in partners
            ):
                partners.append(smiles)
        # Skip pairing two low-QED greasy parents in this priority block.
        for a in high:
            for b in partners:
                add(a, b)
                if len(pairs) >= max_pairs:
                    return pairs

    for smiles in niche:
        if prefer_qed_f2_bridge:
            q = _qed(smiles)
            if q is None or float(q) < float(qed_partner_floor):
                continue
        add(run_best, smiles)
    for smiles in shortlist:
        if prefer_qed_f2_bridge:
            q = _qed(smiles)
            if q is None or float(q) < float(qed_partner_floor):
                continue
        add(run_best, smiles)
    for index in range(len(elites) - 1):
        # Avoid greasy×greasy adjacent fills when bridge mode is on.
        if prefer_qed_f2_bridge:
            qa, qb = _qed(elites[index]), _qed(elites[index + 1])
            if (
                qa is not None
                and qb is not None
                and qa < float(qed_bridge_floor)
                and qb < float(qed_bridge_floor)
            ):
                continue
        add(elites[index], elites[index + 1])
        if len(pairs) >= max_pairs:
            break
    return pairs


def brics_crossover(
    *,
    elite_smiles: list[str],
    niche_smiles: list[str] | None = None,
    shortlist_smiles: list[str] | None = None,
    cluster_by_smiles: dict[str, int | None] | None = None,
    n_children: int = 10,
    max_per_pair: int = DEFAULT_MAX_PER_PAIR,
    mw_band: tuple[float, float] | None = None,
    max_tanimoto: float = DEFAULT_PARENT_TANIMOTO_MAX,
    prefer_qed_f2_bridge: bool = False,
    qed_bridge_floor: float = 0.70,
    qed_partner_floor: float = 0.35,
) -> CrossoverPicks:
    """Produce deterministic BRICS crossover children. Soft-fails to empty."""
    arguments: dict[str, Any] = {
        "n_children": int(n_children),
        "max_per_pair": int(max_per_pair),
        "n_elites": len(elite_smiles or []),
        "n_niche": len(niche_smiles or []),
        "n_shortlist": len(shortlist_smiles or []),
        "prefer_qed_f2_bridge": bool(prefer_qed_f2_bridge),
        "qed_bridge_floor": float(qed_bridge_floor),
    }
    empty = CrossoverPicks(
        tool=TOOL_NAME, arguments=arguments, children=[], status="empty"
    )
    if n_children < 1:
        return empty
    try:
        from docking_selection.fingerprints import Fingerprinter

        fingerprinter = Fingerprinter()
        pairs = build_parent_pairs(
            elite_smiles=elite_smiles or [],
            niche_smiles=niche_smiles,
            shortlist_smiles=shortlist_smiles,
            cluster_by_smiles=cluster_by_smiles,
            fingerprinter=fingerprinter,
            max_tanimoto=max_tanimoto,
            prefer_qed_f2_bridge=prefer_qed_f2_bridge,
            qed_bridge_floor=qed_bridge_floor,
            qed_partner_floor=qed_partner_floor,
        )
        if not pairs:
            return empty

        clusters = cluster_by_smiles or {}
        ranked: list[tuple[int, str, str, str]] = []
        for parent_a, parent_b in pairs:
            try:
                kids = _brics_children_for_pair(
                    parent_a, parent_b, max_per_pair=max(1, int(max_per_pair))
                )
            except Exception:
                continue
            different_cluster = 0
            ca = clusters.get(parent_a)
            cb = clusters.get(parent_b)
            if ca is not None and cb is not None and ca != cb:
                different_cluster = 1
            for child in kids:
                if not _mw_ok(child, mw_band):
                    continue
                ranked.append((1 - different_cluster, child, parent_a, parent_b))

        ranked.sort(key=lambda row: (row[0], row[1], row[2], row[3]))
        children: list[CrossoverChild] = []
        seen: set[str] = set()
        for _, smiles, parent_a, parent_b in ranked:
            if smiles in seen:
                continue
            seen.add(smiles)
            children.append(
                CrossoverChild(
                    smiles=smiles,
                    parent_a=parent_a,
                    parent_b=parent_b,
                    source=TOOL_NAME,
                )
            )
            if len(children) >= n_children:
                break
        status = "ok" if children else "empty"
        return CrossoverPicks(
            tool=TOOL_NAME,
            arguments={**arguments, "n_pairs": len(pairs)},
            children=children,
            status=status,
        )
    except Exception as exc:
        return CrossoverPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )
