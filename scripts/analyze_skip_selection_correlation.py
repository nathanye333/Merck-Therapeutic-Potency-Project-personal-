#!/usr/bin/env python3
"""Why were strong dockers skipped? ChemProp / novelty / utility correlation.

Joins per-round selection_report.ranked rows with true dock scores (run attempts
+ optional redock JSONL) and reports calibration + selection-feature stats.

Example:
  python scripts/analyze_skip_selection_correlation.py \\
    --extra-docks scripts/outputs/redock_skipped_epsilon_full/results.jsonl
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean, median

_ROOT = Path(__file__).resolve().parents[1]


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    n = len(xs)
    if n < 3:
        return None
    mx, my = mean(xs), mean(ys)
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    denx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    deny = math.sqrt(sum((y - my) ** 2 for y in ys))
    if denx == 0 or deny == 0:
        return None
    return num / (denx * deny)


def _spearman(xs: list[float], ys: list[float]) -> float | None:
    def ranks(vals):
        order = sorted(range(len(vals)), key=lambda i: vals[i])
        r = [0.0] * len(vals)
        i = 0
        while i < len(vals):
            j = i
            while j + 1 < len(vals) and vals[order[j + 1]] == vals[order[i]]:
                j += 1
            avg = (i + j) / 2.0 + 1.0
            for k in range(i, j + 1):
                r[order[k]] = avg
            i = j + 1
        return r

    if len(xs) < 3:
        return None
    return _pearson(ranks(xs), ranks(ys))


def load_dock_by_smi(runs: list[Path], extra_jsonl: list[Path]) -> dict[str, float]:
    best: dict[str, float] = {}
    for run in runs:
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
            if smi is None or score is None:
                continue
            score = float(score)
            prev = best.get(smi)
            if prev is None or score < prev:
                best[smi] = score
        con.close()
    for path in extra_jsonl:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            data = json.loads(line)
            smi, score = data.get("smiles"), data.get("score")
            if smi is None or score is None:
                continue
            score = float(score)
            prev = best.get(smi)
            if prev is None or score < prev:
                best[smi] = score
    return best


def load_cid_to_smi(run: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for path in run.glob("round_*/candidates.json"):
        for row in json.loads(path.read_text(encoding="utf-8")):
            cid = row.get("candidate_id")
            smi = row.get("canonical_smiles")
            if cid and smi:
                out[cid] = smi
    return out


def load_ranked_rows(runs: list[Path], dock_by_smi: dict[str, float]) -> list[dict]:
    rows: list[dict] = []
    for run in runs:
        cid_smi = load_cid_to_smi(run)
        con = sqlite3.connect(f"file:{run}/state.sqlite?mode=ro", uri=True)
        for rid, payload in con.execute(
            "select round_id, payload from stages where name='selection_report' and status='completed'"
        ):
            report = json.loads(payload)
            for item in report.get("ranked") or []:
                cid = item.get("candidate_id")
                smi = cid_smi.get(cid)
                dock = dock_by_smi.get(smi) if smi else None
                pred = item.get("predicted")
                rows.append(
                    {
                        "run": run.name,
                        "round_id": int(rid),
                        "candidate_id": cid,
                        "smiles": smi,
                        "selected": bool(item.get("selected")),
                        "mode": item.get("mode"),
                        "predicted": float(pred) if pred is not None else None,
                        "novelty": item.get("novelty"),
                        "utility": item.get("utility"),
                        "potency_term": item.get("potency_term"),
                        "pool_rank": item.get("pool_rank"),
                        "slot": item.get("slot"),
                        "blocked_by": item.get("blocked_by"),
                        "scaffold": item.get("scaffold"),
                        "dock": dock,
                        "residual_dock_minus_pred": (
                            float(dock) - float(pred)
                            if dock is not None and pred is not None
                            else None
                        ),
                    }
                )
        con.close()
    return rows


def _bucket(rows: list[dict], key: str, selected: bool | None = None) -> list[float]:
    out = []
    for r in rows:
        if selected is not None and r["selected"] != selected:
            continue
        v = r.get(key)
        if isinstance(v, (int, float)):
            out.append(float(v))
    return out


def summarize_group(name: str, rows: list[dict]) -> dict:
    dock = _bucket(rows, "dock")
    pred = _bucket(rows, "predicted")
    nov = _bucket(rows, "novelty")
    util = _bucket(rows, "utility")
    resid = _bucket(rows, "residual_dock_minus_pred")
    both_pred = [r["predicted"] for r in rows if r.get("predicted") is not None and r.get("dock") is not None]
    both_dock = [r["dock"] for r in rows if r.get("predicted") is not None and r.get("dock") is not None]
    return {
        "group": name,
        "n": len(rows),
        "n_with_dock": len(dock),
        "dock_mean": mean(dock) if dock else None,
        "dock_median": median(dock) if dock else None,
        "dock_best": min(dock) if dock else None,
        "pred_mean": mean(pred) if pred else None,
        "pred_median": median(pred) if pred else None,
        "novelty_mean": mean(nov) if nov else None,
        "novelty_median": median(nov) if nov else None,
        "utility_mean": mean(util) if util else None,
        "utility_median": median(util) if util else None,
        "residual_mean": mean(resid) if resid else None,  # dock-pred; <0 => ChemProp underpredicts potency
        "residual_median": median(resid) if resid else None,
        "pct_underpredicted": (
            sum(1 for x in resid if x < -0.5) / len(resid) if resid else None
        ),  # dock better by ≥0.5
        "pct_overpredicted": (
            sum(1 for x in resid if x > 0.5) / len(resid) if resid else None
        ),
        "pearson_pred_dock": _pearson(both_pred, both_dock),
        "spearman_pred_dock": _spearman(both_pred, both_dock),
        "le_12": sum(1 for x in dock if x <= -12) if dock else 0,
        "le_13": sum(1 for x in dock if x <= -13) if dock else 0,
        "le_136": sum(1 for x in dock if x <= -13.6) if dock else 0,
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
    parser.add_argument(
        "--extra-docks",
        type=Path,
        nargs="*",
        default=[_ROOT / "scripts" / "outputs" / "redock_skipped_epsilon_full" / "results.jsonl"],
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=_ROOT / "scripts" / "outputs" / "skip_selection_correlation",
    )
    args = parser.parse_args()
    runs = [p if p.is_absolute() else _ROOT / p for p in args.runs]
    runs = [p for p in runs if p.is_dir()]
    extra = [p if p.is_absolute() else _ROOT / p for p in args.extra_docks]
    out_dir = args.out_dir if args.out_dir.is_absolute() else _ROOT / args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    dock_by_smi = load_dock_by_smi(runs, extra)
    rows = load_ranked_rows(runs, dock_by_smi)
    selected = [r for r in rows if r["selected"]]
    skipped = [r for r in rows if not r["selected"]]
    skipped_docked = [r for r in skipped if r["dock"] is not None]
    selected_docked = [r for r in selected if r["dock"] is not None]
    # Strong skips that selection missed
    strong_skips = [r for r in skipped_docked if r["dock"] <= -13.0]
    weak_selected = [r for r in selected_docked if r["dock"] > -11.0]

    groups = {
        "all_ranked": rows,
        "selected": selected,
        "skipped": skipped,
        "selected_with_dock": selected_docked,
        "skipped_with_dock": skipped_docked,
        "strong_skips_le_13": strong_skips,
        "weak_selected_gt_11": weak_selected,
    }
    summaries = {k: summarize_group(k, v) for k, v in groups.items()}

    # Feature associations with being selected (among rows with dock)
    labeled = [r for r in rows if r["dock"] is not None and r["predicted"] is not None]
    # Point-biserial-ish: mean feature selected vs skipped
    feat_compare = {}
    for feat in ("predicted", "novelty", "utility", "potency_term", "pool_rank", "dock"):
        a = _bucket(labeled, feat, selected=True)
        b = _bucket(labeled, feat, selected=False)
        feat_compare[feat] = {
            "selected_mean": mean(a) if a else None,
            "skipped_mean": mean(b) if b else None,
            "delta_selected_minus_skipped": (mean(a) - mean(b)) if a and b else None,
            "n_selected": len(a),
            "n_skipped": len(b),
        }

    # ChemProp failure among strong skips: pred much worse than dock
    chemprop_fail = []
    for r in strong_skips:
        resid = r.get("residual_dock_minus_pred")
        if resid is None:
            continue
        chemprop_fail.append(
            {
                **{k: r[k] for k in (
                    "run", "round_id", "candidate_id", "smiles", "mode",
                    "predicted", "dock", "novelty", "utility", "pool_rank", "blocked_by",
                )},
                "residual": resid,
                "chemprop_underpredicted": resid < -1.0,
            }
        )
    chemprop_fail.sort(key=lambda x: x["residual"])

    def block_cat(reason: str | None) -> str:
        if not reason or reason == "none":
            return "none"
        if reason.startswith("scaffold_cap"):
            return "scaffold_cap"
        if reason.startswith("similar_to"):
            return "similar_to"
        if reason == "outranked":
            return "outranked"
        return "other"

    # blocked_by reasons among skips
    block_counts = Counter(r.get("blocked_by") or "none" for r in skipped)
    block_strong = Counter(r.get("blocked_by") or "none" for r in strong_skips)
    block_cat_skip = Counter(block_cat(r.get("blocked_by")) for r in skipped_docked)
    block_cat_strong = Counter(block_cat(r.get("blocked_by")) for r in strong_skips)
    # ChemProp among scaffold-capped strong skips vs outranked
    by_block = defaultdict(list)
    for r in skipped_docked:
        by_block[block_cat(r.get("blocked_by"))].append(r)

    # Mode mix
    mode_sel = Counter(r.get("mode") or "?" for r in selected)
    mode_skip = Counter(r.get("mode") or "?" for r in skipped)
    mode_strong = Counter(r.get("mode") or "?" for r in strong_skips)

    # Quartiles: among skipped_with_dock, does higher novelty correlate with worse dock?
    skip_nov_dock = [
        (r["novelty"], r["dock"])
        for r in skipped_docked
        if r.get("novelty") is not None
    ]
    # Split by novelty median
    nov_corr = None
    if skip_nov_dock:
        novs = [a for a, _ in skip_nov_dock]
        docks = [b for _, b in skip_nov_dock]
        nov_corr = {
            "pearson_novelty_dock": _pearson(novs, docks),
            "spearman_novelty_dock": _spearman(novs, docks),
        }

    util_corr = None
    skip_util_dock = [
        (r["utility"], r["dock"])
        for r in skipped_docked
        if r.get("utility") is not None
    ]
    if skip_util_dock:
        util_corr = {
            "pearson_utility_dock": _pearson(
                [a for a, _ in skip_util_dock], [b for _, b in skip_util_dock]
            ),
            "spearman_utility_dock": _spearman(
                [a for a, _ in skip_util_dock], [b for _, b in skip_util_dock]
            ),
        }

    # Among strong skips: were they high utility but quota-blocked, or low utility?
    strong_util = [r["utility"] for r in strong_skips if r.get("utility") is not None]
    sel_util = [r["utility"] for r in selected if r.get("utility") is not None]

    report = {
        "n_ranked_rows": len(rows),
        "n_dock_index": len(dock_by_smi),
        "summaries": summaries,
        "feature_selected_vs_skipped": feat_compare,
        "blocked_by_skipped": dict(block_counts.most_common(20)),
        "blocked_by_strong_skips_le_13": dict(block_strong.most_common(20)),
        "blocked_category_skipped_docked": dict(block_cat_skip),
        "blocked_category_strong_skips": dict(block_cat_strong),
        "skipped_by_block_category": {
            cat: {
                "n": len(rs),
                "dock_mean": mean(r["dock"] for r in rs if r["dock"] is not None),
                "pred_mean": mean(r["predicted"] for r in rs if r["predicted"] is not None),
                "residual_mean": mean(
                    r["residual_dock_minus_pred"]
                    for r in rs
                    if r.get("residual_dock_minus_pred") is not None
                ),
                "novelty_mean": mean(
                    r["novelty"] for r in rs if r.get("novelty") is not None
                )
                if any(r.get("novelty") is not None for r in rs)
                else None,
                "le_13": sum(1 for r in rs if r["dock"] is not None and r["dock"] <= -13),
            }
            for cat, rs in sorted(by_block.items())
        },
        "mode_selected": dict(mode_sel),
        "mode_skipped": dict(mode_skip),
        "mode_strong_skips": dict(mode_strong),
        "novelty_vs_dock_among_skips": nov_corr,
        "utility_vs_dock_among_skips": util_corr,
        "strong_skip_utility_mean": mean(strong_util) if strong_util else None,
        "selected_utility_mean": mean(sel_util) if sel_util else None,
        "note": (
            "utility is only persisted for selected winners in selection_report; "
            "use potency_term / pool_rank / blocked_by for skips."
        ),
        "strong_skips_chemprop": {
            "n": len(chemprop_fail),
            "pct_underpredicted_by_ge_1": (
                sum(1 for x in chemprop_fail if x["chemprop_underpredicted"]) / len(chemprop_fail)
                if chemprop_fail
                else None
            ),
            "mean_residual": mean(x["residual"] for x in chemprop_fail) if chemprop_fail else None,
            "mean_predicted": mean(x["predicted"] for x in chemprop_fail) if chemprop_fail else None,
            "mean_dock": mean(x["dock"] for x in chemprop_fail) if chemprop_fail else None,
            "mean_novelty": mean(
                x["novelty"] for x in chemprop_fail if x.get("novelty") is not None
            )
            if any(x.get("novelty") is not None for x in chemprop_fail)
            else None,
        },
        "top_chemprop_failures": chemprop_fail[:25],
    }

    # Write row-level CSV-ish JSONL for plotting
    jsonl_path = out_dir / "ranked_with_dock.jsonl"
    with jsonl_path.open("w", encoding="utf-8") as fh:
        for r in rows:
            fh.write(json.dumps(r) + "\n")

    json_path = out_dir / "summary.json"
    json_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    # Markdown
    def fmt(v, nd=3):
        if v is None:
            return "n/a"
        if isinstance(v, float):
            return f"{v:.{nd}f}"
        return str(v)

    s_sel = summaries["selected_with_dock"]
    s_skip = summaries["skipped_with_dock"]
    s_strong = summaries["strong_skips_le_13"]
    md = f"""# Skip pool vs selection metrics (ChemProp / novelty / utility)

