"""Open/close intervention ledger for periodic trend Critic scoring."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

LEDGER_FILE = "intervention_outcomes.jsonl"


def _path(run_dir: Path) -> Path:
    return Path(run_dir) / LEDGER_FILE


def load_interventions(run_dir: Path) -> list[dict[str, Any]]:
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


def _append(run_dir: Path, row: dict[str, Any]) -> None:
    path = _path(run_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")


def goal_kpis(lineage_summary: dict[str, Any] | None, edit_trends: dict[str, Any] | None) -> dict[str, Any]:
    summary = lineage_summary or {}
    trends = edit_trends or {}
    slices = trends.get("slices") or {}
    high = slices.get("local_same_murcko_high_sim") or {}
    mid = slices.get("local_same_murcko_mid_sim") or {}
    explore = slices.get("explore_or_reseed") or {}
    return {
        "n_lineages_le_12_5": summary.get("n_lineages_le_12_5"),
        "n_lineages_le_13": summary.get("n_lineages_le_13"),
        "leader_dock_fraction": summary.get("leader_dock_fraction"),
        "n_elites_murcko": summary.get("n_elites_murcko") or summary.get("n_lineages"),
        "best_dock": summary.get("best_dock"),
        "high_sim_win_rate": high.get("win_rate"),
        "mid_sim_win_rate": mid.get("win_rate"),
        "explore_hit_rate": (
            (explore.get("n_explore_hit") / explore["n"])
            if explore.get("n")
            else None
        ),
    }


def _score_kpis(before: dict[str, Any], after: dict[str, Any]) -> str:
    """Compare key minimize/maximize KPIs → improved | flat | worse."""
    score = 0
    # More strong lineages is better.
    for key in ("n_lineages_le_12_5", "n_lineages_le_13", "n_elites_murcko"):
        a, b = before.get(key), after.get(key)
        if type(a) in (int, float) and type(b) in (int, float):
            if b > a:
                score += 1
            elif b < a:
                score -= 1
    # Lower best_dock / leader fraction is better (minimize).
    for key in ("best_dock", "leader_dock_fraction"):
        a, b = before.get(key), after.get(key)
        if type(a) in (int, float) and type(b) in (int, float):
            if b < a - 1e-9:
                score += 1
            elif b > a + 1e-9:
                score -= 1
    # Higher win rates better.
    for key in ("high_sim_win_rate", "mid_sim_win_rate", "explore_hit_rate"):
        a, b = before.get(key), after.get(key)
        if type(a) in (int, float) and type(b) in (int, float):
            if b > a + 0.02:
                score += 1
            elif b < a - 0.02:
                score -= 1
    if score > 0:
        return "improved"
    if score < 0:
        return "worse"
    return "flat"


def open_intervention(
    run_dir: Path,
    *,
    round_id: int,
    source: str,
    stance: str | None = None,
    rationale: str | None = None,
    kpis: dict[str, Any] | None = None,
    critique_excerpt: str | None = None,
) -> dict[str, Any]:
    """Append an open row; idempotent for the same round_id+source while still open."""
    for row in load_interventions(run_dir):
        if (
            row.get("status") == "open"
            and int(row.get("opened_round") or -1) == int(round_id)
            and row.get("source") == source
        ):
            return row
    row = {
        "status": "open",
        "opened_round": int(round_id),
        "closed_round": None,
        "source": source,
        "stance": stance,
        "rationale": (rationale or "")[:400] or None,
        "critique_excerpt": (critique_excerpt or "")[:600] or None,
        "kpis_at_open": kpis or {},
        "kpis_at_close": None,
        "outcome": None,
    }
    _append(run_dir, row)
    return row


def close_open_interventions(
    run_dir: Path,
    *,
    closed_round: int,
    kpis: dict[str, Any],
) -> list[dict[str, Any]]:
    """Close open rows opened *before* ``closed_round`` (stable across resume)."""
    rows = load_interventions(run_dir)
    if not rows:
        return []
    closed: list[dict[str, Any]] = []
    changed = False
    for row in rows:
        if row.get("status") != "open":
            continue
        opened = row.get("opened_round")
        # Leave same-round opens intact so resume does not rewrite the Critic packet.
        if type(opened) is not int or opened >= int(closed_round):
            continue
        outcome = _score_kpis(row.get("kpis_at_open") or {}, kpis)
        row["status"] = "closed"
        row["closed_round"] = int(closed_round)
        row["kpis_at_close"] = kpis
        row["outcome"] = outcome
        closed.append(row)
        changed = True
    if changed:
        path = _path(run_dir)
        with path.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps(row, sort_keys=True) + "\n")
    return closed


def closed_for_critic(
    run_dir: Path,
    *,
    limit: int = 6,
    through_round: int | None = None,
) -> list[dict[str, Any]]:
    """Return closed interventions available through the requested round."""
    closed = [
        row
        for row in load_interventions(run_dir)
        if row.get("status") == "closed"
        and (
            through_round is None
            or (
                type(row.get("closed_round")) is int
                and row["closed_round"] <= through_round
            )
        )
    ]
    return closed[-limit:]
