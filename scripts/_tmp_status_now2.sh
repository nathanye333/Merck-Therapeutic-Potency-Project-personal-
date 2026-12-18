#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
echo "=== procs ==="
ps -o pid,pcpu,etime,cmd -p 1691 2>/dev/null || echo "meta 1691 gone"
pgrep -af 'meta_campaign_loop|dock_smiles_queue|watch_v3h|sleep 7200' || true
pgrep -af 'python -m workflow_controller|workflow_controller.__main__' || true
echo "=== meta log lines ==="
wc -l logs/f2_qed_pen_v3h_meta.log
tail -n 80 logs/f2_qed_pen_v3h_meta.log
echo "=== runs ==="
ls -lt runs | head -6
echo "=== sar dock ==="
tail -n 12 logs/parent_sar_v1_dock.log || true
