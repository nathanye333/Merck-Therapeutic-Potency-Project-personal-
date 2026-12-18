"""Open/close allocation journal: which parents got seats → next-round F outcomes."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from docking_selection.optimization_metric import OptimizationMetric

JOURNAL_FILE = "allocation_journal.jsonl"
NEAR_MISS_EPS = 0.25
DEFAULT_COMPACT_ROWS = 8

OUTCOMES = frozenset(
    {"improved_best", "improved_parent", "near_miss", "flat", "worse"}
)


def _path(run_dir: Path) -> Path:
    return Path(run_dir) / JOURNAL_FILE


def load_journal(run_dir: Path) -> list[dict[str, Any]]:
    path = _path(run_dir)
    if not path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def _rewrite(run_dir: Path, rows: list[dict[str, Any]]) -> None:
    path = _path(run_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for row in rows:
            handle.write(json.dumps(row, sort_keys=True) + "\n")


def _append(run_dir: Path, row: dict[str, Any]) -> None:
    path = _path(run_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")


def open_allocation(
    run_dir: Path,
    *,
    round_id: int,
    focus_parents: list[str] | None = None,
    focus_seed_ids: list[str] | None = None,
    niche_parents: list[str] | None = None,
    explore_parents: list[str] | None = None,
    tool_prefer: dict[str, list[str]] | None = None,
    stance: str | None = None,
    run_best_f: float | None = None,
    rationale: str | None = None,
) -> dict[str, Any]:
    """Append an open allocation row; idempotent for same round while still open."""
    for row in load_journal(run_dir):
        if (
            row.get("status") == "open"
            and int(row.get("opened_round") or -1) == int(round_id)
        ):
            return row
    focus = [s for s in (focus_parents or []) if isinstance(s, str) and s]
    seeds = [s for s in (focus_seed_ids or []) if isinstance(s, str) and s]
    # Pair smiles↔seed_id when parallel lists align.
    focus_entries = []
    for i, smi in enumerate(focus):
        entry = {"smiles": smi}
        if i < len(seeds):
            entry["seed_id"] = seeds[i]
        focus_entries.append(entry)
    row = {
        "status": "open",
        "opened_round": int(round_id),
        "closed_round": None,
        "stance": stance,
        "rationale": (rationale or "")[:400] or None,
        "focus_parents": focus,
        "focus_seed_ids": seeds,
        "focus_entries": focus_entries,
        "niche_parents": [s for s in (niche_parents or []) if isinstance(s, str) and s],
        "explore_parents": [
            s for s in (explore_parents or []) if isinstance(s, str) and s
        ],
        "tool_prefer": {
            str(k): [p for p in (v or []) if isinstance(p, str) and p]
            for k, v in (tool_prefer or {}).items()
            if isinstance(k, str)
        },
        "run_best_f": run_best_f,
        "parent_outcomes": None,
        "outcome": None,
    }
    _append(run_dir, row)
    return row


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


def _f_score(dock: float | None, smiles: str | None) -> float | None:
    if dock is None:
        return None
    q = _qed(smiles)
    if q is None:
        return float(dock)
    return float(dock) + 10.0 * (1.0 - q)


def _label_outcome(
    *,
    best_child_f: float | None,
    parent_f: float | None,
    run_best_f: float | None,
    near_eps: float = NEAR_MISS_EPS,
) -> str:
    if best_child_f is None:
        return "flat"
    if run_best_f is not None and best_child_f < float(run_best_f) - 1e-9:
        return "improved_best"
    if parent_f is not None and best_child_f < float(parent_f) - 1e-9:
        return "improved_parent"
    if run_best_f is not None and (best_child_f - float(run_best_f)) <= near_eps:
        return "near_miss"
    if parent_f is not None and best_child_f > float(parent_f) + near_eps:
        return "worse"
    return "flat"


def score_parent_children(
    children: list[dict[str, Any]],
    *,
    parent_smiles: str,
    parent_f: float | None,
    run_best_f: float | None,
    near_eps: float = NEAR_MISS_EPS,
    metric: OptimizationMetric | None = None,
) -> dict[str, Any]:
    """Score docked children of one focus parent in the campaign objective."""
    parent_mk = _murcko(parent_smiles)
    best_f = None
    best_dock = None
    novel = False
    n = 0
    for child in children:
        if not isinstance(child, dict):
            continue
        try:
            dock = float(child.get("docking_score") or child.get("dock"))
        except (TypeError, ValueError):
            continue
        smi = child.get("canonical_smiles") or child.get("smiles") or child.get(
            "original_smiles"
        )
        if not isinstance(smi, str) or not smi:
            continue
        n += 1
        try:
            f = metric.from_docking(dock, smiles=smi) if metric is not None else _f_score(dock, smi)
        except ValueError:
            continue
        if f is None:
            continue
        if best_f is None or f < best_f:
            best_f = f
            best_dock = dock
        mk = _murcko(smi)
        if mk and parent_mk and mk != parent_mk:
            novel = True
    outcome = _label_outcome(
        best_child_f=best_f,
        parent_f=parent_f,
        run_best_f=run_best_f,
        near_eps=near_eps,
    )
    delta_parent = (
        None if best_f is None or parent_f is None else float(best_f) - float(parent_f)
    )
    delta_best = (
        None
        if best_f is None or run_best_f is None
        else float(best_f) - float(run_best_f)
    )
    return {
        "parent": parent_smiles,
        "parent_f": float(parent_f) if parent_f is not None else None,
        "n_docked_children": n,
        "best_child_f": best_f,
        "best_child_dock": best_dock,
        "delta_f_vs_parent": delta_parent,
        "delta_f_vs_run_best": delta_best,
        "novel_murcko_hit": novel,
        "outcome": outcome,
    }


def children_by_parent_from_candidates(
    candidates_csv: Path,
    parents: list[str],
    *,
    seed_ids: list[str] | None = None,
    focus_entries: list[dict[str, Any]] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Group completed docks by parent SMILES (parent_id is usually seed_id)."""
    import csv

    parent_set = {p for p in parents if p}
    if not parent_set or not candidates_csv.is_file():
        return {p: [] for p in parent_set}
    seed_to_smi: dict[str, str] = {}
    if focus_entries:
        for entry in focus_entries:
            if not isinstance(entry, dict):
                continue
            smi = entry.get("smiles")
            sid = entry.get("seed_id")
            if isinstance(smi, str) and isinstance(sid, str) and smi and sid:
                seed_to_smi[sid] = smi
    if seed_ids:
        for i, sid in enumerate(seed_ids):
            if isinstance(sid, str) and sid and i < len(parents):
                seed_to_smi.setdefault(sid, parents[i])
    buckets: dict[str, list[dict[str, Any]]] = {p: [] for p in parent_set}
    try:
        with candidates_csv.open(encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                if str(row.get("docking_status") or "").lower() != "completed":
                    continue
                parent_id = (row.get("parent_id") or "").strip()
                matched = None
                if parent_id in parent_set:
                    matched = parent_id
                elif parent_id in seed_to_smi:
                    matched = seed_to_smi[parent_id]
                if matched is None or matched not in buckets:
                    continue
                buckets[matched].append(dict(row))
    except OSError:
        return {p: [] for p in parent_set}
    return buckets


def close_open_allocations(
    run_dir: Path,
    *,
    closed_round: int,
    candidates_csv: Path | None = None,
    parent_f_lookup: dict[str, float] | None = None,
    run_best_f: float | None = None,
    near_eps: float = NEAR_MISS_EPS,
    metric: OptimizationMetric | None = None,
) -> list[dict[str, Any]]:
    """Close open rows opened before ``closed_round`` with per-parent F outcomes."""
    rows = load_journal(run_dir)
    if not rows:
        return []
    closed: list[dict[str, Any]] = []
    changed = False
    f_lookup = parent_f_lookup or {}
    for row in rows:
        if row.get("status") != "open":
            continue
        opened = row.get("opened_round")
        if type(opened) is not int or opened >= int(closed_round):
            continue
        focus = [p for p in (row.get("focus_parents") or []) if isinstance(p, str)]
        best_at_open = row.get("run_best_f")
        if best_at_open is None:
            best_at_open = run_best_f
        buckets: dict[str, list[dict[str, Any]]] = {p: [] for p in focus}
        if candidates_csv is not None:
            buckets = children_by_parent_from_candidates(
                candidates_csv,
                focus,
                seed_ids=[
                    s for s in (row.get("focus_seed_ids") or []) if isinstance(s, str)
                ],
                focus_entries=[
                    e
                    for e in (row.get("focus_entries") or [])
                    if isinstance(e, dict)
                ],
            )
        parent_outcomes = []
        for parent in focus:
            outcome = score_parent_children(
                buckets.get(parent) or [],
                parent_smiles=parent,
                parent_f=f_lookup.get(parent),
                run_best_f=(
                    float(best_at_open) if best_at_open is not None else None
                ),
                near_eps=near_eps,
                metric=metric,
            )
            # Persist parent_f so QED-recovery can detect dock↑/f↓ hops.
            if "parent_f" not in outcome and parent in f_lookup:
                outcome["parent_f"] = float(f_lookup[parent])
            parent_outcomes.append(outcome)
        # Round-level rollup: best among parent outcomes.
        rollup = "flat"
        if any(o.get("outcome") == "improved_best" for o in parent_outcomes):
            rollup = "improved_best"
        elif any(o.get("outcome") == "improved_parent" for o in parent_outcomes):
            rollup = "improved_parent"
        elif any(o.get("outcome") == "near_miss" for o in parent_outcomes):
            rollup = "near_miss"
        elif parent_outcomes and all(
            o.get("outcome") == "worse" for o in parent_outcomes
        ):
            rollup = "worse"
        # Dock↑ but f↓ is not a success — queue sticky QED recovery.
        try:
            from strategy_planner.qed_pen_escape import (
                update_qed_recovery_from_outcomes,
            )

            flagged = update_qed_recovery_from_outcomes(
                run_dir,
                parent_outcomes,
                parent_f_lookup=f_lookup,
            )
            if flagged:
                row["qed_recovery_flagged"] = list(flagged)
                if rollup in {"improved_best", "improved_parent", "near_miss"}:
                    # Downgrade dock-only mirages when every flagged parent is recovery.
                    if all(
                        (o.get("parent") in flagged)
                        or o.get("outcome") in {"flat", "worse", None}
                        for o in parent_outcomes
                    ):
                        rollup = "flat"
        except Exception:
            pass
        row["status"] = "closed"
        row["closed_round"] = int(closed_round)
        row["parent_outcomes"] = parent_outcomes
        row["outcome"] = rollup
        if run_best_f is not None:
            row["run_best_f_at_close"] = float(run_best_f)
        closed.append(row)
        changed = True
    if changed:
        _rewrite(run_dir, rows)
    return closed


def parent_memory_stats(run_dir: Path) -> dict[str, dict[str, Any]]:
    """Aggregate focus tries / last outcome / best child δF per parent SMILES."""
    stats: dict[str, dict[str, Any]] = {}
    for row in load_journal(run_dir):
        if row.get("status") != "closed":
            continue
        for outcome in row.get("parent_outcomes") or []:
            if not isinstance(outcome, dict):
                continue
            parent = outcome.get("parent")
            if not isinstance(parent, str) or not parent:
                continue
            entry = stats.setdefault(
                parent,
                {
                    "n_focus_tries": 0,
                    "last_outcome": None,
                    "best_child_delta_f": None,
                    "outcomes": Counter(),
                },
            )
            entry["n_focus_tries"] = int(entry["n_focus_tries"]) + 1
            label = outcome.get("outcome")
            if isinstance(label, str):
                entry["last_outcome"] = label
                entry["outcomes"][label] += 1
            delta = outcome.get("delta_f_vs_run_best")
            if isinstance(delta, (int, float)):
                prev = entry.get("best_child_delta_f")
                if prev is None or float(delta) < float(prev):
                    entry["best_child_delta_f"] = float(delta)
    return stats


def compact_allocation_memory_block(
    run_dir: Path,
    *,
    max_rows: int = DEFAULT_COMPACT_ROWS,
) -> str:
    """Bounded text for soft LLM: recent closed allocations + stale parents."""
    rows = [r for r in load_journal(run_dir) if r.get("status") == "closed"]
    lines = [f"Allocation memory (closed={len(rows)}, showing≤{max_rows}):"]
    if not rows:
        lines.append("  (none yet)")
        return "\n".join(lines)
    for row in rows[-max(1, int(max_rows)) :]:
        opened = row.get("opened_round")
        outcome = row.get("outcome")
        focus = row.get("focus_parents") or []
        focus_s = ",".join(str(s)[:40] for s in focus[:3])
        if len(focus) > 3:
            focus_s += ",…"
        detail = []
        for po in (row.get("parent_outcomes") or [])[:3]:
            if not isinstance(po, dict):
                continue
            bf = po.get("best_child_f")
            dlt = po.get("delta_f_vs_run_best")
            detail.append(
                f"{str(po.get('outcome'))}"
                f"(F={bf if bf is not None else 'n/a'}"
                f",δbest={dlt if dlt is not None else 'n/a'})"
            )
        detail_s = "; ".join(detail) if detail else "—"
        lines.append(
            f"  R{opened} outcome={outcome} focus=[{focus_s}] → {detail_s}"
        )
    # Stale parents: many flat/worse tries.
    stats = parent_memory_stats(run_dir)
    stale = []
    for parent, entry in stats.items():
        outcomes = entry.get("outcomes") or Counter()
        bad = int(outcomes.get("flat", 0)) + int(outcomes.get("worse", 0))
        good = int(outcomes.get("improved_best", 0)) + int(
            outcomes.get("improved_parent", 0)
        )
        tries = int(entry.get("n_focus_tries") or 0)
        if tries >= 2 and bad >= 2 and good == 0:
            stale.append((tries, bad, parent, entry.get("last_outcome")))
    stale.sort(reverse=True)
    if stale:
        lines.append("Stale focus parents (prefer diversify / avoid re-grind):")
        for tries, bad, parent, last in stale[:6]:
            lines.append(
                f"  tries={tries} flat/worse={bad} last={last} smi={parent[:56]}"
            )
    return "\n".join(lines)
