#!/usr/bin/env python3
from pathlib import Path
root = Path(__file__).resolve().parents[1]
# controller slots
p = root / "workflow_controller/controller.py"
lines = p.read_text(encoding="utf-8").splitlines()
for i, ln in enumerate(lines, 1):
    if 646 <= i <= 710:
        print(f"{i}:{ln}")
print("==== rules qed lift ====")
p2 = root / "src/strategy_planner/rules.py"
lines2 = p2.read_text(encoding="utf-8").splitlines()
for i, ln in enumerate(lines2, 1):
    if 120 <= i <= 150 or 620 <= i <= 700:
        print(f"{i}:{ln}")
print("==== harvest ====")
p3 = root / "src/strategy_planner/backtrack_archive.py"
lines3 = p3.read_text(encoding="utf-8").splitlines()
for i, ln in enumerate(lines3, 1):
    if 504 <= i <= 560:
        print(f"{i}:{ln}")
