#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate

python - <<'PY'
import json
from pathlib import Path
from rdkit import Chem
from rdkit.Chem import QED

live = json.loads(Path('configs/seeds-f2-qed-pen-live-focus.json').read_text())['roles']['elite']
best = min(live, key=lambda r: float(r['score']))
obj = float(best['score'])
assert obj <= -11.5, obj
mol = Chem.MolFromSmiles(best['smiles'])
assert mol is not None
q = float(QED.qed(mol))
dock = float(best.get('dock_score'))
recalc = dock + 10*(1-q)
print('CONFIRMED_HIT')
print(f'objective={obj:.6f}')
print(f'dock={dock:.3f}')
print(f'qed={q:.6f}')
print(f'recalc={recalc:.6f}')
print(f'smiles={best["smiles"]}')
print(f'source={best.get("score_source")}')
Path('logs/f2_qed_pen_HIT.json').write_text(json.dumps({
    'objective': obj,
    'dock': dock,
    'qed': q,
    'smiles': best['smiles'],
    'score_source': best.get('score_source'),
    'threshold': -11.5,
}, indent=2) + '\n')
PY

# Stop meta / offline docks / timers — goal reached.
pkill -f meta_campaign_loop.py 2>/dev/null || true
pkill -f 'scripts/dock_smiles_queue.py' 2>/dev/null || true
pkill -f watch_v3h_meta_wake.sh 2>/dev/null || true
pkill -f '_wait_score_v' 2>/dev/null || true
pkill -f '_wait_parent_sar' 2>/dev/null || true
pkill -f '_wait_qed_lift' 2>/dev/null || true
pkill -f 'sleep 7200' 2>/dev/null || true
# leave monitor running briefly to emit final note then it can die
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"GOAL HIT: live f2_qed_pen best <= -11.5. Confirmed in seeds-f2-qed-pen-live-focus.json and logs/f2_qed_pen_HIT.json. Meta stopped.","event":"hit","best":-12.231}' | tee -a logs/f2_qed_pen_v3h_watch.log
sleep 1
pgrep -af 'meta_campaign_loop|dock_smiles_queue' || echo 'stopped_clean'
