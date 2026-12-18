#!/usr/bin/env bash
cd "$(dirname "$0")/.."
pgrep -af 'dock_smiles_queue|meta_campaign_loop|watch_v3h|_wait_score|_monitor_qed|sleep 7200' || true
ls -lt logs/parent_sar_v*.log 2>/dev/null | head
tail -n 8 logs/parent_sar_v3b_dock.log 2>/dev/null || true
tail -n 5 logs/f2_qed_pen_v3h_meta.log 2>/dev/null || true
