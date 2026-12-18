import json
from pathlib import Path

req = json.loads(
    Path("runs/team_f2_qed_pen_v3h2_bf090c5c7271/round_003/planner_request.json").read_text()
)
print("dockstring_seed_picks", req.get("dockstring_seed_picks"))
print("plateau_reseed", req.get("plateau_reseed"), "basin", req.get("cluster_basin_reseed"))
elites = req.get("elite_pool") or []
print("elite_n", len(elites))
for e in elites[:5]:
    print(e.get("dock"), (e.get("smiles") or "")[:70])
bt = req.get("backtrack_pool") or []
print("backtrack_n", len(bt))
for e in bt[:5]:
    if isinstance(e, dict):
        print(" bt", e.get("dock"), (e.get("smiles") or "")[:70])
