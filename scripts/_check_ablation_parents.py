import json
from pathlib import Path

from meta_harness.propose import (
    _resolve_wave_parent_candidates,
    _wave_parents_from_run_only,
)

cfg_path = Path("configs/team-planner-critic-f2-qed-pen-ablation-no-molopt.json")
cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
print("isolated", _wave_parents_from_run_only(cfg))
runs = sorted(
    Path("runs").glob("team_f2_qed_pen_v3h2_ablation_nomolopt_*"),
    key=lambda p: p.stat().st_mtime,
    reverse=True,
)
run = runs[0] if runs else None
print("run", run.name if run else None)
parents = _resolve_wave_parent_candidates(
    cfg, run_dir=run, config_path=cfg_path, max_n=12
)
print("n_parents", len(parents))
for p in parents[:10]:
    print(
        f"  score={p.get('score')} source={p.get('source')} "
        f"tag={p.get('tag')} {str(p.get('smiles'))[:70]}"
    )
leaked = [p for p in parents if "NC=C2C=C" in str(p.get("smiles"))]
if leaked:
    raise SystemExit(f"MolOpt spiro leaked: {leaked}")
print("OK: no MolOpt spiro in parent pool")
