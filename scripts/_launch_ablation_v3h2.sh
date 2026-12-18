#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate

python - <<'PY'
from meta_harness.patch import validate_auto_patch
print(validate_auto_patch({"planner": {"crossover_n": 24.0}}))
PY

pkill -f meta_campaign_loop.py 2>/dev/null || true
sleep 1
mkdir -p logs
: > logs/f2_qed_pen_v3h_meta.log

nohup python scripts/meta_campaign_loop.py \
  --config configs/team-planner-critic-f2-qed-pen.json \
  --rounds 6 --trials 3 --env-file .env --interrupt-rsi 4 \
  --no-refresh-seeds --no-harvest-archive \
  >> logs/f2_qed_pen_v3h_meta.log 2>&1 < /dev/null &
echo "meta_pid=$!"
sleep 5
pgrep -af meta_campaign_loop || true
echo "--- log ---"
head -n 40 logs/f2_qed_pen_v3h_meta.log || true
