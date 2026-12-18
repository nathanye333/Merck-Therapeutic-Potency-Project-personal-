#!/usr/bin/env python3
from __future__ import annotations

import csv
import json
from collections import Counter, defaultdict
from pathlib import Path

RUN = Path("runs/team_f2_qed_pen_v3h2_ablation_nomolopt_52dc3af46239")


def load(p: Path):
    return json.loads(p.read_text(encoding="utf-8"))


def mode_from_candidate(row: dict) -> str:
    prop = row.get("proposal")
    if isinstance(prop, dict):
        for k in ("mode", "search_mode", "worker_mode"):
            if prop.get(k):
                return str(prop[k])
        seed = str(prop.get("parent_seed_id") or prop.get("seed_id") or "")
        if seed.startswith("reseed_"):
            return "explore"
    for k in ("mode", "search_mode"):
        if row.get(k):
            return str(row[k])
    reason = str(row.get("selection_reason") or "")
    if "explore" in reason.lower():
        return "explore"
    if "local" in reason.lower():
        return "local"
    return "?"


def main() -> int:
    sample = RUN / "round_033" / "candidates.json"
    rows = load(sample)
    print("sample candidate keys", list(rows[0]))
    print("sample proposal", json.dumps(rows[0].get("proposal"), indent=2)[:800])
    print("sample prediction", rows[0].get("prediction"))
    print("sample selected", rows[0].get("selected"), rows[0].get("selection_reason"))
    print("sample docking", rows[0].get("docking"))

    dock_csv = RUN / "round_033" / "docking_results.csv"
    with dock_csv.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        print("docking_results columns", reader.fieldnames)
        drows = list(reader)[:2]
        print("dock sample", drows)

    metrics = load(RUN / "round_033" / "round_metrics.json")
    print(
        "metrics best_obj_run",
        metrics.get("best_objective_in_run"),
        "best_obj_round",
        metrics.get("best_objective_this_round"),
        "best_dock_run",
        metrics.get("best_dock_in_run"),
        "docked_ok",
        metrics.get("docked_ok"),
        "elites",
        metrics.get("elites"),
    )
    analysis = load(RUN / "round_033" / "docking_analysis.json")
    print("analysis per_mode", analysis.get("per_mode"))
    print("analysis selection", analysis.get("selection"))
    imp = analysis.get("improvement") or {}
    print(
        "analysis RSI",
        imp.get("rounds_since_improvement"),
        "best_known",
        imp.get("best_known_f"),
        "best_new",
        imp.get("best_new_f"),
    )
    elites = load(RUN / "round_033" / "elites.json")
    print(
        "elites RSI",
        elites.get("rounds_since_improvement"),
        "summary",
        elites.get("summary"),
        "per_mode",
        elites.get("per_mode"),
        "n_members",
        len(elites.get("members") or []),
    )

    print("\n=== last 10 rounds: selected/docked by mode + explore dock scores ===")
    rounds = sorted(RUN.glob("round_*"))
    agg = defaultdict(list)
    selected_agg = Counter()
    for rd in rounds[-10:]:
        cands = load(rd / "candidates.json")
        id_mode = {}
        selected_modes = Counter()
        explore_pred = []
        for r in cands:
            cid = str(r.get("candidate_id") or "")
            mode = mode_from_candidate(r)
            id_mode[cid] = mode
            if r.get("selected"):
                selected_modes[mode] += 1
                selected_agg[mode] += 1
            if mode == "explore":
                pred = r.get("prediction") if isinstance(r.get("prediction"), dict) else {}
                try:
                    explore_pred.append(float(pred.get("score")))
                except (TypeError, ValueError):
                    pass

        dock_modes = Counter()
        explore_dock = []
        local_dock = []
        with (rd / "docking_results.csv").open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                cid = str(row.get("candidate_id") or "")
                mode = id_mode.get(cid, "?")
                dock_modes[mode] += 1
                # objective may be in docking field on candidates; csv may have raw dock
                sc = None
                for k in ("objective_score", "score", "docking_score", "dock"):
                    if row.get(k) not in (None, ""):
                        try:
                            sc = float(row[k])
                            break
                        except ValueError:
                            pass
                # join back to candidate docking block
                if sc is None:
                    for r in cands:
                        if str(r.get("candidate_id")) == cid:
                            d = r.get("docking") if isinstance(r.get("docking"), dict) else {}
                            for k in ("objective_score", "score", "docking_score", "dock"):
                                if d.get(k) is not None:
                                    try:
                                        sc = float(d[k])
                                        break
                                    except (TypeError, ValueError):
                                        pass
                            # sometimes objective on prediction display
                            if sc is None and r.get("objective_score") is not None:
                                try:
                                    sc = float(r["objective_score"])
                                except (TypeError, ValueError):
                                    pass
                            break
                if sc is not None:
                    agg[mode].append(sc)
                    if mode == "explore":
                        explore_dock.append(sc)
                    elif mode == "local":
                        local_dock.append(sc)

        metrics = load(rd / "round_metrics.json")
        print(
            rd.name,
            "selected=",
            dict(selected_modes),
            "docked=",
            dict(dock_modes),
            "explore_pred_best=",
            min(explore_pred) if explore_pred else None,
            "explore_dock_best=",
            min(explore_dock) if explore_dock else None,
            "local_dock_best=",
            min(local_dock) if local_dock else None,
            "run_best_f=",
            metrics.get("best_objective_in_run"),
            "round_best_f=",
            metrics.get("best_objective_this_round"),
            "docked_ok=",
            metrics.get("docked_ok"),
        )

    print("\n=== aggregate selected modes (last 10) ===", dict(selected_agg))
    print("=== aggregate docked scores by mode (last 10) ===")
    for mode, scores in sorted(agg.items()):
        s = sorted(scores)
        print(
            mode,
            "n=",
            len(s),
            "best=",
            s[0],
            "p50=",
            s[len(s) // 2],
            "worst=",
            s[-1],
        )

    # Timeline of run best
    print("\n=== run-best f over rounds ===")
    for rd in rounds:
        m = load(rd / "round_metrics.json")
        a = load(rd / "docking_analysis.json")
        imp = a.get("improvement") if isinstance(a.get("improvement"), dict) else {}
        print(
            rd.name,
            "best_f=",
            m.get("best_objective_in_run"),
            "round_f=",
            m.get("best_objective_this_round"),
            "RSI=",
            imp.get("rounds_since_improvement"),
            "docked_ok=",
            m.get("docked_ok"),
            "n_lineages_le_12.5=",
            (load(rd / "lineage_summary.json").get("n_lineages_le_12_5")
             if (rd / "lineage_summary.json").is_file()
             else None),
        )

    # Look at one selected explore docking block
    print("\n=== example selected explores from round_033 ===")
    for r in rows:
        if mode_from_candidate(r) != "explore":
            continue
        if not r.get("selected"):
            continue
        print(
            r.get("candidate_id"),
            "pred=",
            (r.get("prediction") or {}).get("score"),
            "docking=",
            r.get("docking"),
            "reason=",
            r.get("selection_reason"),
            "smiles=",
            str(r.get("canonical_smiles"))[:60],
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
