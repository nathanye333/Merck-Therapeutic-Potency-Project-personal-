#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
ps -ef | grep -E 'meta_campaign_loop|watch_v3h' | grep -v grep | awk '{print $2,$8,$9,$10}' | head -6 || echo NONE
python3 -c "import json;e=sorted([x for x in json.load(open('configs/seeds-f2-qed-pen.json'))['roles']['elite'] if x.get('score_is_objective')],key=lambda x:x['score']); print('seed',round(e[0]['score'],4))"
RUN=$(ls -td runs/team_f2_qed_pen_v3h2* 2>/dev/null | head -1)
echo "RUN=$RUN"
python3 - <<PY
import sqlite3
from pathlib import Path
run=Path("$RUN"); print(run.name)
con=sqlite3.connect(f'file:{run/"state.sqlite"}?mode=ro', uri=True)
rows=con.execute('select id,status from rounds order by id').fetchall()
print('n',len(rows),'last',rows[-8:])
con.close()
PY
grep -E 'NEW ROUND  team_f2_qed_pen_v3h2_meta_t02|best f=F2\+10\(1-QED\) in run|RSI interrupt|REVERT|Meta stopped|Meta trial' logs/f2_qed_pen_v3h_meta.log | tail -18
echo '=== TAIL ==='
tail -n 10 logs/f2_qed_pen_v3h_meta.log
