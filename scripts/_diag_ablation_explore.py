#!/usr/bin/env python3
"""Diagnose whether explore candidates get dock seats and what they score."""
from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

RUN = Path("runs/team_f2_qed_pen_v3h2_ablation_nomolopt_52dc3af46239")


def _load(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _mode_of(row: dict) -> str:
    for k in ("mode", "search_mode", "worker_mode", "proposal_mode"):
        v = row.get(k)
        if v:
            return str(v)
    reason = str(row.get("reason") or "")
    if "explore" in reason.lower():
        return "explore"
    if "local" in reason.lower():
        return "local"
    return "?"


def _score_of(row: dict):
    for k in (
        "objective_score",
        "score",
        "dock",
        "docking_score",
        "observed_score",
        "f2_qed_pen",
    ):
        if row.get(k) is None:
            continue
        try:
            return float(row[k])
        except (TypeError, ValueError):
            continue
    return None


def main() -> int:
    if not RUN.is_dir():
        print(f"missing {RUN}")
        return 1

    rounds = sorted(RUN.glob("round_*"))
    print(f"run={RUN.name} n_rounds={len(rounds)} last={rounds[-1].name if rounds else None}")

    # Peek schemas
    sample = rounds[-2] if len(rounds) > 1 else rounds[-1]
    print("\n=== schema peek", sample.name, "===")
    for name in (
        "candidates.json",
        "elites.json",
        "round_metrics.json",
        "summary.json",
        "docking_analysis.json",
        "lineage_summary.json",
        "molecule_metrics.json",
    ):
        path = sample / name
        if not path.is_file():
            continue
        raw = _load(path)
        if isinstance(raw, dict):
            print(name, "dict keys=", list(raw)[:30])
        elif isinstance(raw, list):
            print(
                name,
                "list len=",
                len(raw),
                "item_keys=",
                list(raw[0])[:25] if raw and isinstance(raw[0], dict) else None,
            )

    print("\n=== candidates mode split + explore chemprop (last 8 rounds) ===")
    for round_dir in rounds[-8:]:
        cand_path = round_dir / "candidates.json"
        if not cand_path.is_file():
            continue
        raw = _load(cand_path)
        rows = raw if isinstance(raw, list) else (raw.get("candidates") or raw.get("members") or [])
        if not isinstance(rows, list):
            print(round_dir.name, "unexpected candidates", type(raw))
            continue
        modes = Counter(_mode_of(r) for r in rows if isinstance(r, dict))
        selected = [r for r in rows if isinstance(r, dict) and r.get("selected")]
        docked = [
            r
            for r in rows
            if isinstance(r, dict)
            and (
                r.get("docked")
                or r.get("status") == "docked"
                or r.get("docking_score") is not None
                or r.get("observed_score") is not None
            )
        ]
        # If no flags, use docking_results.csv join later
        explore_rows = [r for r in rows if isinstance(r, dict) and _mode_of(r) == "explore"]
        explore_pred = []
        for r in explore_rows:
            pred = r.get("prediction") if isinstance(r.get("prediction"), dict) else {}
            sc = pred.get("score", r.get("predicted_score", r.get("score")))
            try:
                explore_pred.append(float(sc))
            except (TypeError, ValueError):
                pass
        print(
            round_dir.name,
            "n=",
            len(rows),
            "modes=",
            dict(modes),
            "selected_flag=",
            len(selected),
            "docked_flag=",
            len(docked),
            "explore_pred_min=",
            min(explore_pred) if explore_pred else None,
            "explore_pred_n=",
            len(explore_pred),
        )
        if rows and isinstance(rows[0], dict) and not modes:
            print("  sample keys", list(rows[0])[:40])

    print("\n=== docking_results.csv mode join (last 8 rounds) ===")
    for round_dir in rounds[-8:]:
        dock_csv = round_dir / "docking_results.csv"
        cand_json = round_dir / "candidates.json"
        if not dock_csv.is_file():
            continue
        # Build candidate_id -> mode from candidates
        id_to_mode: dict[str, str] = {}
        id_to_pred: dict[str, float] = {}
        if cand_json.is_file():
            raw = _load(cand_json)
            rows = raw if isinstance(raw, list) else (raw.get("candidates") or [])
            for r in rows if isinstance(rows, list) else []:
                if not isinstance(r, dict):
                    continue
                cid = str(r.get("candidate_id") or r.get("id") or "")
                if not cid:
                    continue
                id_to_mode[cid] = _mode_of(r)
                pred = r.get("prediction") if isinstance(r.get("prediction"), dict) else {}
                sc = pred.get("score", r.get("predicted_score"))
                try:
                    id_to_pred[cid] = float(sc)
                except (TypeError, ValueError):
                    pass

        with dock_csv.open(newline="", encoding="utf-8") as fh:
            reader = csv.DictReader(fh)
            dock_rows = list(reader)
        mode_c = Counter()
        scores_by_mode: dict[str, list[float]] = defaultdict(list)
        for row in dock_rows:
            cid = str(row.get("candidate_id") or row.get("id") or "")
            mode = id_to_mode.get(cid) or _mode_of(row)
            mode_c[mode] += 1
            sc = None
            for k in (
                "objective_score",
                "score",
                "docking_score",
                "dock",
                "observed_score",
                "f2_qed_pen",
            ):
                if row.get(k) not in (None, ""):
                    try:
                        sc = float(row[k])
                        break
                    except (TypeError, ValueError):
                        pass
            if sc is not None:
                scores_by_mode[mode].append(sc)
        summary = {
            m: {
                "n": mode_c[m],
                "best": min(scores_by_mode[m]) if scores_by_mode[m] else None,
                "median": sorted(scores_by_mode[m])[len(scores_by_mode[m]) // 2]
                if scores_by_mode[m]
                else None,
            }
            for m in sorted(mode_c)
        }
        print(round_dir.name, "docked_n=", len(dock_rows), summary)

    print("\n=== elites / best known (last 6 rounds) ===")
    for round_dir in rounds[-6:]:
        elites_path = round_dir / "elites.json"
        metrics_path = round_dir / "round_metrics.json"
        summary_path = round_dir / "summary.json"
        analysis_path = round_dir / "docking_analysis.json"
        if elites_path.is_file():
            e = _load(elites_path)
            mem = e if isinstance(e, list) else (e.get("members") or [])
            print(round_dir.name, "elites_n=", len(mem) if isinstance(mem, list) else type(mem))
            if isinstance(mem, list):
                for m in mem[:6]:
                    if not isinstance(m, dict):
                        continue
                    print(
                        f"  f={_score_of(m)} mode={_mode_of(m)} "
                        f"parent={m.get('parent_seed_id') or m.get('parent_id')} "
                        f"{str(m.get('smiles') or '')[:50]}"
                    )
            elif isinstance(e, dict):
                print("  elites keys", list(e)[:20])
        if metrics_path.is_file():
            m = _load(metrics_path)
            imp = m.get("improvement") if isinstance(m.get("improvement"), dict) else {}
            print(
                "  metrics RSI=",
                imp.get("rounds_since_improvement"),
                "best_known=",
                (imp.get("best_known_f") or {}).get("score")
                if isinstance(imp.get("best_known_f"), dict)
                else imp.get("best_known_f") or m.get("best_score") or m.get("best_known"),
                "keys=",
                list(m)[:15] if isinstance(m, dict) else None,
            )
        if summary_path.is_file():
            s = _load(summary_path)
            if isinstance(s, dict):
                print(
                    "  summary best=",
                    s.get("best_score") or s.get("best") or s.get("run_best"),
                    "notes=",
                    (s.get("notes") or "")[:120] if isinstance(s.get("notes"), str) else None,
                )
        if analysis_path.is_file():
            a = _load(analysis_path)
            if isinstance(a, dict):
                imp = a.get("improvement") if isinstance(a.get("improvement"), dict) else {}
                if imp:
                    bk = imp.get("best_known_f")
                    print(
                        "  analysis RSI=",
                        imp.get("rounds_since_improvement"),
                        "best_known=",
                        bk.get("score") if isinstance(bk, dict) else bk,
                    )

    # Aggregate explore vs local dock scores across all rounds
    print("\n=== aggregate docked scores by mode (all rounds) ===")
    agg: dict[str, list[float]] = defaultdict(list)
    for round_dir in rounds:
        dock_csv = round_dir / "docking_results.csv"
        cand_json = round_dir / "candidates.json"
        if not dock_csv.is_file() or not cand_json.is_file():
            continue
        raw = _load(cand_json)
        rows = raw if isinstance(raw, list) else (raw.get("candidates") or [])
        id_to_mode = {}
        for r in rows if isinstance(rows, list) else []:
            if isinstance(r, dict) and r.get("candidate_id"):
                id_to_mode[str(r["candidate_id"])] = _mode_of(r)
        with dock_csv.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                cid = str(row.get("candidate_id") or "")
                mode = id_to_mode.get(cid, "?")
                sc = None
                for k in ("objective_score", "score", "docking_score", "dock", "observed_score"):
                    if row.get(k) not in (None, ""):
                        try:
                            sc = float(row[k])
                            break
                        except (TypeError, ValueError):
                            pass
                if sc is not None:
                    agg[mode].append(sc)
    for mode, scores in sorted(agg.items()):
        scores_sorted = sorted(scores)
        print(
            mode,
            "n=",
            len(scores),
            "best=",
            scores_sorted[0],
            "p50=",
            scores_sorted[len(scores) // 2],
            "p90=",
            scores_sorted[int(len(scores) * 0.9)],
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
