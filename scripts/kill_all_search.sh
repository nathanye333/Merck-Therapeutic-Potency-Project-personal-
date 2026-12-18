#!/usr/bin/env bash
# Kill meta / SAR / vina / log watchers from this campaign.
set -euo pipefail
cd "$(dirname "$0")/.."
pkill -f meta_campaign_loop.py 2>/dev/null || true
pkill -f qed_first_sar_champ.py 2>/dev/null || true
pkill -f watch_and_nudge.sh 2>/dev/null || true
pkill -f watch_f2_qed_pen_hit.sh 2>/dev/null || true
pkill -f 'tail -.*f2_qed_pen' 2>/dev/null || true
pkill -f vina_linux 2>/dev/null || true
sleep 1
pkill -9 -f meta_campaign_loop.py 2>/dev/null || true
pkill -9 -f qed_first_sar_champ.py 2>/dev/null || true
pkill -9 -f vina_linux 2>/dev/null || true
echo "remaining:"
pgrep -af 'meta_campaign_loop|qed_first_sar|vina_linux|watch_.*f2_qed' || echo "(none)"
