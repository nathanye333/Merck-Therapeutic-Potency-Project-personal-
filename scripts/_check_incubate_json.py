import json
from pathlib import Path

for name in (
    "configs/team-planner-critic-f2-qed-pen-ablation-no-molopt.json",
    "configs/team-planner-critic-f2-qed-pen.json",
):
    d = json.loads(Path(name).read_text(encoding="utf-8"))
    pl = d["planner"]
    print(
        name,
        pl["incubate_enabled"],
        pl["incubate_reserved_local_seats"],
        pl["lineage_rsi_half_life"],
    )
