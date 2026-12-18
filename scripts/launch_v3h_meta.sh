#!/usr/bin/env bash
# Launch QED-pen v3h meta campaign + finish SAR dock wave.
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate

mkdir -p logs meta/team_f2_qed_pen_v3h

# clear stale campaign processes
pkill -f meta_campaign_loop.py 2>/dev/null || true
pkill -f qed_first_sar_champ.py 2>/dev/null || true
pkill -f watch_f2_qed_pen_hit.sh 2>/dev/null || true
pkill -f watch_and_nudge.sh 2>/dev/null || true
sleep 1

: > logs/f2_qed_pen_v3h_meta.log

nohup python scripts/meta_campaign_loop.py \
  --config configs/team-planner-critic-f2-qed-pen.json \
  --rounds 40 --trials 16 --env-file .env --interrupt-rsi 12 \
  >> logs/f2_qed_pen_v3h_meta.log 2>&1 < /dev/null &
META_PID=$!
echo "meta_pid=$META_PID"

# finish / refresh SAR dock wave for near-hit injection later
nohup python scripts/qed_first_sar_champ.py \
  --out-dir scripts/outputs/qed_first_sar_champ_w3 \
  --dock-top 64 --workers 4 --qed-floor 0.70 --n-enum 160 \
  >> logs/qed_first_sar_champ_w3.log 2>&1 < /dev/null &
SAR_PID=$!
echo "sar_w3_pid=$SAR_PID"

sleep 3
pgrep -af 'meta_campaign_loop|qed_first_sar' || true
echo "--- meta log head ---"
head -n 40 logs/f2_qed_pen_v3h_meta.log || true