Runs: {', '.join(r.name for r in runs)}  
Dock labels: in-run attempts + redock JSONL.

## Selected vs skipped (with dock scores)

| | Selected | Skipped |
|---|---:|---:|
| n (with dock) | {s_sel['n_with_dock']} | {s_skip['n_with_dock']} |
| mean dock | {fmt(s_sel['dock_mean'])} | {fmt(s_skip['dock_mean'])} |
| mean ChemProp | {fmt(s_sel['pred_mean'])} | {fmt(s_skip['pred_mean'])} |
| mean novelty | {fmt(s_sel['novelty_mean'])} | {fmt(s_skip['novelty_mean'])} |
| mean utility | {fmt(s_sel['utility_mean'])} | {fmt(s_skip['utility_mean'])} |
| residual dock−pred (mean) | {fmt(s_sel['residual_mean'])} | {fmt(s_skip['residual_mean'])} |
| % ChemProp underpredicts by ≥0.5 | {100*(s_sel['pct_underpredicted'] or 0):.1f}% | {100*(s_skip['pct_underpredicted'] or 0):.1f}% |
| Pearson(pred, dock) | {fmt(s_sel['pearson_pred_dock'])} | {fmt(s_skip['pearson_pred_dock'])} |
| Spearman(pred, dock) | {fmt(s_sel['spearman_pred_dock'])} | {fmt(s_skip['spearman_pred_dock'])} |
| ≤−13 count | {s_sel['le_13']} | {s_skip['le_13']} |

