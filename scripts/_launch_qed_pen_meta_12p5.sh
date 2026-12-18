#!/usr/bin/env bash
# Launch f2_qed_pen meta toward soft_threshold -12.5 with offline SAR enabled.
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
mkdir -p logs

pkill -f meta_campaign_loop.py 2>/dev/null || true
pkill -f watch_v3h_meta_wake.sh 2>/dev/null || true
pkill -f watch_f2_qed_pen_hit.sh 2>/dev/null || true
sleep 1

: > logs/f2_qed_pen_v3h_meta.log

# Preserve live-focus elites (incl. -12.231); meta may still offline_wave + promote.
nohup python scripts/meta_campaign_loop.py \
  --config configs/team-planner-critic-f2-qed-pen.json \
  --rounds 40 --trials 12 --env-file .env --interrupt-rsi 8 \
  --no-refresh-seeds \
  >> logs/f2_qed_pen_v3h_meta.log 2>&1 < /dev/null &
echo "meta_pid=$!"

nohup bash scripts/watch_v3h_meta_wake.sh logs/f2_qed_pen_v3h_meta.log -12.5 180 \
  >> logs/f2_qed_pen_v3h_watch.log 2>&1 < /dev/null &
echo "watch_pid=$!"

nohup bash scripts/watch_f2_qed_pen_hit.sh logs/f2_qed_pen_v3h_meta.log -12.5 120 \
  >> logs/f2_qed_pen_HIT_watch.log 2>&1 < /dev/null &
echo "hit_watch_pid=$!"

sleep 5
echo "--- processes ---"
pgrep -af 'meta_campaign_loop|watch_v3h_meta|watch_f2_qed_pen_hit' || true
echo "--- soft_threshold ---"
python -c "import json; print(json.load(open('configs/team-planner-critic-f2-qed-pen.json'))['planner']['soft_threshold'])"
echo "--- meta head ---"
head -n 50 logs/f2_qed_pen_v3h_meta.log || true
