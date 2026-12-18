"""Sticky niche-local parent slots for far-from-leader and high-QED elite SAR."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Literal

from rdkit import DataStructs
from rdkit.Chem import MolFromSmiles, QED

from strategy_planner.schemas import (
    EliteMolecule,
    NicheSlot,
    NicheSlotsState,
)

DEFAULT_NICHE_PATIENCE = 4
DEFAULT_NICHE_MAX_SIM_TO_LEADER = 0.70
DEFAULT_QED_NICHE_FLOOR = 0.55
# Optional floor for diversity niches (f2_qed_pen: ban greasy N02-style seats).
DEFAULT_DIVERSITY_NICHE_QED_FLOOR = None
# Same-niche: fingerprint similarity above this (or matching generic scaffold).
SAME_NICHE_SIMILARITY = 0.70

NicheKind = Literal["diversity", "qed"]


def _fingerprinter():
    from docking_selection.fingerprints import Fingerprinter

    return Fingerprinter()


def _run_best(elite_pool: list[EliteMolecule]) -> EliteMolecule | None:
    scored = [e for e in elite_pool if e.dock is not None]
    if not scored:
        return elite_pool[0] if elite_pool else None
    return min(scored, key=lambda e: (float(e.dock), e.seed_id))


def _sim(fp_a, fp_b) -> float:
    return float(DataStructs.TanimotoSimilarity(fp_a, fp_b))


def _elite_fps(elite_pool: list[EliteMolecule], fingerprinter) -> dict[str, object]:
    out: dict[str, object] = {}
    for elite in elite_pool:
        try:
            out[elite.seed_id] = fingerprinter.fingerprint(elite.smiles)
        except ValueError:
            continue
    return out


def _scaffold(smiles: str, fingerprinter) -> str:
    try:
        return fingerprinter.scaffold(smiles, generic=True)
    except ValueError:
        return ""


def qed_of(smiles: str) -> float | None:
    """RDKit QED in [0, 1], or None if unparseable."""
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


def high_qed_elites(
    elite_pool: list[EliteMolecule],
    *,
    qed_floor: float = DEFAULT_QED_NICHE_FLOOR,
    exclude_seed_ids: set[str] | None = None,
) -> list[tuple[EliteMolecule, float]]:
    """Elites with QED ≥ floor, ranked by better dock then higher QED.

    Excludes ``exclude_seed_ids`` (typically the run-best) so QED niches stay
    distinct from exploit-on-leader locals.
    """
    excluded = exclude_seed_ids or set()
    floor = float(qed_floor)
    ranked: list[tuple[EliteMolecule, float]] = []
    for elite in elite_pool:
        if elite.seed_id in excluded:
            continue
        qed = qed_of(elite.smiles)
        if qed is None or qed < floor:
            continue
        ranked.append((elite, qed))

    def sort_key(item: tuple[EliteMolecule, float]):
        elite, qed = item
        dock = float(elite.dock) if elite.dock is not None else float("inf")
        return (dock, -qed, elite.seed_id)

    ranked.sort(key=sort_key)
    return ranked


def far_from_run_best_elites(
    elite_pool: list[EliteMolecule],
    *,
    max_sim_to_leader: float = DEFAULT_NICHE_MAX_SIM_TO_LEADER,
    fingerprinter=None,
) -> list[tuple[EliteMolecule, float]]:
    """Niche-eligible elites: Tanimoto to run-best <= ``max_sim_to_leader``.

    Returns ``(elite, sim_to_leader)`` sorted by better dock, then farther from leader.
    """
    if not elite_pool:
        return []
    fp = fingerprinter or _fingerprinter()
    leader = _run_best(elite_pool)
    if leader is None:
        return []
    try:
        leader_fp = fp.fingerprint(leader.smiles)
        leader_scaffold = _scaffold(leader.smiles, fp)
    except ValueError:
        return []

    ranked: list[tuple[EliteMolecule, float]] = []
    for elite in elite_pool:
        if elite.seed_id == leader.seed_id:
            continue
        try:
            sim = _sim(fp.fingerprint(elite.smiles), leader_fp)
        except ValueError:
            continue
        if sim > max_sim_to_leader:
            continue
        ranked.append((elite, sim))

    def sort_key(item: tuple[EliteMolecule, float]):
        elite, sim = item
        dock = float(elite.dock) if elite.dock is not None else float("inf")
        same_scaffold = _scaffold(elite.smiles, fp) == leader_scaffold and leader_scaffold != ""
        # Prefer different generic scaffold, better dock, then farther from leader.
        return (same_scaffold, dock, sim, elite.seed_id)

    ranked.sort(key=sort_key)
    return ranked


def _best_in_niche(
    slot: NicheSlot,
    elite_pool: list[EliteMolecule],
    *,
    fps: dict[str, object],
    fingerprinter,
) -> EliteMolecule | None:
    """Best-scoring elite in the same niche as ``slot`` (scaffold or high Tanimoto)."""
    slot_fp = fps.get(slot.seed_id)
    if slot_fp is None:
        try:
            slot_fp = fingerprinter.fingerprint(slot.smiles)
        except ValueError:
            slot_fp = None
    slot_scaffold = _scaffold(slot.smiles, fingerprinter)
    members: list[EliteMolecule] = []
    for elite in elite_pool:
        elite_fp = fps.get(elite.seed_id)
        same = False
        if slot_scaffold and _scaffold(elite.smiles, fingerprinter) == slot_scaffold:
            same = True
        elif slot_fp is not None and elite_fp is not None:
            if _sim(elite_fp, slot_fp) > SAME_NICHE_SIMILARITY:
                same = True
        elif elite.seed_id == slot.seed_id or elite.smiles == slot.smiles:
            same = True
        if same:
            members.append(elite)
    if not members:
        return None
    scored = [e for e in members if e.dock is not None]
    if scored:
        return min(scored, key=lambda e: (float(e.dock), e.seed_id))
    return members[0]


def _make_slot(
    *,
    slot_id: str,
    elite: EliteMolecule,
    sim: float | None,
    round_index: int,
    kind: NicheKind,
    rsi: int = 0,
    admitted_round: int | None = None,
    qed: float | None = None,
) -> NicheSlot:
    return NicheSlot(
        slot_id=slot_id,
        seed_id=elite.seed_id,
        smiles=elite.smiles,
        best_dock=elite.dock,
        rounds_since_improvement=rsi,
        admitted_round=round_index if admitted_round is None else admitted_round,
        sim_to_leader=sim,
        kind=kind,
        qed=qed if qed is not None else qed_of(elite.smiles),
    )


def _refresh_kind_slots(
    prev_slots: list[NicheSlot],
    elite_pool: list[EliteMolecule],
    *,
    n_slots: int,
    kind: NicheKind,
    patience: int,
    max_sim: float,
    round_index: int,
    fps: dict[str, object],
    fingerprinter,
    leader: EliteMolecule | None,
    sim_to_leader,
    preferred_parents: list[EliteMolecule],
    used_ids: set[str],
    used_smiles: set[str],
    qed_floor: float,
    diversity_qed_floor: float | None = None,
) -> list[NicheSlot]:
    """Sticky refresh for one niche kind (diversity or qed)."""
    if n_slots <= 0:
        return []

    kept: list[NicheSlot] = []
    exclude_leader = {leader.seed_id} if leader is not None else set()
    div_qed_floor = (
        float(diversity_qed_floor) if diversity_qed_floor is not None else None
    )

    def _clears_diversity_qed(qed: float | None) -> bool:
        if div_qed_floor is None:
            return True
        return qed is not None and float(qed) >= div_qed_floor

    def diversity_candidates() -> list[tuple[EliteMolecule, float | None, float | None]]:
        out: list[tuple[EliteMolecule, float | None, float | None]] = []
        for elite, sim in far_from_run_best_elites(
            elite_pool, max_sim_to_leader=max_sim, fingerprinter=fingerprinter
        ):
            qed = qed_of(elite.smiles)
            if not _clears_diversity_qed(qed):
                continue
            out.append((elite, sim, qed))
        return out

    def qed_candidates() -> list[tuple[EliteMolecule, float | None, float | None]]:
        out: list[tuple[EliteMolecule, float | None, float | None]] = []
        for elite, qed in high_qed_elites(
            elite_pool, qed_floor=qed_floor, exclude_seed_ids=exclude_leader
        ):
            out.append((elite, sim_to_leader(elite), qed))
        return out

    candidates_fn = qed_candidates if kind == "qed" else diversity_candidates

    for index, old in enumerate(prev_slots[:n_slots]):
        niche_best = _best_in_niche(old, elite_pool, fps=fps, fingerprinter=fingerprinter)
        if niche_best is None:
            continue
        sim = sim_to_leader(niche_best)
        qed = qed_of(niche_best.smiles)
        # Diversity niches collapse when they drift into the leader series.
        if kind == "diversity" and sim is not None and sim > max_sim:
            continue
        # Diversity niches drop when below the optional anti-grease QED floor.
        if kind == "diversity" and not _clears_diversity_qed(qed):
            continue
        # QED niches drop when the niche no longer clears the QED floor.
        if kind == "qed" and (qed is None or qed < qed_floor):
            continue

        prev_dock = old.best_dock
        new_dock = niche_best.dock
        improved = (
            prev_dock is None
            or (new_dock is not None and float(new_dock) < float(prev_dock))
        )
        rsi = 0 if improved else int(old.rounds_since_improvement) + 1

        def _better_replacement():
            for cand, cand_sim, cand_qed in candidates_fn():
                if cand.seed_id == niche_best.seed_id:
                    continue
                if cand.seed_id in used_ids or cand.smiles in used_smiles:
                    continue
                if new_dock is None or cand.dock is None:
                    continue
                if float(cand.dock) >= float(new_dock):
                    continue
                if (
                    kind == "diversity"
                    and sim is not None
                    and cand_sim is not None
                    and cand_sim >= sim
                ):
                    continue
                if kind == "qed" and (cand_qed is None or cand_qed < qed_floor):
                    continue
                if kind == "diversity" and not _clears_diversity_qed(cand_qed):
                    continue
                return cand, cand_sim, cand_qed
            return None

        if rsi >= patience:
            # Diversity: drop on patience. QED: only drop when a qualifying
            # refill exists — otherwise keep sticky so patience cannot empty
            # both high-QED seats.
            replacement = _better_replacement()
            if replacement is not None:
                cand, cand_sim, cand_qed = replacement
                kept.append(
                    _make_slot(
                        slot_id=old.slot_id or f"N{index + 1:02d}",
                        elite=cand,
                        sim=cand_sim,
                        round_index=round_index,
                        kind=kind,
                        qed=cand_qed,
                    )
                )
                used_ids.add(cand.seed_id)
                used_smiles.add(cand.smiles)
                continue
            if kind != "qed":
                continue
            rsi = patience - 1

        replacement = _better_replacement()
        if replacement is not None and rsi < patience:
            # Opportunistic upgrade while still sticky.
            cand, cand_sim, cand_qed = replacement
            # Only replace mid-patience when the candidate is strictly better
            # (already enforced) — keep prior behavior of mid-cycle upgrades.
            kept.append(
                _make_slot(
                    slot_id=old.slot_id or f"N{index + 1:02d}",
                    elite=cand,
                    sim=cand_sim,
                    round_index=round_index,
                    kind=kind,
                    qed=cand_qed,
                )
            )
            used_ids.add(cand.seed_id)
            used_smiles.add(cand.smiles)
            continue

        kept.append(
            _make_slot(
                slot_id=old.slot_id or f"N{index + 1:02d}",
                elite=niche_best,
                sim=sim,
                round_index=round_index,
                kind=kind,
                rsi=rsi,
                admitted_round=old.admitted_round,
                qed=qed,
            )
        )
        used_ids.add(niche_best.seed_id)
        used_smiles.add(niche_best.smiles)

    def admit(elite: EliteMolecule, sim: float | None, qed: float | None) -> None:
        if len(kept) >= n_slots:
            return
        if elite.seed_id in used_ids or elite.smiles in used_smiles:
            return
        if leader is not None and elite.seed_id == leader.seed_id:
            return
        if kind == "diversity" and sim is not None and sim > max_sim:
            return
        if kind == "diversity" and not _clears_diversity_qed(qed):
            return
        if kind == "qed" and (qed is None or qed < qed_floor):
            return
        kept.append(
            _make_slot(
                slot_id=f"N{len(kept) + 1:02d}",
                elite=elite,
                sim=sim,
                round_index=round_index,
                kind=kind,
                qed=qed,
            )
        )
        used_ids.add(elite.seed_id)
        used_smiles.add(elite.smiles)

    for parent in preferred_parents:
        if len(kept) >= n_slots:
            break
        qed = qed_of(parent.smiles)
        if kind == "qed" and (qed is None or qed < qed_floor):
            continue
        if kind == "diversity" and not _clears_diversity_qed(qed):
            continue
        admit(parent, sim_to_leader(parent), qed)

    for elite, sim, qed in candidates_fn():
        if len(kept) >= n_slots:
            break
        admit(elite, sim, qed)

    return kept


def update_niche_slots(
    prev: NicheSlotsState | None,
    elite_pool: list[EliteMolecule],
    *,
    n_slots: int,
    patience: int = DEFAULT_NICHE_PATIENCE,
    max_similarity_to_leader: float = DEFAULT_NICHE_MAX_SIM_TO_LEADER,
    round_index: int = 0,
    fingerprinter=None,
    preferred_parents: list[EliteMolecule] | None = None,
    n_qed_slots: int = 0,
    qed_floor: float = DEFAULT_QED_NICHE_FLOOR,
    diversity_qed_floor: float | None = DEFAULT_DIVERSITY_NICHE_QED_FLOOR,
) -> NicheSlotsState:
    """Refresh sticky niche parents; replace on plateau / better-distant / collapse.

    When ``n_qed_slots > 0``, reserves that many seats for high-QED parents
    (QED ≥ ``qed_floor``, ranked by dock/f). Remaining seats are far-from-leader
    diversity niches. When filling empty seats, prefer ``preferred_parents``
    (e.g. basin shortlist / backtrack) before other elites. QED seats stay sticky
    through patience when no qualifying refill exists, so both seats cannot empty
    from stalling alone. When ``diversity_qed_floor`` is set, diversity seats
    also require QED ≥ that floor (blocks greasy raw-F2 cliffs).
    """
    n_slots = max(0, int(n_slots))
    patience = max(1, int(patience))
    max_sim = float(max_similarity_to_leader)
    floor = float(qed_floor)
    div_floor = (
        float(diversity_qed_floor) if diversity_qed_floor is not None else None
    )
    n_qed = min(max(0, int(n_qed_slots)), n_slots)
    n_div = n_slots - n_qed
    fp = fingerprinter or _fingerprinter()
    prev_slots = list(prev.slots) if prev is not None else []
    prev_qed = [s for s in prev_slots if s.kind == "qed"]
    prev_div = [s for s in prev_slots if s.kind != "qed"]
    # Legacy slots (no kind) treated as diversity; if we newly enable QED seats,
    # do not force old diversity parents into QED seats.
    fps = _elite_fps(elite_pool, fp)
    leader = _run_best(elite_pool)
    leader_fp = None
    if leader is not None:
        try:
            leader_fp = fp.fingerprint(leader.smiles)
        except ValueError:
            leader_fp = None

    def sim_to_leader(elite: EliteMolecule) -> float | None:
        if leader_fp is None:
            return None
        elite_fp = fps.get(elite.seed_id)
        if elite_fp is None:
            try:
                elite_fp = fp.fingerprint(elite.smiles)
            except ValueError:
                return None
        return _sim(elite_fp, leader_fp)

    used_ids: set[str] = set()
    used_smiles: set[str] = set()
    preferred = list(preferred_parents or [])

    qed_kept = _refresh_kind_slots(
        prev_qed,
        elite_pool,
        n_slots=n_qed,
        kind="qed",
        patience=patience,
        max_sim=max_sim,
        round_index=round_index,
        fps=fps,
        fingerprinter=fp,
        leader=leader,
        sim_to_leader=sim_to_leader,
        preferred_parents=preferred,
        used_ids=used_ids,
        used_smiles=used_smiles,
        qed_floor=floor,
        diversity_qed_floor=div_floor,
    )
    div_kept = _refresh_kind_slots(
        prev_div,
        elite_pool,
        n_slots=n_div,
        kind="diversity",
        patience=patience,
        max_sim=max_sim,
        round_index=round_index,
        fps=fps,
        fingerprinter=fp,
        leader=leader,
        sim_to_leader=sim_to_leader,
        preferred_parents=preferred,
        used_ids=used_ids,
        used_smiles=used_smiles,
        qed_floor=floor,
        diversity_qed_floor=div_floor,
    )

    kept = qed_kept + div_kept
    for index, slot in enumerate(kept):
        slot.slot_id = f"N{index + 1:02d}"

    return NicheSlotsState(
        slots=kept,
        patience=patience,
        max_similarity_to_leader=max_sim,
        round_index=round_index,
        qed_floor=floor if n_qed > 0 else None,
    )


def load_niche_slots(path: Path | str | None) -> NicheSlotsState | None:
    if path is None:
        return None
    path = Path(path)
    if not path.is_file():
        return None
    try:
        return NicheSlotsState.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def write_niche_slots(path: Path | str, state: NicheSlotsState) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(state.model_dump(mode="json"), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


def elite_for_slot(slot: NicheSlot, elite_pool: list[EliteMolecule]) -> EliteMolecule:
    for elite in elite_pool:
        if elite.seed_id == slot.seed_id or elite.smiles == slot.smiles:
            return elite
    return EliteMolecule(
        seed_id=slot.seed_id,
        smiles=slot.smiles,
        dock=slot.best_dock,
        short_label="niche",
    )
