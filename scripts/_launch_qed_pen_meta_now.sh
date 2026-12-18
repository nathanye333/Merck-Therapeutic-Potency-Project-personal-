#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
mkdir -p logs

pkill -f meta_campaign_loop.py 2>/dev/null || true
pkill -f watch_v3h_meta_wake.sh 2>/dev/null || true
pkill -f watch_f2_qed_pen_hit.sh 2>/dev/null || true
# keep any in-flight docks only if same queue; otherwise restart cleanly
pkill -f 'scripts/dock_smiles_queue.py' 2>/dev/null || true
sleep 1

: > logs/f2_qed_pen_v3h_meta.log

nohup python scripts/dock_smiles_queue.py \
  --queue scripts/outputs/molopt_qed_lift_v2/queue.json \
  --out-dir scripts/outputs/molopt_qed_lift_v2 \
  --workers 4 \
  >> logs/molopt_qed_lift_v2_dock.log 2>&1 < /dev/null &
echo "dock_pid=$!"

nohup python scripts/meta_campaign_loop.py \
  --config configs/team-planner-critic-f2-qed-pen.json \
  --rounds 6 --trials 3 --env-file .env --interrupt-rsi 4 \
  >> logs/f2_qed_pen_v3h_meta.log 2>&1 < /dev/null &
echo "meta_pid=$!"

nohup bash scripts/watch_v3h_meta_wake.sh logs/f2_qed_pen_v3h_meta.log -11.5 180 \
  >> logs/f2_qed_pen_v3h_watch.log 2>&1 < /dev/null &
echo "watch_pid=$!"

nohup bash scripts/_wait_qed_lift_wake.sh \
  >> logs/qed_lift_v2_wake.log 2>&1 < /dev/null &
echo "qed_wake_pid=$!"

nohup bash -c 'sleep 7200; echo "AGENT_LOOP_WAKE_qed_pen {\"prompt\":\"2h plateau check. Live best was -11.107. Read meta log + qed_lift_v2 docks; if no improvement pull/adjust MolOpt seeds and nudge toward -11.5.\",\"event\":\"qed_pen_seed_fallback\"}"' \
  >> logs/f2_qed_pen_v3h_2h_wake.log 2>&1 < /dev/null &
echo "wake2h_pid=$!"

sleep 4
echo "--- processes ---"
pgrep -af 'meta_campaign_loop|dock_smiles_queue|watch_v3h_meta|sleep 7200|_wait_qed' || true
echo "--- meta head ---"
head -n 40 logs/f2_qed_pen_v3h_meta.log || true
echo "--- dock head ---"
head -n 20 logs/molopt_qed_lift_v2_dock.log || true
