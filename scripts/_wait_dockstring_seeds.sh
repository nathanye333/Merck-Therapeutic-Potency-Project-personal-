#!/usr/bin/env bash
set -euo pipefail
ROOT="/mnt/c/Users/yenat/OneDrive/Documents/GitHub/Merck_Therapeutic_Potency_Project"
OUT="$ROOT/configs/seeds-f2-qed-pen-dockstring-only.json"
for i in $(seq 1 40); do
  if [[ -f "$OUT" ]]; then
    echo "DONE"
    ls -la "$OUT"
    exit 0
  fi
  if ! pgrep -f "select_f2_qed_pen_seeds.py --out" >/dev/null; then
    echo "EXITED_NO_FILE"
    exit 1
  fi
  echo "waiting_$i"
  sleep 15
done
echo "TIMEOUT"
exit 1
