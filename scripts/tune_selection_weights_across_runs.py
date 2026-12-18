#!/usr/bin/env python3
"""Retrospective potency/diversity/novelty weight tuning across past team runs.

Builds per-docked-molecule features, then grid-searches simplex weights on:
  - all docks pooled
  - dock-score regimes
  - search modes (local vs explore/diverse)
  - novelty terciles (more OOD-like vs near-reference)

Writes CSVs under scripts/outputs/.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy as np
import pandas as pd
from rdkit import DataStructs
from scipy import stats

from docking_selection.fingerprints import Fingerprinter, goodness, rank_normalize

ROOT = Path(__file__).resolve().parents[1]
RUNS = ROOT / "runs"
OUT = ROOT / "scripts" / "outputs"

HISTORY_DIV_MODES = {"diverse", "explore", "unknown"}
NOVELTY_MODES = {"diverse", "explore", "unknown"}
ESCAPE_MODES = {"diverse", "explore"}

# Prefer multi-round planner / ablation / escape runs.
RUN_GLOBS = (
    "team_f2_planner_critic_*",
    "team_f2_ablation_*",
    "team_f2_escape_chemistry*",
)


def _fp_or_none(smiles: str, fingerprinter):
    try:
        return fingerprinter.fingerprint(smiles)
    except Exception:
        return None


def discover_runs() -> list[Path]:
    found: list[Path] = []
    for pattern in RUN_GLOBS:
        found.extend(sorted(RUNS.glob(pattern)))
    # Dedupe, keep dirs with at least one ranking
    out = []
    seen = set()
    for path in found:
        if not path.is_dir() or path.name in seen:
            continue
        if any(path.glob("round_*/docking_ranking.csv")):
            out.append(path)
            seen.add(path.name)
    return out


def build_run_features(run_dir: Path, fingerprinter: Fingerprinter) -> pd.DataFrame:
    rows: list[dict] = []
    history_fps: list = []
    for round_dir in sorted(run_dir.glob("round_*")):
        if not round_dir.is_dir():
            continue
        rid = int(round_dir.name.split("_")[-1])
        ranking_path = round_dir / "docking_ranking.csv"
        analysis_path = round_dir / "docking_analysis.json"
        if not ranking_path.is_file():
            continue
        ranking = pd.read_csv(ranking_path)
        need = {"smiles", "score", "predicted_score"}
        if not need.issubset(ranking.columns):
            continue
        ranking = ranking.dropna(subset=list(need))
        if ranking.empty:
            continue

        ranked: dict = {}
        if analysis_path.is_file():
            analysis = json.loads(analysis_path.read_text(encoding="utf-8"))
            ranked = {
                r["candidate_id"]: r
                for r in (analysis.get("selection") or {}).get("ranked") or []
                if r.get("candidate_id")
            }

        local_fps = []
        local_ok = []
        for _, row in ranking.iterrows():
            f = _fp_or_none(str(row["smiles"]), fingerprinter)
            local_fps.append(f)
            local_ok.append(f is not None)

        g_preds = [goodness(float(x), "minimize") for x in ranking["predicted_score"]]
        pot = rank_normalize(g_preds)

        for i, (_, row) in enumerate(ranking.iterrows()):
            cid = row.get("candidate_id")
            meta = ranked.get(cid, {})
            mode = meta.get("mode") or row.get("mode") or "unknown"
            nov = meta.get("novelty")
            if nov is None:
                nov = 0.0 if mode not in NOVELTY_MODES else float("nan")

            div_loo = 0.0
            if local_ok[i]:
                others = [f for j, f in enumerate(local_fps) if j != i and local_ok[j]]
                if others:
                    div_loo = 1.0 - float(
                        max(DataStructs.BulkTanimotoSimilarity(local_fps[i], others))
                    )
                else:
                    div_loo = 1.0

            hist_sim = 0.0
            if mode in HISTORY_DIV_MODES and history_fps and local_ok[i]:
                hist_sim = float(
                    max(DataStructs.BulkTanimotoSimilarity(local_fps[i], history_fps))
                )
            div_hist = 1.0 - hist_sim if mode in HISTORY_DIV_MODES else div_loo

            rows.append(
                {
                    "run_id": run_dir.name,
                    "round_id": rid,
                    "candidate_id": cid,
                    "smiles": row["smiles"],
                    "mode": mode,
                    "dock": float(row["score"]),
                    "predicted": float(row["predicted_score"]),
                    "g_dock": goodness(float(row["score"]), "minimize"),
                    "potency": float(pot[i]),
                    "novelty": float(nov) if nov == nov else 0.0,
                    "diversity_loo": float(div_loo),
                    "diversity_hist": float(div_hist),
                }
            )

        for f, ok in zip(local_fps, local_ok):
            if ok:
                history_fps.append(f)

    return pd.DataFrame(rows)


def utility_frame(frame, wp, wd, wn, diversity_col="diversity_loo"):
    denom = wp + wd + wn
    return (
        wp * frame["potency"] + wd * frame[diversity_col] + wn * frame["novelty"]
    ) / denom


def score_weights(
    frame: pd.DataFrame,
    wp: float,
    wd: float,
    wn: float,
    *,
    diversity_col: str = "diversity_loo",
    min_round_n: int = 5,
    group_keys: tuple[str, ...] = ("run_id", "round_id"),
) -> dict:
    if frame.empty or len(frame) < 8:
        return {
            "w_potency": wp,
            "w_diversity": wd,
            "w_novelty": wn,
            "mean_group_spearman": float("nan"),
            "n_groups": 0,
            "pooled_spearman": float("nan"),
            "top_k_recall": float("nan"),
            "n": len(frame),
        }

    group_rhos = []
    for _, grp in frame.groupby(list(group_keys), sort=False):
        if len(grp) < min_round_n:
            continue
        u = utility_frame(grp, wp, wd, wn, diversity_col)
        rho = stats.spearmanr(u, grp["g_dock"]).statistic
        if rho == rho:
            group_rhos.append(float(rho))

    u_all = utility_frame(frame, wp, wd, wn, diversity_col)
    pooled = stats.spearmanr(u_all, frame["g_dock"]).statistic
    k = max(10, len(frame) // 10)
    true_top = set(frame.nlargest(k, "g_dock").index)
    pred_top = set(u_all.nlargest(k).index)
    return {
        "w_potency": wp,
        "w_diversity": wd,
        "w_novelty": wn,
        "mean_group_spearman": float(np.mean(group_rhos)) if group_rhos else float("nan"),
        "n_groups": len(group_rhos),
        "pooled_spearman": float(pooled) if pooled == pooled else float("nan"),
        "top_k_recall": len(true_top & pred_top) / k,
        "n": len(frame),
    }


def grid_search(frame: pd.DataFrame, step: float = 0.1, diversity_col: str = "diversity_loo") -> pd.DataFrame:
    vals = np.round(np.arange(0.0, 1.0 + 1e-9, step), 10)
    records = []
    for wp in vals:
        for wd in vals:
            wn = 1.0 - wp - wd
            if wn < -1e-9 or wn > 1.0 + 1e-9:
                continue
            wn = float(max(0.0, round(wn, 10)))
            if abs(wp + wd + wn - 1.0) > 1e-6 or wp + wd <= 0:
                continue
            records.append(score_weights(frame, wp, wd, wn, diversity_col=diversity_col))
    return (
        pd.DataFrame(records)
        .sort_values(
            ["mean_group_spearman", "pooled_spearman", "top_k_recall"],
            ascending=False,
        )
        .reset_index(drop=True)
    )


def best_row(grid: pd.DataFrame) -> dict:
    if grid.empty:
        return {}
    return grid.iloc[0].to_dict()


def stratum_report(name: str, frame: pd.DataFrame, step: float = 0.1) -> dict:
    grid = grid_search(frame, step=step)
    best = best_row(grid)
    baselines = {
        "escape_0.45_0.40_0.15": score_weights(frame, 0.45, 0.40, 0.15),
        "default_0.60_0.25_0.15": score_weights(frame, 0.60, 0.25, 0.15),
        "potency_only": score_weights(frame, 1.0, 0.0, 0.0),
        "low_pot_0.20_0.50_0.30": score_weights(frame, 0.20, 0.50, 0.30),
    }
    # Single-feature pooled correlations
    singles = {}
    if len(frame) >= 8:
        for col in ("potency", "diversity_loo", "novelty"):
            singles[f"rho_{col}"] = float(stats.spearmanr(frame[col], frame["g_dock"]).statistic)
        singles["rho_predicted"] = float(
            stats.spearmanr(-frame["predicted"], frame["g_dock"]).statistic
        )
    return {
        "stratum": name,
        "n": len(frame),
        "n_runs": int(frame["run_id"].nunique()) if len(frame) else 0,
        "best_w_potency": best.get("w_potency"),
        "best_w_diversity": best.get("w_diversity"),
        "best_w_novelty": best.get("w_novelty"),
        "best_mean_group_spearman": best.get("mean_group_spearman"),
        "best_pooled_spearman": best.get("pooled_spearman"),
        "best_top_k_recall": best.get("top_k_recall"),
        "escape_mean_rho": baselines["escape_0.45_0.40_0.15"]["mean_group_spearman"],
        "default_mean_rho": baselines["default_0.60_0.25_0.15"]["mean_group_spearman"],
        "potency_only_mean_rho": baselines["potency_only"]["mean_group_spearman"],
        "low_pot_mean_rho": baselines["low_pot_0.20_0.50_0.30"]["mean_group_spearman"],
        **singles,
        "_grid": grid,
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--step", type=float, default=0.1)
    parser.add_argument("--max-runs", type=int, default=0, help="0 = all discovered runs")
    args = parser.parse_args()

    OUT.mkdir(parents=True, exist_ok=True)
    run_dirs = discover_runs()
    if args.max_runs > 0:
        run_dirs = run_dirs[: args.max_runs]
    print(f"Discovered {len(run_dirs)} runs")

    fp = Fingerprinter()
    frames = []
    for i, run_dir in enumerate(run_dirs, 1):
        print(f"[{i}/{len(run_dirs)}] features: {run_dir.name}")
        frame = build_run_features(run_dir, fp)
        print(f"  -> {len(frame)} docked rows")
        if len(frame):
            frames.append(frame)

    feat = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    feat_path = OUT / "weight_tune_all_runs_features.csv"
    feat.to_csv(feat_path, index=False)
    print(f"Wrote {feat_path} ({len(feat)} rows)")

    if feat.empty:
        raise SystemExit("No features built")

    # Novelty terciles on escape-ish modes (where novelty is meaningful)
    escape_like = feat[feat["mode"].isin(ESCAPE_MODES)].copy()
    if len(escape_like):
        escape_like["novelty_tercile"] = pd.qcut(
            escape_like["novelty"],
            q=3,
            labels=["low_nov", "mid_nov", "high_nov"],
            duplicates="drop",
        )

    strata: list[tuple[str, pd.DataFrame]] = [
        ("all", feat),
        ("mode_local", feat[feat["mode"] == "local"]),
        ("mode_explore_diverse", feat[feat["mode"].isin(ESCAPE_MODES)]),
        ("dock_gt_-11", feat[feat["dock"] > -11.0]),
        ("dock_-12.5_to_-11", feat[(feat["dock"] <= -11.0) & (feat["dock"] > -12.5)]),
        ("dock_le_-12.5", feat[feat["dock"] <= -12.5]),
        ("dock_le_-13.0", feat[feat["dock"] <= -13.0]),
        ("pred_ceiling_pred_gt_-11.2", feat[feat["predicted"] > -11.2]),
        ("pred_near_ceiling_pred_le_-11.2", feat[feat["predicted"] <= -11.2]),
    ]
    if len(escape_like):
        for label in escape_like["novelty_tercile"].dropna().unique():
            strata.append(
                (
                    f"explore_diverse_{label}",
                    escape_like[escape_like["novelty_tercile"] == label],
                )
            )

    # Per-run best weights (coarse)
    per_run_rows = []
    for run_id, grp in feat.groupby("run_id"):
        if len(grp) < 40:
            continue
        rep = stratum_report(str(run_id), grp, step=args.step)
        per_run_rows.append({k: v for k, v in rep.items() if not k.startswith("_")})
    per_run = pd.DataFrame(per_run_rows).sort_values("n", ascending=False)
    per_run_path = OUT / "weight_tune_per_run_best.csv"
    per_run.to_csv(per_run_path, index=False)
    print(f"Wrote {per_run_path}")

    summary_rows = []
    for name, frame in strata:
        frame = frame.copy()
        print(f"Stratum {name}: n={len(frame)}")
        if len(frame) < 20:
            print("  skip (too small)")
            continue
        rep = stratum_report(name, frame, step=args.step)
        summary_rows.append({k: v for k, v in rep.items() if not k.startswith("_")})
        grid = rep["_grid"]
        grid.to_csv(OUT / f"weight_tune_stratum_{name}_grid.csv", index=False)

    summary = pd.DataFrame(summary_rows)
    summary_path = OUT / "weight_tune_strata_summary.csv"
    summary.to_csv(summary_path, index=False)
    print(f"Wrote {summary_path}")
    print("\n=== STRATA SUMMARY ===")
    cols = [
        "stratum",
        "n",
        "best_w_potency",
        "best_w_diversity",
        "best_w_novelty",
        "best_mean_group_spearman",
        "escape_mean_rho",
        "potency_only_mean_rho",
        "rho_predicted",
        "rho_diversity_loo",
    ]
    show = [c for c in cols if c in summary.columns]
    print(summary[show].to_string(index=False))


if __name__ == "__main__":
    main()