Negative residual ⇒ true dock better than ChemProp (model underpredicted potency).

## Did ChemProp fail on strong skips (dock ≤−13)?

- n = {s_strong['n_with_dock']}
- mean pred = {report['strong_skips_chemprop']['mean_predicted']}
- mean dock = {report['strong_skips_chemprop']['mean_dock']}
- mean residual (dock−pred) = {report['strong_skips_chemprop']['mean_residual']}
- % underpredicted by ≥1.0 kcal = {100*(report['strong_skips_chemprop']['pct_underpredicted_by_ge_1'] or 0):.1f}%
- mean novelty = {report['strong_skips_chemprop']['mean_novelty']}
- mean utility (strong skips) = {report['strong_skip_utility_mean']} vs selected {report['selected_utility_mean']}

## Why skipped (selection mechanics)

Blocked **category** (skipped with dock): `{dict(block_cat_skip)}`  
Strong skips ≤−13 by category: `{dict(block_cat_strong)}`

Per category (skipped with dock):
"""
    for cat, stats in report["skipped_by_block_category"].items():
        md += (
            f"- **{cat}**: n={stats['n']}, dock_mean={fmt(stats['dock_mean'])}, "
            f"pred_mean={fmt(stats['pred_mean'])}, residual={fmt(stats['residual_mean'])}, "
            f"novelty={fmt(stats['novelty_mean'])}, ≤−13={stats['le_13']}\n"
        )
    md += f"""
Top raw `blocked_by` (strong ≤−13): `{dict(block_strong)}`

Mode counts — selected `{dict(mode_sel)}` / skipped `{dict(mode_skip)}` / strong skips `{dict(mode_strong)}`

Feature delta (selected mean − skipped mean) among labeled rows:
"""
    for feat, d in feat_compare.items():
        md += f"- **{feat}**: Δ={fmt(d['delta_selected_minus_skipped'])} (sel={fmt(d['selected_mean'])}, skip={fmt(d['skipped_mean'])})\n"
    md += f"""
Novelty↔dock among skips: {nov_corr}  
Utility↔dock among skips: {util_corr} (note: utility usually null on skips)

## Interpretation

- **scaffold_cap / similar_to** ⇒ hard diversity rules, not ChemProp.
- **outranked** ⇒ lost the utility tournament (ChemProp + diversity + novelty).
- ChemProp residual: large negative on strong skips ⇒ model missed potency; near-zero ⇒ selector/caps are the story.
"""
    md_path = out_dir / "report.md"
    md_path.write_text(md, encoding="utf-8")

    print(md)
    print(f"\nwrote {json_path}")
    print(f"wrote {md_path}")
    print(f"wrote {jsonl_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
