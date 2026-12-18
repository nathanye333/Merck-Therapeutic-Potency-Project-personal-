"""Plateau parent board: scored shortlist for soft-LLM seat allocation."""

from __future__ import annotations

from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field

from strategy_planner.incubate_parents import is_incubate_elite
from strategy_planner.rules import is_plateau
from strategy_planner.schemas import EliteMolecule, NicheSlotsState, PlannerRequest

ParentRole = Literal["elite", "niche", "incubate", "explore", "near_best", "backtrack"]

DEFAULT_MAX_ROWS = 32
DEFAULT_FOCUS_K = 4
DEFAULT_NEAR_BEST_MARGIN = 1.0


class ParentBoardRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    role: ParentRole
    seed_id: str | None = None
    dock: float | None = None
    qed: float | None = None
    f: float | None = None
    murcko: str | None = None
    delta_f_vs_best: float | None = None
    rsi: int | None = None
    n_effort: int | None = None
    n_focus_tries: int = 0
    last_outcome: str | None = None
    best_child_delta_f: float | None = None


class ParentBoard(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rows: list[ParentBoardRow] = Field(default_factory=list)
    run_best_f: float | None = None
    plateau: bool = False


def _qed(smiles: str | None) -> float | None:
    if not smiles:
        return None
    try:
        from rdkit.Chem import MolFromSmiles, QED

        mol = MolFromSmiles(smiles)
        return float(QED.qed(mol)) if mol is not None else None
    except Exception:
        return None


def _murcko(smiles: str | None) -> str | None:
    if not smiles:
        return None
    try:
        from rdkit import Chem
        from rdkit.Chem.Scaffolds import MurckoScaffold

        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            return None
        return MurckoScaffold.MurckoScaffoldSmiles(mol=mol)
    except Exception:
        return None


def _objective_f(elite: EliteMolecule, qed: float | None) -> float | None:
    """Elite.dock is the campaign objective (often F for f2_qed_pen)."""
    if elite.dock is None:
        return None
    return float(elite.dock)


def _raw_dock_from_f(f: float | None, qed: float | None) -> float | None:
    if f is None or qed is None:
        return None
    return float(f) - 10.0 * (1.0 - float(qed))


def _lineage_stats(
    murcko: str | None, lineage_summary: Mapping[str, Any] | None
) -> tuple[int | None, int | None]:
    if not murcko or not isinstance(lineage_summary, Mapping):
        return None, None
    for row in lineage_summary.get("lineages") or []:
        if not isinstance(row, dict):
            continue
        if str(row.get("murcko") or "") != murcko:
            continue
        rsi = row.get("rounds_since_lineage_improve")
        n = row.get("n_docked")
        try:
            rsi_i = int(rsi) if rsi is not None else None
        except (TypeError, ValueError):
            rsi_i = None
        try:
            n_i = int(n) if n is not None else None
        except (TypeError, ValueError):
            n_i = None
        return rsi_i, n_i
    return None, None


def _join_memory(
    smiles: str, memory: Mapping[str, Mapping[str, Any]] | None
) -> tuple[int, str | None, float | None]:
    if not memory:
        return 0, None, None
    entry = memory.get(smiles) or {}
    tries = int(entry.get("n_focus_tries") or 0)
    last = entry.get("last_outcome")
    last_s = str(last) if isinstance(last, str) else None
    delta = entry.get("best_child_delta_f")
    try:
        delta_f = float(delta) if delta is not None else None
    except (TypeError, ValueError):
        delta_f = None
    return tries, last_s, delta_f


def _add_row(
    rows: list[ParentBoardRow],
    seen: set[str],
    *,
    smiles: str,
    role: ParentRole,
    seed_id: str | None,
    f: float | None,
    run_best_f: float | None,
    lineage_summary: Mapping[str, Any] | None,
    memory: Mapping[str, Mapping[str, Any]] | None,
) -> None:
    if not smiles or smiles in seen:
        return
    seen.add(smiles)
    qed = _qed(smiles)
    murcko = _murcko(smiles)
    rsi, n_effort = _lineage_stats(murcko, lineage_summary)
    tries, last, best_delta = _join_memory(smiles, memory)
    delta = None if f is None or run_best_f is None else float(f) - float(run_best_f)
    rows.append(
        ParentBoardRow(
            smiles=smiles,
            role=role,
            seed_id=seed_id,
            dock=_raw_dock_from_f(f, qed),
            qed=qed,
            f=f,
            murcko=murcko,
            delta_f_vs_best=delta,
            rsi=rsi,
            n_effort=n_effort,
            n_focus_tries=tries,
            last_outcome=last,
            best_child_delta_f=best_delta,
        )
    )


def build_parent_board(
    request: PlannerRequest,
    *,
    max_rows: int = DEFAULT_MAX_ROWS,
    near_best_margin: float = DEFAULT_NEAR_BEST_MARGIN,
    memory: Mapping[str, Mapping[str, Any]] | None = None,
    force: bool = False,
) -> ParentBoard:
    """Build a capped parent board on plateau (or when ``force``)."""
    plateau = bool(force or is_plateau(request))
    run_best = getattr(request.digest, "best_dock_so_far", None)
    if run_best is None and request.last_scorecard is not None:
        run_best = request.last_scorecard.best_dock
    try:
        run_best_f = float(run_best) if run_best is not None else None
    except (TypeError, ValueError):
        run_best_f = None

    if not plateau:
        return ParentBoard(rows=[], run_best_f=run_best_f, plateau=False)

    rows: list[ParentBoardRow] = []
    seen: set[str] = set()
    lineage = request.lineage_summary
    niche_smiles: set[str] = set()

    # Always pin the current best-f elite first while RSI is modest.
    try:
        pin_rsi = int(getattr(request, "best_f_pin_rsi", 12) or 12)
    except (TypeError, ValueError):
        pin_rsi = 12
    try:
        rsi_now = int(getattr(request.digest, "rounds_since_improvement", 0) or 0)
    except (TypeError, ValueError):
        rsi_now = 0
    if rsi_now < pin_rsi and run_best_f is not None:
        best_elite = None
        for elite in request.elite_pool or []:
            if not elite.smiles or elite.dock is None:
                continue
            try:
                score = float(elite.dock)
            except (TypeError, ValueError):
                continue
            if abs(score - float(run_best_f)) <= 1e-6:
                best_elite = elite
                break
        if best_elite is None:
            # Closest elite by objective if exact match missing.
            ranked = [
                e
                for e in (request.elite_pool or [])
                if e.smiles and e.dock is not None
            ]
            ranked.sort(key=lambda e: float(e.dock))
            best_elite = ranked[0] if ranked else None
        if best_elite is not None:
            _add_row(
                rows,
                seen,
                smiles=best_elite.smiles,
                role="near_best",
                seed_id=best_elite.seed_id,
                f=_objective_f(best_elite, None),
                run_best_f=run_best_f,
                lineage_summary=lineage,
                memory=memory,
            )

    niches: NicheSlotsState | None = request.niche_slots
    if niches is not None:
        for slot in niches.slots or []:
            if not slot.smiles:
                continue
            niche_smiles.add(slot.smiles)
            f = None
            if slot.best_dock is not None:
                try:
                    f = float(slot.best_dock)
                except (TypeError, ValueError):
                    f = None
            _add_row(
                rows,
                seen,
                smiles=slot.smiles,
                role="niche",
                seed_id=slot.seed_id,
                f=f,
                run_best_f=run_best_f,
                lineage_summary=lineage,
                memory=memory,
            )

    for elite in request.elite_pool or []:
        if not elite.smiles:
            continue
        if elite.smiles in niche_smiles:
            continue
        f = _objective_f(elite, None)
        if is_incubate_elite(elite):
            role: ParentRole = "incubate"
        elif elite.mode == "explore":
            role = "explore"
        elif (
            run_best_f is not None
            and f is not None
            and float(f) <= float(run_best_f) + float(near_best_margin)
        ):
            role = "near_best"
        else:
            role = "elite"
        _add_row(
            rows,
            seen,
            smiles=elite.smiles,
            role=role,
            seed_id=elite.seed_id,
            f=f,
            run_best_f=run_best_f,
            lineage_summary=lineage,
            memory=memory,
        )

    for elite in request.backtrack_pool or []:
        if not elite.smiles or elite.smiles in seen:
            continue
        f = _objective_f(elite, None)
        _add_row(
            rows,
            seen,
            smiles=elite.smiles,
            role="backtrack",
            seed_id=elite.seed_id,
            f=f,
            run_best_f=run_best_f,
            lineage_summary=lineage,
            memory=memory,
        )

    # Prefer stronger F (minimize), then fewer failed focus tries.
    def _sort_key(row: ParentBoardRow) -> tuple:
        f = row.f if row.f is not None else 0.0
        return (f, row.n_focus_tries, row.role)

    rows.sort(key=_sort_key)
    cap = max(1, int(max_rows))
    return ParentBoard(rows=rows[:cap], run_best_f=run_best_f, plateau=True)


def board_smiles_set(board: ParentBoard | Mapping[str, Any] | None) -> set[str]:
    if board is None:
        return set()
    if isinstance(board, ParentBoard):
        return {r.smiles for r in board.rows if r.smiles}
    rows = board.get("rows") if isinstance(board, Mapping) else None
    if not isinstance(rows, list):
        return set()
    out: set[str] = set()
    for row in rows:
        if isinstance(row, Mapping) and isinstance(row.get("smiles"), str):
            out.add(row["smiles"])
        elif isinstance(row, ParentBoardRow):
            out.add(row.smiles)
    return out


def coerce_parent_board(
    board: ParentBoard | Mapping[str, Any] | None,
) -> ParentBoard | None:
    """Validate a ParentBoard or JSON dump (private ``_`` keys stripped)."""
    if board is None:
        return None
    if isinstance(board, ParentBoard):
        return board
    if not isinstance(board, Mapping):
        return None
    try:
        payload = {k: v for k, v in board.items() if not str(k).startswith("_")}
        return ParentBoard.model_validate(payload)
    except Exception:
        return None


_STALE_OUTCOMES = frozenset({"flat", "worse"})
_FRESH_OUTCOMES = frozenset(
    {"near_miss", "improved_parent", "improved_best"}
)
_DEFAULT_STALE_MIN_TRIES = 2


def is_stale_focus_row(
    row: ParentBoardRow,
    *,
    min_tries: int = _DEFAULT_STALE_MIN_TRIES,
) -> bool:
    """True when focus has been tried repeatedly with only flat/worse outcomes.

    ``near_miss`` / improved outcomes stay eligible for deepen.
    """
    tries = int(row.n_focus_tries or 0)
    if tries < int(min_tries):
        return False
    last = str(row.last_outcome or "").strip().lower()
    if last in _FRESH_OUTCOMES:
        return False
    # No recorded outcome after multiple tries → treat as stale grind.
    if not last or last in _STALE_OUTCOMES:
        return True
    return False


def _focus_rank_key(row: ParentBoardRow) -> tuple:
    """Lower is better: fresh near-misses and untried diversify seats first."""
    last = str(row.last_outcome or "").strip().lower()
    near = 0 if last == "near_miss" else 1
    improved = 0 if last in {"improved_parent", "improved_best"} else 1
    untried = 0 if int(row.n_focus_tries or 0) == 0 else 1
    role_pref = {
        "incubate": 0,
        "backtrack": 1,
        "explore": 2,
        "niche": 3,
        "near_best": 4,
        "elite": 5,
    }.get(row.role, 6)
    f = float(row.f) if row.f is not None else 0.0
    return (near, improved, untried, int(row.n_focus_tries or 0), role_pref, f)


def _passes_focus_delta_f(
    row: ParentBoardRow,
    *,
    max_delta_f: float | None,
) -> bool:
    """Keep competitive focus seats; always allow incubate/near_best/backtrack."""
    if max_delta_f is None:
        return True
    if row.role in {"incubate", "near_best", "backtrack"}:
        return True
    if row.delta_f_vs_best is None:
        return True
    return float(row.delta_f_vs_best) <= float(max_delta_f)


def suggest_focus_parents(
    board: ParentBoard | None,
    *,
    focus_k: int = DEFAULT_FOCUS_K,
    exclude: Sequence[str] | None = None,
    allow_stale: bool = False,
    min_tries: int = _DEFAULT_STALE_MIN_TRIES,
    max_delta_f: float | None = None,
) -> list[str]:
    """Board-ordered focus SMILES, skipping stale flats unless ``allow_stale``."""
    if board is None or not board.rows:
        return []
    banned = {s for s in (exclude or []) if isinstance(s, str) and s}
    pool = [
        row
        for row in board.rows
        if row.smiles
        and row.smiles not in banned
        and (allow_stale or not is_stale_focus_row(row, min_tries=min_tries))
        and _passes_focus_delta_f(row, max_delta_f=max_delta_f)
    ]
    if not pool and not allow_stale:
        # Last resort: only stale rows exist — still return them rather than empty.
        pool = [
            row
            for row in board.rows
            if row.smiles
            and row.smiles not in banned
            and _passes_focus_delta_f(row, max_delta_f=max_delta_f)
        ]
    if not pool and max_delta_f is not None:
        # Relax δF gate rather than return empty.
        pool = [
            row
            for row in board.rows
            if row.smiles
            and row.smiles not in banned
            and (allow_stale or not is_stale_focus_row(row, min_tries=min_tries))
        ]
    pool.sort(key=_focus_rank_key)
    out: list[str] = []
    for row in pool:
        if row.smiles not in out:
            out.append(row.smiles)
        if len(out) >= max(1, int(focus_k)):
            break
    return out


def scaffold_ban_keys(smiles: str | None) -> set[str]:
    """Bemis–Murcko scaffold tokens for leader-ban matching.

    Intentionally omits Fingerprinter *generic* scaffolds: those collapse
    distinct monocycles (phenyl vs morpholine) onto the same saturated ring
    and would starve escape parents.
    """
    if not isinstance(smiles, str) or not smiles.strip():
        return set()
    keys: set[str] = set()
    try:
        from rdkit import Chem
        from rdkit.Chem.Scaffolds import MurckoScaffold

        mol = Chem.MolFromSmiles(smiles)
        if mol is not None:
            mk = MurckoScaffold.MurckoScaffoldSmiles(mol=mol)
            if isinstance(mk, str) and mk:
                keys.add(mk)
    except Exception:
        pass
    return keys


def strip_banned_scaffold_parents(
    picks: Sequence[str] | None,
    *,
    ban_keys: set[str] | None,
    champ_smiles: str | None = None,
) -> tuple[list[str], list[str]]:
    """Drop parents on banned Bemis–Murcko scaffolds (or exact champ SMILES).

    ``ban_keys`` may also contain lineage ids / generic tokens; a parent is
    dropped when its exact SMILES or Bemis–Murcko is in the ban set. Generic
    Fingerprinter ids only match when listed explicitly in ``ban_keys`` *and*
    equal to the parent's exact SMILES (rare) — they do not expand via
    generic-scaffold collapse.

    Returns ``(kept, dropped)``.
    """
    banned = {k for k in (ban_keys or set()) if isinstance(k, str) and k}
    if champ_smiles:
        banned |= scaffold_ban_keys(champ_smiles)
    raw = [s.strip() for s in (picks or []) if isinstance(s, str) and s.strip()]
    if not banned and not champ_smiles:
        return raw, []
    kept: list[str] = []
    dropped: list[str] = []
    champ = champ_smiles.strip() if isinstance(champ_smiles, str) else None
    for smi in raw:
        if champ and smi == champ:
            dropped.append(smi)
            continue
        if smi in banned:
            dropped.append(smi)
            continue
        if scaffold_ban_keys(smi) & banned:
            dropped.append(smi)
            continue
        if smi not in kept:
            kept.append(smi)
    return kept, dropped


def sanitize_focus_parent_picks(
    board: ParentBoard | Mapping[str, Any] | None,
    picks: Sequence[str] | None,
    *,
    focus_k: int = DEFAULT_FOCUS_K,
    min_tries: int = _DEFAULT_STALE_MIN_TRIES,
    backfill: bool = True,
    max_delta_f: float | None = None,
) -> tuple[list[str], list[str]]:
    """Drop stale / far-from-best focus SMILES and optionally backfill.

    Returns ``(cleaned_picks, dropped_stale)``.
    """
    pb = coerce_parent_board(board)
    focus_k = max(1, int(focus_k))
    raw = [s.strip() for s in (picks or []) if isinstance(s, str) and s.strip()]
    if pb is None:
        # No board → keep on-board-unknown picks truncated.
        out: list[str] = []
        for s in raw:
            if s not in out:
                out.append(s)
            if len(out) >= focus_k:
                break
        return out, []

    by_smi = {row.smiles: row for row in pb.rows if row.smiles}
    kept: list[str] = []
    dropped: list[str] = []
    for smi in raw:
        row = by_smi.get(smi)
        if row is None:
            continue  # off-board already filtered elsewhere
        if is_stale_focus_row(row, min_tries=min_tries):
            dropped.append(smi)
            continue
        if not _passes_focus_delta_f(row, max_delta_f=max_delta_f):
            dropped.append(smi)
            continue
        if smi not in kept:
            kept.append(smi)
        if len(kept) >= focus_k:
            break
    if backfill and len(kept) < focus_k:
        for smi in suggest_focus_parents(
            pb,
            focus_k=focus_k,
            exclude=kept,
            min_tries=min_tries,
            max_delta_f=max_delta_f,
        ):
            if smi not in kept:
                kept.append(smi)
            if len(kept) >= focus_k:
                break
    return kept[:focus_k], dropped


def compact_parent_board_block(board: ParentBoard | None, *, max_rows: int = 24) -> str:
    if board is None or not board.rows:
        return "Parent board: (empty / not plateau)"
    lines = [
        f"Parent board (plateau={board.plateau}, run_best_f={board.run_best_f}, "
        f"n={len(board.rows)}):"
        " pick focus_parents / niche_keep / explore_parents ONLY from these SMILES."
        " Do NOT pick rows marked STALE for focus (code will drop them)."
    ]
    for row in board.rows[: max(1, int(max_rows))]:
        stale = " STALE" if is_stale_focus_row(row) else ""
        lines.append(
            f"  role={row.role} f={row.f} dock={row.dock} qed={row.qed} "
            f"δF={row.delta_f_vs_best} rsi={row.rsi} tries={row.n_focus_tries} "
            f"last={row.last_outcome}{stale} smi={row.smiles}"
        )
    return "\n".join(lines)


def lookup_board_row(
    board: ParentBoard | None, smiles: str
) -> ParentBoardRow | None:
    if board is None:
        return None
    for row in board.rows:
        if row.smiles == smiles:
            return row
    return None
