"""Scaffold-hop retrieve: distant DOCKSTRING parents vs leader Murcko."""

from __future__ import annotations

from collections import Counter
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field

TOOL_NAME = "scaffold_hop_retrieve"


class ScaffoldHopChild(BaseModel):
    model_config = ConfigDict(extra="forbid")

    smiles: str
    seed_id: str | None = None
    dock: float | None = None
    scaffold: str | None = None
    source: str = TOOL_NAME


class ScaffoldHopPicks(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str = TOOL_NAME
    arguments: dict = Field(default_factory=dict)
    children: list[ScaffoldHopChild] = Field(default_factory=list)
    parents: list[ScaffoldHopChild] = Field(default_factory=list)
    status: Literal["ok", "empty", "failed"] = "ok"
    error_type: str | None = None


def scaffold_hop_retrieve(
    *,
    run_dir,
    dataset_path: str | None = None,
    target: str = "F2",
    leader_smiles: list[str] | None = None,
    exclude_smiles: list[str] | None = None,
    n_children: int = 8,
    max_similarity: float = 0.30,
    round_index: int = 0,
    basin_index_path: str | None = None,
    cluster_split_path: str | None = None,
    rejection_reason: Callable[[str], str | None] | None = None,
) -> ScaffoldHopPicks:
    """Reuse basin-reseed machinery with a stricter similarity ceiling."""
    arguments: dict[str, Any] = {
        "n_children": int(n_children),
        "max_similarity": float(max_similarity),
        "n_leaders": len(leader_smiles or []),
    }
    empty = ScaffoldHopPicks(
        tool=TOOL_NAME, arguments=arguments, children=[], status="empty"
    )
    if n_children < 1:
        return empty
    try:
        from strategy_planner.tools import default_plateau_shortlist_size
        from workflow_controller.plateau_reseed import build_plateau_reseed_picks
    except Exception as exc:
        return ScaffoldHopPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )

    try:
        picks = build_plateau_reseed_picks(
            run_dir=run_dir,
            dataset_path=dataset_path,
            target=target,
            elite_smiles=list(leader_smiles or []),
            exclude_smiles=list(exclude_smiles or []),
            round_index=int(round_index),
            n_candidates=max(int(n_children) * (4 if rejection_reason else 1), default_plateau_shortlist_size()),
            max_similarity=float(max_similarity),
            basin_index_path=basin_index_path,
            cluster_split_path=cluster_split_path,
            one_per_cluster=True,
            backtrack_enabled=True,
            backtrack_prefer=True,
            backtrack_max_similarity=float(max_similarity),
            backtrack_max_fraction=0.85,
        )
    except Exception as exc:
        return ScaffoldHopPicks(
            tool=TOOL_NAME,
            arguments=arguments,
            children=[],
            status="failed",
            error_type=type(exc).__name__,
        )

    children: list[ScaffoldHopChild] = []
    parents: list[ScaffoldHopChild] = []
    rejected = Counter()
    parent_scaffolds = set()
    shortlist = picks.all_picks()
    for pick in shortlist:
        reason = rejection_reason(pick.smiles) if rejection_reason else None
        child = ScaffoldHopChild(
            smiles=pick.smiles, seed_id=pick.seed_id, dock=pick.dock, scaffold=pick.scaffold,
        )
        if reason:
            rejected[reason] += 1
        elif len(children) < n_children:
            children.append(child)
        if rejection_reason and reason in (None, "reference_member") and len(parents) < n_children:
            key = pick.scaffold or pick.smiles
            if key not in parent_scaffolds:
                parents.append(child)
                parent_scaffolds.add(key)
        if rejection_reason is None and len(children) == n_children:
            break
    arguments.update(retrieved=len(shortlist), rejected=dict(rejected), parent_candidates=len(parents))
    status: Literal["ok", "empty"] = "ok" if children or parents else "empty"
    return ScaffoldHopPicks(
        tool=TOOL_NAME, arguments=arguments, children=children, parents=parents, status=status
    )
