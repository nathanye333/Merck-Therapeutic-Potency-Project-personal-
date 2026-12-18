import json
import shutil
from pathlib import Path

root = Path(__file__).resolve().parents[1]
src = root / "configs" / "seeds-f2-qed-pen.json"
dst = root / "configs" / "seeds-f2-qed-pen-live-focus.json"
payload = json.loads(src.read_text(encoding="utf-8"))
elites = [
    x
    for x in payload["roles"]["elite"]
    if x.get("score_is_objective")
    and "live_dockstring_redock" in str(x.get("score_source"))
]
elites = sorted(elites, key=lambda x: x["score"])[:5]
payload["roles"] = {"elite": elites, "diverse": [], "murcko": []}
payload["warnings"] = [
    f"Focused to top {len(elites)} LIVE-redocked MolOpt elites for local SAR toward -11.5."
]
payload["pools"] = {"live_focus": {"selected": len(elites), "threshold": -11.5}}
dst.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
print("wrote", dst)
for e in elites:
    print(round(e["score"], 4), e["smiles"][:70])

meta = root / "configs" / "meta_trials" / (
    "team_f2_qed_pen_v3h2_meta_interrupt_trial_t03_5468d625_7006bb7d_"
    "from_interrupt_trial_t03_5468d625_restart_b5610d5f.json"
)
base = root / "configs" / "team-planner-critic-f2-qed-pen.json"
for p, seeds_rel, scores_rel in [
    (base, "seeds-f2-qed-pen-live-focus.json", "seeds-f2-qed-pen-live-focus.json"),
    (meta, "../seeds-f2-qed-pen-live-focus.json", "../seeds-f2-qed-pen-live-focus.json"),
]:
    d = json.loads(p.read_text(encoding="utf-8"))
    d["round"].pop("seeds", None)
    d["round"]["seeds_file"] = seeds_rel
    d["round"]["dock_seed_baseline"] = False
    d["analysis"]["seed_scores_file"] = scores_rel
    d["selection"]["mode_allocation"] = {"local": 0.75, "explore": 0.25}
    d["planner"]["objective_prompt"] = (
        "QED-pen f<=-11.5. ONLY LOCAL SAR on the 5 LIVE MolOpt parents "
        "(best f=-11.107, docks -12.7 to -13.2). Prefer aza/halo/enum on those "
        "exact chemotypes; do not reseed to Me-cyclohexyl -10.45 lineage. "
        "Keep QED>=0.78. Cap BRICS."
    )
    d["planner"]["max_locals_on_leader_scaffold"] = 16
    d["planner"]["crossover_n"] = 48
    d["planner"]["enum_edits_n"] = 96
    p.write_text(json.dumps(d, indent=2) + "\n", encoding="utf-8")
    print("config", p.name)
