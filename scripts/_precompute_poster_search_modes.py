#!/usr/bin/env python3
"""Aggregate search-mode / allocation stats from saved docking_analysis.json files."""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "scripts" / "outputs" / "poster_findings"
OUT.mkdir(parents=True, exist_ok=True)

# Representative long QED-pen campaigns with different allocation philosophies.
RUNS = {
    "ablation_explore_heavy": "runs/team_f2_qed_pen_ablation_fresh_v1_e7203a40e731",
    "dock16_main": "runs/team_f2_qed_pen_v3g_dock16_7d49e6542b67",
    "v3h2_main": "runs/team_f2_qed_pen_v3h2_8745f61aeaa9",
    "ablation_no_molopt": "runs/team_f2_qed_pen_v3h2_ablation_nomolopt_84952d52df8a",
}


def _round_num(name: str) -> int:
    # round_001 -> 1
    return int(name.split("_")[-1])


def summarize_run(run_rel: str) -> dict | None:
    run = ROOT / run_rel
    if not run.is_dir():
        return None
    rows = []
    for rr in sorted(run.glob("round_*")):
        path = rr / "docking_analysis.json"
        if not path.is_file():
            continue
        d = json.loads(path.read_text(encoding="utf-8"))
        sel = d.get("selection") or {}
        cfg = sel.get("config") or {}
        alloc = cfg.get("mode_allocation") or {}
        per_mode = d.get("per_mode") or {}
        sim = ((d.get("similarity") or {}).get("nearest_seed_similarity") or {}).get("by_mode") or {}
        parent_sim = ((d.get("similarity") or {}).get("parent_similarity") or {}).get("by_mode") or {}
        div = ((d.get("diversity") or {}).get("docked_this_round") or {})
        nov = ((d.get("novelty") or {}).get("docked_this_round") or {})
        nov_pred = ((d.get("novelty") or {}).get("predicted_population") or {})
        div_pred = ((d.get("diversity") or {}).get("predicted_population") or {})

        mode_row = {}
        for mode, stats in per_mode.items():
            if not isinstance(stats, dict):
                continue
            mode_row[mode] = {
                "n_proposed": stats.get("n_proposed"),
                "n_selected": stats.get("n_selected"),
                "n_docked_ok": stats.get("n_docked_ok"),
                "best_score": stats.get("best_score"),
                "median_score": stats.get("median_score"),
                "mean_parent_improvement": stats.get("mean_parent_improvement"),
                "n_promoted_elite": stats.get("n_promoted_elite"),
                "success_rate_of_docked": stats.get("success_rate_of_docked"),
                "nn_seed_mean": (sim.get(mode) or {}).get("mean"),
                "parent_sim_mean": (parent_sim.get(mode) or {}).get("mean"),
            }

        rows.append(
            {
                "round": _round_num(rr.name),
                "allocation": {
                    "local": alloc.get("local"),
                    "diverse": alloc.get("diverse"),
                    "explore": alloc.get("explore"),
                },
                "weights": {
                    "potency": cfg.get("w_potency"),
                    "diversity": cfg.get("w_diversity"),
                    "novelty": cfg.get("w_novelty"),
                },
                "escape_budget_active": sel.get("escape_budget_active"),
                "escape_reason": sel.get("escape_reason"),
                "force_escape_rounds_remaining": sel.get("force_escape_rounds_remaining"),
                "escape_mode_allocation": sel.get("escape_mode_allocation"),
                "diversity_docked": {
                    "internal_diversity": div.get("internal_diversity"),
                    "n_scaffolds": div.get("n_scaffolds"),
                    "n_generic_scaffolds": div.get("n_generic_scaffolds"),
                    "mean_nn_similarity": div.get("mean_nearest_neighbor_similarity"),
                },
                "diversity_predicted": {
                    "internal_diversity": div_pred.get("internal_diversity"),
                    "n_scaffolds": div_pred.get("n_scaffolds"),
                    "n_generic_scaffolds": div_pred.get("n_generic_scaffolds"),
                },
                "novelty_docked": {
                    "mean_novelty": nov.get("mean_novelty"),
                    "fraction_novel_exact": nov.get("fraction_novel_exact"),
                    "reference_size": nov.get("reference_size"),
                },
                "novelty_predicted": {
                    "mean_novelty": nov_pred.get("mean_novelty"),
                    "fraction_novel_exact": nov_pred.get("fraction_novel_exact"),
                },
                "modes": mode_row,
            }
        )

    if not rows:
        return None
    rows.sort(key=lambda r: r["round"])
    return {"run_id": run.name, "path": run_rel, "n_rounds": len(rows), "rounds": rows}


def config_allocation_snapshot() -> dict:
    cfgs = {
        "main_qed_pen": "configs/team-planner-critic-f2-qed-pen.json",
        "ablation_fresh": "configs/team-planner-critic-f2-qed-pen-ablation-fresh.json",
        "ablation_no_molopt": "configs/team-planner-critic-f2-qed-pen-ablation-no-molopt.json",
        "dock16": "configs/team-planner-critic-f2-qed-pen-dock16.json",
    }
    out = {}
    for name, rel in cfgs.items():
        path = ROOT / rel
        if not path.exists():
            continue
        d = json.loads(path.read_text(encoding="utf-8"))
        sel = d.get("selection") or {}
        pl = d.get("planner") or {}
        out[name] = {
            "mode_allocation": sel.get("mode_allocation"),
            "escape_mode_allocation": sel.get("escape_mode_allocation")
            or pl.get("escape_mode_allocation"),
            "escape_budget_enabled": sel.get("escape_budget_enabled")
            if "escape_budget_enabled" in sel
            else pl.get("escape_budget_enabled"),
            "weights": sel.get("weights"),
            "path": rel,
        }
    return out


def main() -> None:
    runs = {}
    for label, rel in RUNS.items():
        summary = summarize_run(rel)
        if summary is None:
            print("missing", label, rel)
            continue
        runs[label] = summary
        print(f"{label}: {summary['n_rounds']} rounds from {rel}")

    payload = {
        "runs": runs,
        "config_allocations": config_allocation_snapshot(),
    }
    path = OUT / "search_mode_stats.json"
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print("wrote", path)


if __name__ == "__main__":
    main()
