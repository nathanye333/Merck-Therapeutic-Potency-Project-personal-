#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
echo "=== children of meta ==="
pstree -p 1691 2>/dev/null || ps --forest -g $(ps -o sid= -p 1691) -o pid,ppid,pcpu,etime,cmd 2>/dev/null || true
pgrep -P 1691 -a || true
echo "=== locks ==="
find runs -name '.run.lock' -mtime -1 2>/dev/null | head
echo "=== meta open files sample ==="
ls -l /proc/1691/fd 2>/dev/null | head -40
echo "=== cwd ==="
readlink /proc/1691/cwd || true
echo "=== recent meta trials configs ==="
ls -lt configs/meta_trials 2>/dev/null | head -10
echo "=== wait 90s ==="
sleep 90
echo "=== after wait ==="
wc -l logs/f2_qed_pen_v3h_meta.log
tail -n 40 logs/f2_qed_pen_v3h_meta.log
ls -lt runs | head -5
pgrep -P 1691 -a || true
tail -n 8 logs/parent_sar_v1_dock.log || true
