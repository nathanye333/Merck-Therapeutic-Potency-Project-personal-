#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
while pgrep -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v2' >/dev/null; do
  sleep 20
done
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"parent_sar_v2 docks finished. Score/inject; if f<=-11.5 stop; else continue nudge. Current live best should be >= -11.148 from v1.","event":"parent_sar_v2_dock_done"}'
