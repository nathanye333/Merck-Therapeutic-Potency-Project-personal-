#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
chmod +x scripts/_resume_ablation_fresh_meta.sh
nohup bash scripts/_resume_ablation_fresh_meta.sh >/dev/null 2>&1 &
echo "PID=$!"
sleep 3
pgrep -af run_rounds.py || true
pgrep -af meta_campaign_loop.py || true
pgrep -af _resume_ablation_fresh_meta || true
ls -t logs/ablation_fresh_meta_resume_*.log 2>/dev/null | head -1
