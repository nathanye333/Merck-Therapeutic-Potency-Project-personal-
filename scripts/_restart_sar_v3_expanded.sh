#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate

python scripts/_expand_sar_v3_queue.py

pkill -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v3' 2>/dev/null || true
pkill -f '_wait_parent_sar_v3_wake' 2>/dev/null || true
sleep 2

# Keep any completed v3 docks via result cache in docking/ subdirs
nohup python scripts/dock_smiles_queue.py \
  --queue scripts/outputs/parent_sar_v3/queue.json \
  --out-dir scripts/outputs/parent_sar_v3 \
  --workers 3 \
  >> logs/parent_sar_v3_dock.log 2>&1 < /dev/null &
echo "sar_v3_pid=$!"

nohup bash scripts/_wait_parent_sar_v3_wake.sh >> logs/parent_sar_v3_wake.log 2>&1 < /dev/null &
echo "sar_v3_wake_pid=$!"
sleep 2
tail -n 5 logs/parent_sar_v3_dock.log || true
pgrep -af 'parent_sar_v3' || true
