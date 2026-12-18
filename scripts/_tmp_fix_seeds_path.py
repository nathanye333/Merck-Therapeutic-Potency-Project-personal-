import json
from pathlib import Path

base = Path("configs/team-planner-critic-f2-qed-pen.json")
meta = Path(
    "configs/meta_trials/team_f2_qed_pen_v3h2_meta_interrupt_trial_t03_5468d625_7006bb7d_from_interrupt_trial_t03_5468d625_restart_b5610d5f.json"
)

d = json.loads(base.read_text())
d["round"]["seeds_file"] = "seeds-f2-qed-pen.json"
d["analysis"]["seed_scores_file"] = "seeds-f2-qed-pen.json"
d["round"].pop("seeds", None)
d["round"]["dock_seed_baseline"] = False
base.write_text(json.dumps(d, indent=2) + "\n")
print("base ok")

d = json.loads(meta.read_text())
d["round"]["seeds_file"] = "../seeds-f2-qed-pen.json"
d["analysis"]["seed_scores_file"] = "../seeds-f2-qed-pen.json"
d["round"].pop("seeds", None)
d["round"]["dock_seed_baseline"] = False
meta.write_text(json.dumps(d, indent=2) + "\n")
print("meta ok", d["round"]["seeds_file"], d["analysis"]["seed_scores_file"])
