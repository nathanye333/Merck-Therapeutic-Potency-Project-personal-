import json
import csv
from collections import Counter
from pathlib import Path

run = Path("runs/team_f2_qed_pen_ablation_fresh_v1_344f6402b168")
prev = Path("runs/team_f2_qed_pen_ablation_fresh_v1_e7203a40e731")
old = Path("runs/team_f2_qed_pen_ablation_fresh_v1_6a9c7556b752")


def series(run: Path):
    rows = []
    best = None
    last_imp = None
    for rd in sorted(run.glob("round_*")):
        r = int(rd.name.split("_")[1])
        ep = rd / "elites.json"
        if not ep.is_file():
            continue
        members = json.loads(ep.read_text()).get("members") or []
        if not members:
            continue
        score = float(members[0]["score"])
        improved = best is None or score < best - 1e-12
        if improved:
            best = score
            last_imp = r
            print(f"{run.name[-12:]} R{r:03d} NEW {score:.4f}")
        rows.append({"r": r, "best": best, "rsi": r - last_imp, "top": score, "imp": improved})
    return rows


print("=== trajectories ===")
for label, p in [("NEW", run), ("stuck6a9c", old), ("best_e7203", prev)]:
    print(f"\n-- {label} --")
    rows = series(p)
    if rows:
        print(f" rounds={len(rows)} best={rows[-1]['best']:.4f} rsi={rows[-1]['rsi']}")
        for chk in (5, 10, 15, 20, 24, 25):
            hit = [x for x in rows if x["r"] == chk]
            if hit:
                print(f"  @R{chk}: best={hit[0]['best']:.4f} rsi={hit[0]['rsi']}")

# selection reasons in new run
print("\n=== selection reasons (new run recent) ===")
for rd in sorted(run.glob("round_*"))[-8:]:
    # look in docking_ranking or summary or events
    reasons = Counter()
    # candidates with docking
    csvp = rd / "candidates.csv"
    if csvp.is_file():
        rows = list(csv.DictReader(csvp.open(encoding="utf-8")))
        docked = [x for x in rows if str(x.get("docking_status") or "").lower() == "completed"]
        src = Counter((x.get("generation_source") or x.get("source") or "?") for x in docked)
        modes = Counter((x.get("mode") or "?") for x in docked)
        print(f"{rd.name}: docked={len(docked)} src={dict(src)} mode={dict(modes)}")
    # selection report?
    for name in ("selection_ledger.json", "docking_selection.json", "selection.json"):
        f = rd / name
        if f.is_file():
            d = json.loads(f.read_text())
            print(" ", name, type(d), list(d)[:8] if isinstance(d, dict) else len(d))

# check summary for reserve mentions
print("\n=== summary/events reserve hints ===")
for rd in sorted(run.glob("round_*"))[-5:]:
    sm = rd / "summary.json"
    if sm.is_file():
        d = json.loads(sm.read_text())
        # search keys
        text = json.dumps(d)
        hits = [k for k in ("escape_hop", "near_miss", "focus_parent", "explore_mode") if k in text]
        print(rd.name, "summary_hits", hits or "none")
    ev = rd / "events.jsonl"
    if ev.is_file():
        for line in ev.read_text().splitlines():
            if any(k in line for k in ("escape_hop", "near_miss_f", "focus_parent_reserve", "explore_mode_reserve")):
                print(rd.name, "EVENT", line[:160])

# strategy + allocation
print("\n=== strategy / allocation (new) ===")
aj = run / "allocation_journal.jsonl"
if aj.is_file():
    rows = [json.loads(l) for l in aj.read_text().splitlines() if l.strip()]
    for row in rows[-10:]:
        cr = row.get("closed_round")
        if cr is None:
            print(f"open R{row.get('opened_round')} stance={row.get('stance')} focus_n={len(row.get('focus_parents') or [])}")
            continue
        po = row.get("parent_outcomes") or []
        n_dock = sum(int(x.get("n_docked_children") or 0) for x in po)
        n_zero = sum(1 for x in po if int(x.get("n_docked_children") or 0) == 0)
        best_df = None
        for x in po:
            d = x.get("delta_f_vs_run_best")
            if d is None:
                continue
            if best_df is None or d < best_df:
                best_df = d
        print(
            f"R{cr} {row.get('stance')} out={row.get('outcome')} kids={n_dock} "
            f"zeros={n_zero}/{len(po)} bestΔf={None if best_df is None else round(best_df,3)} "
            f"| {(row.get('rationale') or '')[:70]}"
        )

# lineage metric
for rd in sorted(run.glob("round_*"))[-1:]:
    ls = rd / "lineage_summary.json"
    if ls.is_file():
        d = json.loads(ls.read_text())
        print("\nlineage", rd.name, "metric=", d.get("score_metric"), "n_le=", d.get("n_lineages_le_12_5"),
              "best=", d.get("best_score"), "raw=", d.get("best_raw_dock"), "leader_frac=", d.get("leader_dock_fraction"))

# elites
for rd in sorted(run.glob("round_*"))[::-1]:
    if (rd / "elites.json").is_file():
        e = json.loads((rd / "elites.json").read_text())
        print("\nelites", rd.name)
        for m in (e.get("members") or [])[:5]:
            print(f"  {m['score']:.4f} {m.get('mode')} {(m.get('smiles') or '')[:70]}")
        break

# config used?
cfg = sorted(run.glob("round_*/config.json"))
if cfg:
    d = json.loads(cfg[-1].read_text())
    pl = d.get("planner") or {}
    keys = [
        "escape_hop_dock_slots", "escape_hop_min_rsi", "near_miss_f_dock_slots",
        "near_miss_f_margin", "diversify_near_miss_f_margin", "diversify_focus_max_delta_f",
        "focus_parent_dock_slots", "mcts_enabled",
    ]
    print("\nconfig planner knobs:")
    for k in keys:
        print(f"  {k}={pl.get(k)}")
