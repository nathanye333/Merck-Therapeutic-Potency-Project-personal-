#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
while pgrep -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v3' >/dev/null; do
  sleep 20
done
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"parent_sar_v3 QED-micro docks finished. Live best was -11.427 (need -11.5). Score/inject; if hit stop; else keep nudging.","event":"parent_sar_v3_dock_done"}'
