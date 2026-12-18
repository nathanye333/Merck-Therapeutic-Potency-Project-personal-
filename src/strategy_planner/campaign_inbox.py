"""Async campaign-agent inbox: side-car patches for the strategist (non-blocking).

The campaign agent writes ``<run_dir>/campaign_inbox.json`` while ``run_rounds``
continues. At planning time we merge allowlisted fields into the StrategyDecision
and optionally inject elites into the PlannerRequest.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from strategy_planner.schemas import EliteMolecule, PlannerRequest
from strategy_planner.strategist import (
    KnobDeltas,
    StrategyDecision,
    clamp_knob_deltas,
)

INBOX_NAME = "campaign_inbox.json"
INBOX_SCHEMA_VERSION = 1

StanceOverride = Literal["diversify", "exploit_lineage", "balanced"]


class CampaignInjectElite(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str = Field(min_length=1)
    dock: float | None = None
    seed_id: str | None = None
    scaffold_id: str | None = None
    note: str | None = None


class CampaignInbox(BaseModel):
    """Allowlisted patches from the async campaign agent."""

    model_config = ConfigDict(extra="ignore")

    schema_version: int = INBOX_SCHEMA_VERSION
    updated_at: str | None = None
    agent_cycle: int | None = None
    status: Literal["running", "hit", "wall", "idle"] = "running"
    rationale: str = ""
    stance: StanceOverride | None = None
    focus_lineage_ids: list[str] = Field(default_factory=list)
    avoid_lineage_ids: list[str] = Field(default_factory=list)
    knob_deltas: KnobDeltas | None = None
    campaign_mode_enabled: bool | None = None
    inject_elites: list[CampaignInjectElite] = Field(default_factory=list)
    hit_smiles: list[str] = Field(default_factory=list)
    gauges: dict[str, Any] = Field(default_factory=dict)
    # Meta/campaign-agent force: activate scaffold-escape dock budget for N rounds.
    force_escape_budget: bool | None = None
    force_escape_rounds: int | None = Field(default=None, ge=0)


def inbox_path(run_dir: Path | str) -> Path:
    return Path(run_dir) / INBOX_NAME


def load_campaign_inbox(run_dir: Path | str | None) -> CampaignInbox | None:
    if run_dir is None:
        return None
    path = inbox_path(run_dir)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    try:
        return CampaignInbox.model_validate(raw)
    except Exception:
        return None


def write_campaign_inbox(run_dir: Path | str, inbox: CampaignInbox | dict) -> Path:
    path = inbox_path(run_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        inbox.model_dump(mode="json")
        if isinstance(inbox, CampaignInbox)
        else dict(inbox)
    )
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def merge_inbox_into_decision(
    decision: StrategyDecision,
    inbox: CampaignInbox | None,
) -> StrategyDecision:
    """Merge inbox stance/avoid/focus/knobs into a strategist decision."""
    if inbox is None or inbox.status == "idle":
        return decision
    updates: dict[str, Any] = {}
    notes: list[str] = []

    if inbox.stance is not None:
        updates["stance"] = inbox.stance
        notes.append(f"inbox stance={inbox.stance}")

    if inbox.avoid_lineage_ids:
        avoid = list(dict.fromkeys(
            list(decision.avoid_lineage_ids) + list(inbox.avoid_lineage_ids)
        ))
        updates["avoid_lineage_ids"] = avoid[:8]
        notes.append(f"inbox avoid+={len(inbox.avoid_lineage_ids)}")

    if inbox.focus_lineage_ids:
        # Inbox focus replaces when stance is exploit; else append.
        if inbox.stance == "exploit_lineage":
            updates["focus_lineage_ids"] = list(inbox.focus_lineage_ids)[:3]
        else:
            focus = list(dict.fromkeys(
                list(inbox.focus_lineage_ids) + list(decision.focus_lineage_ids)
            ))
            updates["focus_lineage_ids"] = [
                f for f in focus if f not in set(updates.get("avoid_lineage_ids")
                                                 or decision.avoid_lineage_ids)
            ][:3]
        notes.append("inbox focus")

    if inbox.knob_deltas is not None:
        base = decision.knob_deltas.model_dump(exclude_none=True) if decision.knob_deltas else {}
        patch = inbox.knob_deltas.model_dump(exclude_none=True)
        merged = clamp_knob_deltas(KnobDeltas.model_validate({**base, **patch}))
        updates["knob_deltas"] = merged
        notes.append("inbox knobs")

    if not updates and not inbox.rationale:
        return decision

    rationale = decision.rationale or ""
    scrap = inbox.rationale.strip() if inbox.rationale else ""
    extra = "; ".join(notes)
    bits = [b for b in (rationale, scrap, f"[{extra}]" if extra else "") if b]
    updates["rationale"] = " ".join(bits)
    updates["source"] = (
        f"{decision.source}+campaign_inbox"
        if decision.source and "campaign_inbox" not in decision.source
        else "campaign_inbox"
    )
    return decision.model_copy(update=updates)


def inbox_force_escape_rounds(inbox: CampaignInbox | None) -> int:
    """Rounds of forced escape budget requested by the campaign inbox."""
    if inbox is None or inbox.status == "idle":
        return 0
    if inbox.force_escape_rounds is not None:
        return max(0, int(inbox.force_escape_rounds))
    if inbox.force_escape_budget:
        return 5
    return 0


def apply_inbox_to_request(
    request: PlannerRequest,
    inbox: CampaignInbox | None,
) -> PlannerRequest:
    """Inject elites + optional campaign_mode_enabled from inbox."""
    if inbox is None or inbox.status == "idle":
        return request
    updates: dict[str, Any] = {}
    if inbox.campaign_mode_enabled is not None:
        updates["campaign_mode_enabled"] = bool(inbox.campaign_mode_enabled)
    if inbox_force_escape_rounds(inbox) > 0:
        updates["force_escape_budget"] = True

    if inbox.inject_elites:
        existing = {e.smiles for e in (request.elite_pool or [])}
        extras: list[EliteMolecule] = []
        for i, row in enumerate(inbox.inject_elites):
            if row.smiles in existing:
                continue
            extras.append(
                EliteMolecule(
                    seed_id=row.seed_id or f"campaign_hit_{i+1}",
                    smiles=row.smiles,
                    dock=row.dock,
                    scaffold_id=row.scaffold_id,
                    short_label=row.note or "campaign_agent",
                )
            )
            existing.add(row.smiles)
        if extras:
            updates["elite_pool"] = list(request.elite_pool or []) + extras
            # Also expose via backtrack so niche/diversify can parent off them.
            updates["backtrack_pool"] = list(request.backtrack_pool or []) + extras

    if not updates:
        return request
    return request.model_copy(update=updates)
