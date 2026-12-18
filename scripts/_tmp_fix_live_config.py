import json
from pathlib import Path

prompt = (
    "QED-pen f<=-11.5. LIVE-validated MolOpt parents in seeds (best f=-11.107). "
    "LOCAL SAR on quinazoline-like Cc1cc(C2=NC3... dock=-13.1 QED~0.80) and "
    "pyrimidone-amide CC1=NC(NC(=O)... dock=-12.7 QED~0.84). "
    "F2-DEEPEN without QED<0.78; aza/halo/enum. Cap BRICS. Reject QED<0.55."
)
paths = [
    Path("configs/team-planner-critic-f2-qed-pen.json"),
    Path(
        "configs/meta_trials/team_f2_qed_pen_v3h2_meta_interrupt_trial_t03_5468d625_7006bb7d_from_interrupt_trial_t03_5468d625_restart_b5610d5f.json"
    ),
]
for p in paths:
    d = json.loads(p.read_text())
    r = d.setdefault("round", {})
    r.pop("seeds", None)
    r["seeds_file"] = "seeds-f2-qed-pen.json"
    r["dock_seed_baseline"] = False
    d.setdefault("analysis", {})["seed_scores_file"] = "seeds-f2-qed-pen.json"
    d.setdefault("selection", {})["mode_allocation"] = {"local": 0.65, "explore": 0.35}
    d.setdefault("planner", {})
    d["planner"]["objective_prompt"] = prompt
    d["planner"]["max_locals_on_leader_scaffold"] = 12
    d["planner"]["high_qed_leader_dock_slots"] = 16
    d["analysis"]["success_score_threshold"] = -11.0
    d["analysis"]["elite_score_threshold"] = -10.5
    p.write_text(json.dumps(d, indent=2) + "\n")
    print("ok", p.name)
