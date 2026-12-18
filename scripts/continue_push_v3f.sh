#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate

python scripts/inject_sar_near_hits.py

if ! pgrep -f meta_campaign_loop.py >/dev/null; then
  echo "meta dead — relaunching v3f"
  nohup python scripts/meta_campaign_loop.py \
    --config configs/team-planner-critic-f2-qed-pen.json \
    --rounds 40 --trials 16 --env-file .env --interrupt-rsi 12 \
    >> logs/f2_qed_pen_v3f_meta.log 2>&1 < /dev/null &
  echo "meta_pid=$!"
else
  echo "meta alive: $(pgrep -af meta_campaign_loop.py)"
fi

if pgrep -f 'qed_first_sar_champ.py' >/dev/null; then
  echo "SAR already running"
else
  nohup python scripts/qed_first_sar_champ.py \
    --out-dir scripts/outputs/qed_first_sar_champ_w2 \
    --dock-top 64 --workers 4 --qed-floor 0.68 --n-enum 160 \
    >> logs/qed_first_sar_champ_w2.log 2>&1 < /dev/null &
  echo "sar_w2_pid=$!"
fi

sleep 2
pgrep -af 'meta_campaign_loop|qed_first_sar' || true
ls -1dt runs/team_f2_qed_pen_v3f* 2>/dev/null | head -2
tail -n 8 logs/f2_qed_pen_v3f_meta.log || true
tail -n 12 logs/qed_first_sar_champ_w2.log || true
