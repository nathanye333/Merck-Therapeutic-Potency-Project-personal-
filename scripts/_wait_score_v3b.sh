#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate

# Prefer finishing the critical demethyl queue first; leave meta alone.
while pgrep -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v3b' >/dev/null; do
  sleep 20
  echo "waiting_v3b $(date -Is)"
done

python scripts/_inject_parent_sar_partial.py

python - <<'PY'
import json
from pathlib import Path
from rdkit import Chem
from rdkit.Chem import QED
best=None
hit=False
for path in Path('scripts/outputs').glob('parent_sar_v*/results.jsonl'):
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        r=json.loads(line)
        if r.get('score') is None:
            continue
        m=Chem.MolFromSmiles(r['smiles'])
        if m is None:
            continue
        q=float(QED.qed(m))
        obj=float(r['score'])+10*(1-q)
        if best is None or obj<best[0]:
            best=(obj,float(r['score']),q,r['smiles'],path.parent.name)
        if obj<=-11.5:
            hit=True
            print(f"HIT obj={obj:.4f} dock={float(r['score']):.3f} qed={q:.4f} {r['smiles']}")
print('OVERALL_BEST', best)
print('HIT_FLAG', hit)
live=json.load(open('configs/seeds-f2-qed-pen-live-focus.json'))['roles']['elite']
print('LIVE_BEST', min(float(x['score']) for x in live))
PY

echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"parent_sar_v3b finished and scored. If HIT <=-11.5 confirm and stop meta; else continue from new live best toward -11.5.","event":"parent_sar_v3b_scored"}'
