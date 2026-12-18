"""Small Pareto parent pool over raw F2, QED, and scaffold diversity.

Scalar elites can drop a near-hit that is slightly worse in f but offers a
better raw-F2 / QED trade-off for subsequent SAR. This pool keeps those parents
visible to the planner even when niche rules exclude them from the elite archive.
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from rdkit.Chem import MolFromSmiles, QED

from strategy_planner.schemas import EliteMolecule

DEFAULT_PARETO_PARENT_SLOTS = 6
DEFAULT_QED_PEN_WEIGHT = 10.0


def _qed_of(smiles: str) -> float | None:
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


def _scaffold(smiles: str) -> str:
    try:
        from docking_selection.fingerprints import Fingerprinter

        return Fingerprinter().scaffold(smiles, generic=True) or smiles
    except Exception:
        return smiles


def _raw_from_objective(objective: float, qed: float, *, weight: float) -> float:
    return float(objective) - float(weight) * (1.0 - float(qed))


def _candidate_rows(
    elites: Sequence[EliteMolecule],
    ranking: Sequence[Mapping[str, Any]] | None,
    starter_seeds: Sequence[Mapping[str, Any]] | None,
    known_scores: Mapping[str, float] | None,
    *,
    weight: float,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(
        *,
        seed_id: str,
        smiles: str,
        objective: float | None,
        raw: float | None = None,
        qed: float | None = None,
        short_label: str | None = None,
    ) -> None:
        if not isinstance(smiles, str) or not smiles or smiles in seen:
            return
        q = qed if qed is not None else _qed_of(smiles)
        if q is None:
            return
        obj = objective
        if obj is None and known_scores is not None:
            obj = known_scores.get(smiles)
        if obj is None and raw is not None:
            obj = float(raw) + float(weight) * (1.0 - q)
        if obj is None:
            return
        raw_f2 = float(raw) if raw is not None else _raw_from_objective(float(obj), q, weight=weight)
        seen.add(smiles)
        rows.append({
            "seed_id": seed_id,
            "smiles": smiles,
            "objective": float(obj),
            "raw_f2": float(raw_f2),
            "qed": float(q),
            "scaffold": _scaffold(smiles),
            "short_label": short_label or "pareto",
        })

    for elite in elites:
        if elite.dock is None:
            continue
        add(
            seed_id=elite.seed_id,
            smiles=elite.smiles,
            objective=float(elite.dock),
            short_label=elite.short_label or "elite",
        )

    for entry in ranking or []:
        if not isinstance(entry, Mapping):
            continue
        smiles = entry.get("smiles")
        cid = entry.get("candidate_id")
        score = entry.get("score")
        if not isinstance(smiles, str) or not isinstance(cid, str):
            continue
        try:
            obj = float(score)
        except (TypeError, ValueError):
            continue
        raw = entry.get("raw_docking_score")
        if raw is None:
            raw = entry.get("docking_score")
        try:
            raw_f = float(raw) if raw is not None else None
        except (TypeError, ValueError):
            raw_f = None
        qed = entry.get("qed")
        try:
            qed_f = float(qed) if qed is not None else None
        except (TypeError, ValueError):
            qed_f = None
        add(
            seed_id=cid,
            smiles=smiles,
            objective=obj,
            raw=raw_f,
            qed=qed_f,
            short_label="ranking",
        )

    for seed in starter_seeds or []:
        if not isinstance(seed, Mapping):
            continue
        smiles = seed.get("canonical_smiles") or seed.get("smiles")
        cid = seed.get("candidate_id") or seed.get("seed_id")
        if not isinstance(smiles, str) or not isinstance(cid, str):
            continue
        score = None
        if known_scores is not None:
            score = known_scores.get(smiles)
        if score is None:
            raw_score = seed.get("score")
            try:
                score = float(raw_score) if raw_score is not None else None
            except (TypeError, ValueError):
                score = None
        if score is None:
            continue
        add(
            seed_id=cid,
            smiles=smiles,
            objective=float(score),
            qed=seed.get("qed") if isinstance(seed.get("qed"), (int, float)) else None,
            short_label="starter",
        )
    return rows


def _pareto_front(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Non-dominated on minimize raw_f2 and maximize QED."""
    front: list[dict[str, Any]] = []
    for cand in rows:
        dominated = False
        for other in rows:
            if other is cand:
                continue
            better_or_eq_raw = other["raw_f2"] <= cand["raw_f2"]
            better_or_eq_qed = other["qed"] >= cand["qed"]
            strictly_better = (
                other["raw_f2"] < cand["raw_f2"] or other["qed"] > cand["qed"]
            )
            if better_or_eq_raw and better_or_eq_qed and strictly_better:
                dominated = True
                break
        if not dominated:
            front.append(cand)
    return front


def select_pareto_parents(
    elites: Sequence[EliteMolecule],
    *,
    ranking: Sequence[Mapping[str, Any]] | None = None,
    starter_seeds: Sequence[Mapping[str, Any]] | None = None,
    known_scores: Mapping[str, float] | None = None,
    max_parents: int = DEFAULT_PARETO_PARENT_SLOTS,
    weight: float = DEFAULT_QED_PEN_WEIGHT,
) -> list[EliteMolecule]:
    """Return up to ``max_parents`` Pareto parents, scaffold-diversified."""
    if max_parents < 1:
        return []
    rows = _candidate_rows(
        elites, ranking, starter_seeds, known_scores, weight=weight
    )
    if not rows:
        return []
    front = _pareto_front(rows)
    # Prefer stronger objective, then deeper raw F2, then higher QED.
    front.sort(key=lambda r: (r["objective"], r["raw_f2"], -r["qed"], r["seed_id"]))

    chosen: list[EliteMolecule] = []
    used_scaffolds: set[str] = set()
    # First pass: one per scaffold on the front.
    for row in front:
        if len(chosen) >= max_parents:
            break
        scaf = row["scaffold"]
        if scaf in used_scaffolds:
            continue
        used_scaffolds.add(scaf)
        chosen.append(
            EliteMolecule(
                seed_id=row["seed_id"],
                smiles=row["smiles"],
                dock=row["objective"],
                chemprop=None,
                short_label=f"pareto:{row['short_label']}",
            )
        )
    # Second pass: fill remaining seats from front regardless of scaffold.
    if len(chosen) < max_parents:
        have = {e.smiles for e in chosen}
        for row in front:
            if len(chosen) >= max_parents:
                break
            if row["smiles"] in have:
                continue
            chosen.append(
                EliteMolecule(
                    seed_id=row["seed_id"],
                    smiles=row["smiles"],
                    dock=row["objective"],
                    chemprop=None,
                    short_label=f"pareto:{row['short_label']}",
                )
            )
    return chosen


def merge_pareto_into_elites(
    elites: list[EliteMolecule],
    pareto: Iterable[EliteMolecule],
    *,
    max_extra: int = DEFAULT_PARETO_PARENT_SLOTS,
) -> list[EliteMolecule]:
    """Prepend missing Pareto parents (keep existing elite entries on SMILES clash)."""
    have = {e.smiles for e in elites}
    extras: list[EliteMolecule] = []
    for parent in pareto:
        if len(extras) >= max_extra:
            break
        if parent.smiles in have:
            continue
        have.add(parent.smiles)
        extras.append(parent)
    if not extras:
        return list(elites)
    return list(extras) + list(elites)
