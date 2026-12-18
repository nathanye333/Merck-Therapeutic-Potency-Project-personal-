#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
while pgrep -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v1' >/dev/null; do
  sleep 20
done
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"parent_sar_v1 docks finished. Score f2_qed_pen; inject any beat of -11.107; if hit <=-11.5 stop; else nudge meta/config toward -11.5.","event":"parent_sar_v1_dock_done"}'
