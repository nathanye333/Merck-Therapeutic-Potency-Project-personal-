#!/usr/bin/env python3
"""Retrospective epsilon-greedy on past runs: did selection skip strong dockers?

For each round, builds the eligible/predicted pool, finds molecules not selected,
looks up their true dock score if they were docked later (same or sibling runs),
and simulates replacing the bottom floor(ε·k) selected slots with random/far
skipped candidates (Monte Carlo).

Example:
  python scripts/retro_epsilon_greedy_selection.py \\
    --runs runs/team_f2_beat_vina_hard_44b95aee49b7 \\
           runs/team_f2_beat_vina_hard_11554d4b8b6c \\
    --epsilon 0.25 --trials 200
"""

from __future__ import annotations

import argparse
import json
import random
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from statistics import mean, median

from rdkit import Chem, DataStructs
from rdkit.Chem import AllChem
from rdkit.Chem.Scaffolds import MurckoScaffold

_ROOT = Path(__file__).resolve().parents[1]


@dataclass
class Cand:
    round_id: int
    candidate_id: str
    smiles: str
    pred: float | None
    selected: bool
    dock: float | None  # dock in THIS round (if any)
    mode: str | None
    murcko: str | None
    fp: object | None


def _murcko(smi: str) -> str | None:
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return None
    try:
        return Chem.MolToSmiles(MurckoScaffold.GetScaffoldForMol(mol))
    except Exception:
        return None


def _fp(smi: str):
    mol = Chem.MolFromSmiles(smi)
    if mol is None:
        return None
    return AllChem.GetMorganFingerprintAsBitVect(mol, 2, nBits=2048)


def load_dock_index(
    run_dirs: list[Path], extra_jsonl: list[Path] | None = None
) -> dict[str, float]:
    """Best (most negative) completed dock score by canonical SMILES."""
    best: dict[str, float] = {}
    for run in run_dirs:
        db = run / "state.sqlite"
        if not db.is_file():
            continue
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        for status, payload in con.execute("select status, payload from attempts"):
            if status != "completed" or not payload:
                continue
            data = json.loads(payload)
            smi = data.get("canonical_smiles")
            score = (data.get("measurement") or {}).get("score")
            if not smi or score is None:
                continue
            score = float(score)
            prev = best.get(smi)
            if prev is None or score < prev:
                best[smi] = score
        con.close()
    for path in extra_jsonl or []:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            data = json.loads(line)
            smi = data.get("smiles")
            score = data.get("score")
            if not smi or score is None:
                continue
            score = float(score)
            prev = best.get(smi)
            if prev is None or score < prev:
                best[smi] = score
    return best


def load_round_candidates(run: Path) -> list[Cand]:
    out: list[Cand] = []
    for path in sorted(run.glob("round_*/candidates.json")):
        rid = int(path.parent.name.split("_")[1])
        rows = json.loads(path.read_text(encoding="utf-8"))
        for row in rows:
            if not row.get("eligible"):
                continue
            pred_raw = row.get("prediction")
            if pred_raw is None:
                continue
            if isinstance(pred_raw, dict):
                pred_val = pred_raw.get("score", pred_raw.get("prediction"))
            else:
                pred_val = pred_raw
            if pred_val is None:
                continue
            smi = row.get("canonical_smiles") or ""
            dock = None
            docking = row.get("docking")
            if isinstance(docking, dict):
                meas = docking.get("measurement") or docking
                if isinstance(meas, dict) and meas.get("score") is not None:
                    dock = float(meas["score"])
                elif docking.get("score") is not None:
                    dock = float(docking["score"])
            prop = row.get("proposal") or {}
            mode = prop.get("mode") if isinstance(prop, dict) else None
            out.append(
                Cand(
                    round_id=rid,
                    candidate_id=row.get("candidate_id") or "",
                    smiles=smi,
                    pred=float(pred_val),
                    selected=bool(row.get("selected")),
                    dock=dock,
                    mode=mode,
                    murcko=_murcko(smi),
                    fp=_fp(smi),
                )
            )
    return out


def max_sim_to(fp, fps) -> float:
    if fp is None or not fps:
        return 0.0
    return float(max(DataStructs.BulkTanimotoSimilarity(fp, fps)))


