import json
from pathlib import Path

meta = Path(
    "configs/meta_trials/team_f2_qed_pen_v3h2_meta_interrupt_trial_t03_5468d625_7006bb7d_from_interrupt_trial_t03_5468d625_restart_b5610d5f.json"
)
base = Path("configs/team-planner-critic-f2-qed-pen.json")
for p in (meta, base):
    d = json.loads(p.read_text())
    pl = d.setdefault("planner", {})
    # Kill chemotype drift sources that keep rediscovering -10.455 lineage.
    pl["brics_replace_enabled"] = False
    pl["brics_replace_n"] = 0
    pl["brics_replace_max"] = 0
    pl["high_qed_brics_dock_slots"] = 0
    pl["plateau_reseed"] = False
    pl["cluster_basin_reseed"] = False
    pl["crossover_n"] = 64
    pl["enum_edits_n"] = 64
    pl["enum_edits_max"] = 64
    pl["aza_scan_n"] = 48
    pl["halo_migrate_n"] = 48
    pl["high_qed_min_parent_similarity"] = 0.75
    pl["niche_max_similarity_to_leader"] = 0.55
    pl["max_locals_on_leader_scaffold"] = 20
    pl["objective_prompt"] = (
        "QED-pen f<=-11.5. STRICT local SAR on the 5 LIVE MolOpt parents only "
        "(best f=-11.107). NO BRICS. NO plateau/basin reseed. Prefer aza/halo on "
        "those parents; crossover among them OK. Ban the Cc1cc(F)cc2c1C=NN1 "
        "-10.45 lineage. Keep QED>=0.78."
    )
    d["selection"]["mode_allocation"] = {"local": 0.85, "explore": 0.15}
    p.write_text(json.dumps(d, indent=2) + "\n")
    print("patched", p.name)
    for k in (
        "brics_replace_enabled",
        "plateau_reseed",
        "cluster_basin_reseed",
        "high_qed_min_parent_similarity",
        "aza_scan_n",
        "halo_migrate_n",
    ):
        print(" ", k, pl[k])
