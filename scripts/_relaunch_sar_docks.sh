#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
mkdir -p logs

# Resume incomplete offline SAR docks (cached mol_* results are reused).
pkill -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_' 2>/dev/null || true
sleep 1

nohup python scripts/dock_smiles_queue.py \
  --queue scripts/outputs/parent_sar_v2/queue.json \
  --out-dir scripts/outputs/parent_sar_v2 \
  --workers 2 \
  >> logs/parent_sar_v2_dock.log 2>&1 < /dev/null &
echo "v2=$!"

nohup python scripts/dock_smiles_queue.py \
  --queue scripts/outputs/parent_sar_v3b/queue.json \
  --out-dir scripts/outputs/parent_sar_v3b \
  --workers 3 \
  >> logs/parent_sar_v3b_dock.log 2>&1 < /dev/null &
echo "v3b=$!"

# ensure waiter
if ! pgrep -f '_wait_score_v3b.sh' >/dev/null; then
  nohup bash scripts/_wait_score_v3b.sh >> logs/parent_sar_v3b_wake.log 2>&1 < /dev/null &
  echo "wait=$!"
fi

sleep 3
pgrep -af 'dock_smiles_queue.py' || true
tail -n 3 logs/parent_sar_v2_dock.log || true
tail -n 3 logs/parent_sar_v3b_dock.log || true
