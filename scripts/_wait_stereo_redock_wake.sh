#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
while pgrep -f 'scripts/dock_smiles_queue.py' >/dev/null; do
  sleep 20
done
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"Stereo-fixed MolOpt parent redock finished. Update seed scores; if any f<=-11.5 stop; else confirm in-campaign force-dock of eligible stereo parents and nudge toward -11.5.","event":"molopt_stereo_redock_done"}'
