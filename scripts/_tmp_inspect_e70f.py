#!/usr/bin/env python3
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

run = Path("runs/team_f2_qed_pen_v3h2_e70f823c667e")
print("listing top:")
for p in sorted(run.iterdir()):
    print(" ", p.name, "dir" if p.is_dir() else p.stat().st_size)

dbs = list(run.rglob("*.db"))
print("dbs", dbs)
for db in dbs[:3]:
    con = sqlite3.connect(db)
    tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    print(db.name, tables)
    if "stages" in tables:
        rows = con.execute(
            "SELECT round_id, name, status FROM stages ORDER BY rowid DESC LIMIT 30"
        ).fetchall()
        for r in rows:
            print(" ", r)
    con.close()
