#!/usr/bin/env bash
set -euo pipefail
cd /mnt/c/Users/yenat/OneDrive/Documents/GitHub/Merck_Therapeutic_Potency_Project
pgrep -af "meta_campaign|watch_v3h" || true
source .venv/bin/activate
python - <<'PY'
import json
cfg=json.load(open("configs/team-planner-critic-f2-qed-pen.json"))
p=cfg["planner"]
print("run_id", cfg["round"]["run_id"])
print("global_backtrack", p.get("global_backtrack"))
print("tool_parent_qed_floor", p.get("tool_parent_qed_floor"))
print("qed_niche_floor", p.get("qed_niche_floor"))
print("crossover_n", p.get("crossover_n"))
PY
