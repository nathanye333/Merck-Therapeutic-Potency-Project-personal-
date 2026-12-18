#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
while pgrep -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v5' >/dev/null; do
  sleep 25
done
[[ -s scripts/outputs/parent_sar_v5/results.jsonl ]] || { echo empty; exit 1; }
python scripts/_inject_parent_sar_partial.py
python scripts/_tmp_score_all_now.py
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"parent_sar_v5 deepen docks finished. Inject/score. If f<=-11.5 stop; else continue. Live best was -11.427 needing dock~-13.7.","event":"parent_sar_v5_scored"}'
