#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
while pgrep -f 'scripts/dock_smiles_queue.py' >/dev/null; do
  sleep 20
done
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"QED-lift MolOpt variant docks finished. Score f2_qed_pen; inject any beat of -11.107; relaunch/nudge toward -11.5.","event":"molopt_qed_lift_dock_done"}'
