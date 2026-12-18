"""Deterministic repairs so meta auto_patches pass load_config hard constraints."""

from __future__ import annotations

from typing import Any


def _clamp_int(value: Any, lo: int, hi: int) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return max(lo, min(hi, value))


def _clamp_float(value: Any, lo: float, hi: float) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(lo, min(hi, float(value)))


def repair_config_constraints(config: dict[str, Any]) -> list[str]:
    """Mutate ``config`` so known load_config constraints hold.

    Returns human-readable descriptions of fixes applied. Safe to call after
    ``apply_auto_patch`` + path rebasing, before ``load_config``.
    """
    fixes: list[str] = []

    round_block = config.get("round")
    if not isinstance(round_block, dict):
        return fixes
    max_prop = round_block.get("max_proposals", 64)
    if type(max_prop) is not int or max_prop < 1:
        max_prop = 64

    planner = config.get("planner")
    if isinstance(planner, dict):
        if "n_workers" in planner:
            clamped = _clamp_int(planner["n_workers"], 1, 32)
            if clamped is not None and clamped != planner["n_workers"]:
                fixes.append(f"clamped planner.n_workers {planner['n_workers']} → {clamped}")
                planner["n_workers"] = clamped
        if "n_per_worker" in planner:
            clamped = _clamp_int(planner["n_per_worker"], 1, 10)
            if clamped is not None and clamped != planner["n_per_worker"]:
                fixes.append(
                    f"clamped planner.n_per_worker {planner['n_per_worker']} → {clamped}"
                )
                planner["n_per_worker"] = clamped

        n_w = int(planner.get("n_workers", 10))
        n_pw = int(planner.get("n_per_worker", 5))
        if type(planner.get("n_workers", 10)) is int and type(planner.get("n_per_worker", 5)) is int:
            if n_w * n_pw > max_prop:
                old_w, old_pw = n_w, n_pw
                # Prefer keeping worker count; shrink per-worker until product fits.
                n_pw = max(1, max_prop // max(1, n_w))
                if n_w * n_pw > max_prop:
                    n_w = max(1, max_prop // max(1, n_pw))
                while n_w * n_pw > max_prop and n_pw > 1:
                    n_pw -= 1
                while n_w * n_pw > max_prop and n_w > 1:
                    n_w -= 1
                planner["n_workers"] = n_w
                planner["n_per_worker"] = n_pw
                fixes.append(
                    f"clamped planner.n_workers*{old_w} n_per_worker*{old_pw} → "
                    f"{n_w}*{n_pw} to fit round.max_proposals={max_prop}"
                )

        # Only clamp unit-interval knobs here. soft_threshold / score cutoffs are
        # free-range docking energies and must not be forced into [0, 1].
        for key, lo, hi in (
            ("max_tool_fraction", 1e-9, 1.0),
            ("plateau_reseed_max_similarity", 0.0, 1.0),
            ("niche_max_similarity_to_leader", 1e-9, 1.0),
            ("backtrack_max_fraction", 0.0, 1.0),
            ("backtrack_max_similarity", 0.0, 1.0),
        ):
            if key not in planner:
                continue
            clamped = _clamp_float(planner[key], lo, hi)
            if clamped is not None and clamped != float(planner[key]):
                fixes.append(f"clamped planner.{key} {planner[key]} → {clamped}")
                planner[key] = clamped

    analysis = config.get("analysis")
    if isinstance(analysis, dict):
        if "niche_similarity" in analysis:
            clamped = _clamp_float(analysis["niche_similarity"], 1e-9, 1.0)
            if clamped is not None and clamped != float(analysis["niche_similarity"]):
                fixes.append(
                    f"clamped analysis.niche_similarity "
                    f"{analysis['niche_similarity']} → {clamped}"
                )
                analysis["niche_similarity"] = clamped
        if "elite_size" in analysis:
            clamped = _clamp_int(analysis["elite_size"], 1, 10_000)
            if clamped is not None and clamped != analysis["elite_size"]:
                fixes.append(f"clamped analysis.elite_size {analysis['elite_size']} → {clamped}")
                analysis["elite_size"] = clamped

    selection = config.get("selection")
    if isinstance(selection, dict) and "max_similarity" in selection:
        clamped = _clamp_float(selection["max_similarity"], 0.0, 1.0)
        if clamped is not None and clamped != float(selection["max_similarity"]):
            fixes.append(
                f"clamped selection.max_similarity {selection['max_similarity']} → {clamped}"
            )
            selection["max_similarity"] = clamped

    return fixes
