import os
import subprocess
from pathlib import Path

root = Path(__file__).resolve().parents[1]
dock = root / "scripts" / "outputs" / "molopt_live_redock" / "docking"
print("dirs", sorted(p.name for p in dock.glob("mol_*")) if dock.exists() else None)
if dock.exists():
    for p in sorted(dock.glob("mol_*")):
        if (p / "result.json").is_file():
            status = "OK"
        elif (p / "error.txt").is_file():
            status = "ERR"
        else:
            status = "RUNNING"
        print(p.name, status)
proc = subprocess.run(
    ["pgrep", "-af", "dock_smiles_queue|vina|AutoDock"],
    capture_output=True,
    text=True,
)
print("procs:\n" + (proc.stdout or "NONE"))
results = root / "scripts" / "outputs" / "molopt_live_redock" / "results.jsonl"
print("results_lines", sum(1 for _ in results.open()) if results.exists() else 0)
