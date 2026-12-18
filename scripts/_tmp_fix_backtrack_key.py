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
    removed = pl.pop("backtrack_enabled", None)
    # keep valid anti-drift knobs
    pl["global_backtrack"] = False
    pl["backtrack_max_fraction"] = 0.0
    pl["plateau_reseed"] = False
    pl["cluster_basin_reseed"] = False
    pl["brics_replace_enabled"] = False
    p.write_text(json.dumps(d, indent=2) + "\n")
    print(p.name, "removed_backtrack_enabled", removed is not None, "global_backtrack", pl["global_backtrack"])
