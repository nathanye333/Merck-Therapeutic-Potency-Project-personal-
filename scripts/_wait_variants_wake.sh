#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
while pgrep -f 'scripts/dock_smiles_queue.py' >/dev/null; do
  sleep 30
done
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"Conservative MolOpt variant dock finished. Score f2_qed_pen, inject any improvement over -11.107 into seeds, and nudge/relaunch toward -11.5.","event":"molopt_variants_dock_done"}'
