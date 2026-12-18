#!/usr/bin/env python3
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

run = Path("runs/team_f2_qed_pen_v3h2_e70f823c667e")
db = run / "state.sqlite"
con = sqlite3.connect(db)
tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
print("tables", tables)
if "stages" in tables:
    rows = con.execute(
        "SELECT round_id, name, status, length(payload) FROM stages ORDER BY rowid"
    ).fetchall()
    for r in rows:
        print("stage", r)
# find best docks
if "molecules" in tables:
    cols = [r[1] for r in con.execute("PRAGMA table_info(molecules)")]
    print("mol cols", cols)
con.close()

r1 = run / "round_001"
print("round_001:")
for p in sorted(r1.iterdir()) if r1.exists() else []:
    print(" ", p.name, p.stat().st_size if p.is_file() else "dir")
