import json
import sqlite3
from pathlib import Path

root = Path(__file__).resolve().parents[1]

# Latest meta trial config deltas
for name in [
    "team_f2_qed_pen_v3h2_t01_e0266bc0.json",
    "team_f2_qed_pen_v3h2_interrupt_champion_restart_9ae523bb.json",
]:
    p = root / "configs" / "meta_trials" / name
    if not p.exists():
        print("missing", name)
        continue
    d = json.loads(p.read_text())
    print("===", name, "===")
    print("run_id", d.get("round", {}).get("run_id"))
    print("mode_allocation", d.get("selection", {}).get("mode_allocation"))
    print("success", d.get("analysis", {}).get("success_score_threshold"))
    print("elite_thr", d.get("analysis", {}).get("elite_score_threshold"))
    pl = d.get("planner", {})
    for k in [
        "crossover_n",
        "enum_edits_n",
        "enum_edits_max",
        "max_locals_on_leader_scaffold",
        "high_qed_leader_dock_slots",
        "brics_n",
        "objective_prompt",
    ]:
        if k in pl:
            v = pl[k]
            print(k, (v[:120] + "...") if isinstance(v, str) and len(v) > 120 else v)

# Live docking scores in latest run
runs = sorted(
    (root / "runs").glob("team_f2_qed_pen_v3h2*"),
    key=lambda p: p.stat().st_mtime,
    reverse=True,
)
for run in runs[:3]:
    print("\nRUN", run.name)
    db = run / "state.sqlite"
    if not db.exists():
        continue
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "select round_id, smiles, score, qed from molecules where score is not null order by score asc limit 5"
        ).fetchall()
    except Exception as exc:
        # schema explore
        cols = con.execute("select name from sqlite_master where type='table'").fetchall()
        print("tables", cols)
        for t in cols:
            info = con.execute(f"pragma table_info({t[0]})").fetchall()
            print(t[0], [c[1] for c in info][:12])
        rows = []
    print("top_mols", rows[:5])
    con.close()
    # round metrics
    for rm in sorted(run.glob("round_*/round_metrics.json"))[-2:]:
        m = json.loads(rm.read_text())
        pot = m.get("potency") or {}
        print(
            rm.parent.name,
            "obj",
            pot.get("best_objective_this_round") or m.get("best_objective_this_round"),
            "dock",
            pot.get("best_this_round") or m.get("best_dock_this_round"),
        )

# Seed provenance for best
seeds = json.loads((root / "configs" / "seeds-f2-qed-pen.json").read_text())
elites = sorted(
    [x for x in seeds["roles"]["elite"] if x.get("score_is_objective")],
    key=lambda x: x["score"],
)
print("\nSEED BEST provenance")
b = elites[0]
for k in ["smiles", "score", "qed", "source", "origin", "note", "method", "oracle", "dock_score", "warnings"]:
    if k in b:
        print(k, b[k])
print("keys", sorted(b.keys()))
