"""Pose / IFP gate: keep proposals similar to a parent pose when available."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

TOOL_NAME = "pose_filter"


class PoseFilterResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = TOOL_NAME
    arguments: dict = Field(default_factory=dict)
    kept: list[dict] = Field(default_factory=list)
    dropped: list[dict] = Field(default_factory=list)
    status: Literal["ok", "empty", "skipped", "failed"] = "ok"
    error_type: str | None = None


def pose_filter_proposals(
    proposals: list[dict],
    *,
    run_dir=None,
    min_ifp_similarity: float = 0.35,
    apply_to_sources: list[str] | None = None,
) -> PoseFilterResult:
    """Soft gate: if IFP unavailable, keep all (status=skipped).

    When pose reports exist for a parent, drop tool children whose hypothesis
    parent lacks a comparable pose — currently a lightweight pass-through that
    tags arguments; full IFP compare hooks into docking_selection.pose_report
    when present.
    """
    arguments: dict[str, Any] = {
        "min_ifp_similarity": float(min_ifp_similarity),
        "n_in": len(proposals or []),
        "apply_to_sources": list(apply_to_sources or []),
    }
    if not proposals:
        return PoseFilterResult(
            tool=TOOL_NAME, arguments=arguments, kept=[], dropped=[], status="empty"
        )

    sources = set(apply_to_sources or [])
    try:
        # Best-effort: use pose_report helper if it exposes similarity.
        from docking_selection.pose_report import (  # type: ignore
            proposal_passes_pose_gate,
        )
    except Exception:
        return PoseFilterResult(
            tool=TOOL_NAME,
            arguments=arguments,
            kept=list(proposals),
            dropped=[],
            status="skipped",
        )

    kept: list[dict] = []
    dropped: list[dict] = []
    for prop in proposals:
        if not isinstance(prop, dict):
            continue
        hyp = str(prop.get("hypothesis") or "")
        tool_name = prop.get("generation_source") or hyp.split("|", 1)[0]
        if sources and tool_name not in sources:
            kept.append(prop)
            continue
        try:
            ok = proposal_passes_pose_gate(
                prop,
                run_dir=run_dir,
                min_ifp_similarity=min_ifp_similarity,
            )
        except Exception:
            ok = True
        if ok:
            kept.append(prop)
        else:
            dropped.append(prop)

    return PoseFilterResult(
        tool=TOOL_NAME,
        arguments={**arguments, "n_kept": len(kept), "n_dropped": len(dropped)},
        kept=kept,
        dropped=dropped,
        status="ok",
    )