def simulate_round(
    selected: list[Cand],
    skipped: list[Cand],
    dock_by_smi: dict[str, float],
    *,
    epsilon: float,
    rng: random.Random,
    strategy: str,
) -> dict:
    """Replace floor(ε·|selected|) selected slots with picks from skipped that have known docks.

    Only counts counterfactual when the epsilon pick has a known dock score (otherwise
    we cannot score the miss). Returns None-like zeros if not enough known docks in skip pool.
    """
    k = len(selected)
    if k == 0 or not skipped:
        return {"n_eps": 0, "n_scored": 0, "beats_replaced": 0, "le_12": 0, "le_13": 0, "best": None}

    n_eps = max(1, int(epsilon * k)) if epsilon > 0 else 0
    if n_eps == 0:
        return {"n_eps": 0, "n_scored": 0, "beats_replaced": 0, "le_12": 0, "le_13": 0, "best": None}

    # Known-dock skipped pool (docked later / elsewhere).
    known = []
    for c in skipped:
        score = dock_by_smi.get(c.smiles)
        if score is not None:
            known.append((c, score))
    if len(known) < n_eps:
        # Not enough labeled skips this round for a fair ε draw.
        return {
            "n_eps": n_eps,
            "n_scored": 0,
            "beats_replaced": 0,
            "le_12": 0,
            "le_13": 0,
            "best": None,
            "known_skip": len(known),
        }

    sel_fps = [c.fp for c in selected if c.fp is not None]
    if strategy == "random":
        picks = rng.sample(known, n_eps)
    elif strategy == "far":
        # Prefer skipped mols farthest from selected set.
        ranked = sorted(known, key=lambda cs: max_sim_to(cs[0].fp, sel_fps))
        # Soft: sample from farthest half.
        half = ranked[: max(n_eps, len(ranked) // 2)]
        picks = rng.sample(half, n_eps) if len(half) >= n_eps else ranked[:n_eps]
    elif strategy == "oracle_best":
        # Upper bound: always take the best-known skipped docks.
        picks = sorted(known, key=lambda cs: cs[1])[:n_eps]
    else:
        raise ValueError(strategy)

    # Replace worst selected (by actual dock if known else by pred — higher/worse).
    def sel_key(c: Cand) -> float:
        if c.dock is not None:
            return -c.dock  # worse (less negative) sorts first when we take bottom
        # no dock: use -pred so weak pred replaced first
        return -(c.pred or 0.0)

    # Bottom n_eps by docking quality among selected that have dock scores.
    sel_scored = [(c, c.dock if c.dock is not None else dock_by_smi.get(c.smiles)) for c in selected]
    sel_scored = [(c, s) for c, s in sel_scored if s is not None]
    if len(sel_scored) < n_eps:
        return {
            "n_eps": n_eps,
            "n_scored": 0,
            "beats_replaced": 0,
            "le_12": 0,
            "le_13": 0,
            "best": None,
            "known_skip": len(known),
        }
    # Worst = largest score (closest to 0 / positive)
    worst = sorted(sel_scored, key=lambda cs: cs[1], reverse=True)[:n_eps]

    beats = 0
    le12 = 0
    le13 = 0
    best_pick = None
    for (c_new, s_new), (c_old, s_old) in zip(picks, worst):
        if s_new < s_old:
            beats += 1
        if s_new <= -12:
            le12 += 1
        if s_new <= -13:
            le13 += 1
        if best_pick is None or s_new < best_pick:
            best_pick = s_new

    return {
        "n_eps": n_eps,
        "n_scored": n_eps,
        "beats_replaced": beats,
        "le_12": le12,
        "le_13": le13,
        "best": best_pick,
        "known_skip": len(known),
        "worst_replaced_mean": mean(s for _, s in worst),
        "eps_pick_mean": mean(s for _, s in picks),
    }


def analyze_run(
    run: Path,
    dock_by_smi: dict[str, float],
    *,
    epsilon: float,
    trials: int,
    seed: int,
) -> dict:
    cands = load_round_candidates(run)
    by_round: dict[int, list[Cand]] = defaultdict(list)
    for c in cands:
        by_round[c.round_id].append(c)

    skipped_with_later_dock: list[dict] = []
    skipped_never_docked = 0
    selected_docks: list[float] = []

    for rid, rows in sorted(by_round.items()):
        selected = [c for c in rows if c.selected]
        skipped = [c for c in rows if not c.selected]
        for c in selected:
            sc = c.dock if c.dock is not None else dock_by_smi.get(c.smiles)
            if sc is not None:
                selected_docks.append(sc)
        for c in skipped:
            later = dock_by_smi.get(c.smiles)
            if later is None:
                skipped_never_docked += 1
                continue
            skipped_with_later_dock.append(
                {
                    "run": run.name,
                    "round_id": rid,
                    "candidate_id": c.candidate_id,
                    "smiles": c.smiles,
                    "pred": c.pred,
                    "later_dock": later,
                    "murcko": c.murcko,
                    "mode": c.mode,
                }
            )

    # Counterfactual sims
    rng = random.Random(seed)
    sim_summary = {}
    for strategy in ("random", "far", "oracle_best"):
        trial_stats = []
        for t in range(trials):
            beats = le12 = le13 = scored_rounds = 0
            pick_means = []
            worst_means = []
            for rid, rows in by_round.items():
                selected = [c for c in rows if c.selected]
                skipped = [c for c in rows if not c.selected]
                r = simulate_round(
                    selected,
                    skipped,
                    dock_by_smi,
                    epsilon=epsilon,
                    rng=random.Random(rng.randint(0, 10**9)),
                    strategy=strategy,
                )
                if r.get("n_scored", 0) <= 0:
                    continue
                scored_rounds += 1
                beats += r["beats_replaced"]
                le12 += r["le_12"]
                le13 += r["le_13"]
                if r.get("eps_pick_mean") is not None:
                    pick_means.append(r["eps_pick_mean"])
                if r.get("worst_replaced_mean") is not None:
                    worst_means.append(r["worst_replaced_mean"])
            trial_stats.append(
                {
                    "scored_rounds": scored_rounds,
                    "beats_replaced": beats,
                    "le_12": le12,
                    "le_13": le13,
                    "eps_pick_mean": mean(pick_means) if pick_means else None,
                    "worst_replaced_mean": mean(worst_means) if worst_means else None,
                }
            )
        sim_summary[strategy] = {
            "mean_beats_replaced": mean(t["beats_replaced"] for t in trial_stats),
            "mean_le_12": mean(t["le_12"] for t in trial_stats),
            "mean_le_13": mean(t["le_13"] for t in trial_stats),
            "mean_scored_rounds": mean(t["scored_rounds"] for t in trial_stats),
            "mean_eps_pick_dock": mean(
                t["eps_pick_mean"] for t in trial_stats if t["eps_pick_mean"] is not None
            )
            if any(t["eps_pick_mean"] is not None for t in trial_stats)
            else None,
            "mean_worst_replaced_dock": mean(
                t["worst_replaced_mean"]
                for t in trial_stats
                if t["worst_replaced_mean"] is not None
            )
            if any(t["worst_replaced_mean"] is not None for t in trial_stats)
            else None,
        }

    later = skipped_with_later_dock
    later_scores = [x["later_dock"] for x in later]
    return {
        "run": run.name,
        "n_eligible_rows": len(cands),
        "n_selected_rows": sum(1 for c in cands if c.selected),
        "n_skipped_rows": sum(1 for c in cands if not c.selected),
        "skipped_later_docked": len(later),
        "skipped_never_docked": skipped_never_docked,
        "selected_dock_mean": mean(selected_docks) if selected_docks else None,
        "selected_dock_best": min(selected_docks) if selected_docks else None,
        "skipped_later_dock_mean": mean(later_scores) if later_scores else None,
        "skipped_later_dock_best": min(later_scores) if later_scores else None,
        "skipped_later_le_12": sum(1 for s in later_scores if s <= -12),
        "skipped_later_le_13": sum(1 for s in later_scores if s <= -13),
        "skipped_later_le_136": sum(1 for s in later_scores if s <= -13.6),
        "skipped_later_better_than_selected_mean": (
            sum(1 for s in later_scores if s < mean(selected_docks)) if selected_docks and later_scores else 0
        ),
        "top_misses": sorted(later, key=lambda x: x["later_dock"])[:15],
        "epsilon": epsilon,
        "trials": trials,
        "sim": sim_summary,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--runs",
        type=Path,
        nargs="+",
        default=[
            _ROOT / "runs" / "team_f2_beat_vina_hard_44b95aee49b7",
            _ROOT / "runs" / "team_f2_beat_vina_hard_11554d4b8b6c",
        ],
    )
    parser.add_argument("--epsilon", type=float, default=0.25)
    parser.add_argument("--trials", type=int, default=200)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument(
        "--out",
        type=Path,
        default=_ROOT / "scripts" / "outputs" / "retro_epsilon_greedy.json",
    )
    parser.add_argument(
        "--extra-docks",
        type=Path,
        nargs="*",
        default=[],
        help="results.jsonl from redock_skipped_for_epsilon.py to label previously never-docked skips",
    )
    args = parser.parse_args()
    runs = [p if p.is_absolute() else _ROOT / p for p in args.runs]
    runs = [p for p in runs if p.is_dir()]
    if not runs:
        print("no runs found", file=sys.stderr)
        return 1

    extra = []
    for p in args.extra_docks:
        path = p if p.is_absolute() else _ROOT / p
        extra.append(path)
    dock_by_smi = load_dock_index(runs, extra_jsonl=extra)
    print(
        f"dock index: {len(dock_by_smi)} unique SMILES with scores "
        f"(runs={len(runs)}, extra_files={len(extra)})"
    )

    reports = []
    all_misses = []
    for run in runs:
        rep = analyze_run(
            run, dock_by_smi, epsilon=args.epsilon, trials=args.trials, seed=args.seed
        )
        reports.append(rep)
        all_misses.extend(rep["top_misses"])
        print(f"\n=== {rep['run']} ===")
        print(
            f"eligible rows={rep['n_eligible_rows']} selected={rep['n_selected_rows']} "
            f"skipped={rep['n_skipped_rows']}"
        )
        print(
            f"skipped later docked={rep['skipped_later_docked']} "
            f"never docked={rep['skipped_never_docked']}"
        )
        print(
            f"selected dock mean/best={rep['selected_dock_mean']:.3f}/{rep['selected_dock_best']:.3f}"
            if rep["selected_dock_mean"] is not None
            else "selected docks: n/a"
        )
        if rep["skipped_later_dock_mean"] is not None:
            print(
                f"skipped→later dock mean/best={rep['skipped_later_dock_mean']:.3f}/"
                f"{rep['skipped_later_dock_best']:.3f} "
                f"≤-12={rep['skipped_later_le_12']} ≤-13={rep['skipped_later_le_13']} "
                f"≤-13.6={rep['skipped_later_le_136']}"
            )
        else:
            print("skipped→later dock: none labeled")
        print(f"ε={args.epsilon} counterfactual ({args.trials} trials):")
        for strat, s in rep["sim"].items():
            print(
                f"  {strat:12s}  mean beats-replaced/run={s['mean_beats_replaced']:.2f}  "
                f"ε-picks≤-12={s['mean_le_12']:.2f}  ≤-13={s['mean_le_13']:.2f}  "
                f"eps_mean_dock={s['mean_eps_pick_dock']}  "
                f"replaced_mean_dock={s['mean_worst_replaced_dock']}"
            )

    # Global top misses (unique smiles)
    by_smi: dict[str, dict] = {}
    for m in all_misses:
        prev = by_smi.get(m["smiles"])
        if prev is None or m["later_dock"] < prev["later_dock"]:
            by_smi[m["smiles"]] = m
    top = sorted(by_smi.values(), key=lambda x: x["later_dock"])[:25]
    print("\n=== Strongest skipped→later-docked molecules (pooled) ===")
    for m in top:
        print(
            f"  {m['later_dock']:6.2f}  pred={m['pred']:6.2f}  r{m['round_id']:02d}  "
            f"{m['run'][-12:]}  {m['smiles'][:70]}"
        )

    args.out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "epsilon": args.epsilon,
        "trials": args.trials,
        "runs": [str(r) for r in runs],
        "dock_index_size": len(dock_by_smi),
        "reports": reports,
        "top_misses_pooled": top,
    }
    # Strip non-serializable from nested if any
    args.out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"\nwrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
