#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
# kill prior watchers/heartbeats for this campaign only
pkill -f 'watch_v3h_meta_wake.sh logs/f2_qed_pen_v3h_meta.log' 2>/dev/null || true
pkill -f 'AGENT_LOOP_WAKE_qed_pen' 2>/dev/null || true
sleep 1
nohup bash scripts/watch_v3h_meta_wake.sh logs/f2_qed_pen_v3h_meta.log -11.5 180 \
  > logs/f2_qed_pen_v3h_wake.out 2>&1 < /dev/null &
echo "watch_pid=$!"
nohup bash -c 'sleep 900; printf "%s\n" "AGENT_LOOP_WAKE_qed_pen {\"prompt\":\"Heartbeat: check v3h ablation vs -11.5. If dead/plateaued, diagnose; check high_qed fill + operator counts before raising floors/crossover.\",\"event\":\"heartbeat\"}"' \
  > logs/f2_qed_pen_v3h_hb.out 2>&1 < /dev/null &
echo "hb_pid=$!"
