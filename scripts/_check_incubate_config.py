from pathlib import Path

from workflow_controller.__main__ import load_config

for name in (
    "configs/team-planner-critic-f2-qed-pen-ablation-no-molopt.json",
    "configs/team-planner-critic-f2-qed-pen.json",
):
    cfg = load_config(Path(name))
    pl = cfg["planner"]
    print(
        name,
        pl.get("incubate_enabled"),
        pl.get("incubate_reserved_local_seats"),
        pl.get("lineage_rsi_half_life"),
    )
