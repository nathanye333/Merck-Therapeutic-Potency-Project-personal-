#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
while pgrep -f 'scripts/dock_smiles_queue.py' >/dev/null; do
  sleep 20
done
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"MolOpt live redock finished. Apply live scores to seeds, point dock_seed_baseline at best live parent, and relaunch/nudge campaign toward -11.5.","event":"molopt_live_redock_done"}'
