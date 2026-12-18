#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
mkdir -p logs

pkill -f meta_campaign_loop.py 2>/dev/null || true
sleep 1

# Preserve curated live-focus seeds; skip slow/clobbering preflight.
: > logs/f2_qed_pen_v3h_meta.log
nohup python scripts/meta_campaign_loop.py \
  --config configs/team-planner-critic-f2-qed-pen.json \
  --rounds 6 --trials 3 --env-file .env --interrupt-rsi 4 \
  --no-refresh-seeds --no-harvest-archive \
  >> logs/f2_qed_pen_v3h_meta.log 2>&1 < /dev/null &
echo "meta_pid=$!"

# Ensure watcher is up
if ! pgrep -f watch_v3h_meta_wake.sh >/dev/null; then
  nohup bash scripts/watch_v3h_meta_wake.sh logs/f2_qed_pen_v3h_meta.log -11.5 180 \
    >> logs/f2_qed_pen_v3h_watch.log 2>&1 < /dev/null &
  echo "watch_pid=$!"
fi

sleep 5
pgrep -af meta_campaign_loop || true
head -n 50 logs/f2_qed_pen_v3h_meta.log || true
