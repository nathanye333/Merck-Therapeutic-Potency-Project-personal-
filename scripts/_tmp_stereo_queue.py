import json
from pathlib import Path

elites = json.loads(Path("configs/seeds-f2-qed-pen-live-focus.json").read_text())[
    "roles"
]["elite"]
out = Path("scripts/outputs/molopt_stereo_redock")
out.mkdir(parents=True, exist_ok=True)
q = [
    {
        "smiles": e["smiles"],
        "qed": e.get("qed"),
        "prior_objective": e.get("score"),
        "role": "stereo_parent",
    }
    for e in elites
]
(out / "queue.json").write_text(json.dumps(q, indent=2) + "\n")
print("queue", len(q))
