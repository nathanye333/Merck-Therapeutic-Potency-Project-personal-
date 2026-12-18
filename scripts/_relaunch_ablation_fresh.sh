#!/usr/bin/env bash
# Kill contaminated ablation meta/wave and start a fresh no-MolOpt series.
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate

echo "Stopping meta + ablation vina …"
pkill -f 'meta_campaign_loop.py.*ablation-no-molopt' 2>/dev/null || true
pkill -f 'meta_campaign_loop.py' 2>/dev/null || true
# Do not merge the in-flight MolOpt-parent wave; leave artifacts for forensics.
sleep 2

mkdir -p logs
: > logs/f2_qed_pen_ablation_meta.log

CFG=configs/team-planner-critic-f2-qed-pen-ablation-no-molopt.json
nohup python scripts/meta_campaign_loop.py \
  --config "$CFG" \
  --rounds 40 --trials 16 --env-file .env --interrupt-rsi 20 \
  --no-refresh-seeds --no-harvest-archive \
  >> logs/f2_qed_pen_ablation_meta.log 2>&1 < /dev/null &
echo "meta_pid=$!"
sleep 4
pgrep -af 'meta_campaign_loop|ablation' || true
echo "--- log head ---"
head -n 50 logs/f2_qed_pen_ablation_meta.log || true
