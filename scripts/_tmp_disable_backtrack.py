import json
from pathlib import Path

paths = [
    Path("configs/team-planner-critic-f2-qed-pen.json"),
    Path(
        "configs/meta_trials/team_f2_qed_pen_v3h2_meta_interrupt_trial_t03_5468d625_7006bb7d_from_interrupt_trial_t03_5468d625_restart_b5610d5f.json"
    ),
]
for p in paths:
    d = json.loads(p.read_text())
    pl = d.setdefault("planner", {})
    pl["global_backtrack"] = False
    pl["backtrack_enabled"] = False
    pl["backtrack_max_fraction"] = 0.0
    pl["plateau_reseed"] = False
    pl["cluster_basin_reseed"] = False
    pl["brics_replace_enabled"] = False
    pl["objective_prompt"] = (
        "QED-pen f<=-11.5. ONLY the 5 LIVE MolOpt parents. "
        "NO backtrack archive, NO BRICS, NO basin/plateau reseed. "
        "LOCAL aza/halo/enum on those parents only. Raise QED on the "
        "dock~-13.1 parent toward 0.84+ or deepen the QED~0.84 parent. "
        "Ban Cc1cc(F)cc2c1C=NN1 -10.45 lineage."
    )
    d["selection"]["mode_allocation"] = {"local": 0.9, "explore": 0.1}
    p.write_text(json.dumps(d, indent=2) + "\n")
    print(
        "patched",
        p.name,
        "global_backtrack",
        pl.get("global_backtrack"),
        "backtrack_enabled",
        pl.get("backtrack_enabled"),
    )
