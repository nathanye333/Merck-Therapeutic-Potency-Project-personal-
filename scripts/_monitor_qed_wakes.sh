#!/usr/bin/env bash
# Emit AGENT_LOOP_WAKE lines from known wake logs so the IDE can notify the agent.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p logs
touch logs/f2_qed_pen_v3h_watch.log logs/parent_sar_v1_wake.log logs/parent_sar_v2_wake.log logs/f2_qed_pen_v3h_2h_wake.log logs/qed_lift_v2_wake.log

# Poll files (OneDrive-safe; avoid tail -F)
seen_tmp=$(mktemp)
trap 'rm -f "$seen_tmp"' EXIT

while true; do
  for f in logs/f2_qed_pen_v3h_watch.log logs/parent_sar_v1_wake.log logs/parent_sar_v2_wake.log logs/f2_qed_pen_v3h_2h_wake.log logs/qed_lift_v2_wake.log; do
    [[ -f "$f" ]] || continue
    while IFS= read -r line; do
      case "$line" in
        *AGENT_LOOP_WAKE_qed_pen*)
          key=$(printf '%s' "$line" | cksum | awk '{print $1}')
          if ! grep -qx "$key" "$seen_tmp" 2>/dev/null; then
            echo "$key" >> "$seen_tmp"
            echo "$line"
          fi
          ;;
      esac
    done < "$f"
  done
  # also surface meta death quickly
  if ! pgrep -f meta_campaign_loop.py >/dev/null; then
    key=meta_dead_$(date +%Y%m%d%H)
    if ! grep -qx "$key" "$seen_tmp" 2>/dev/null; then
      echo "$key" >> "$seen_tmp"
      best=$(python3 - <<'PY'
import json
e=[x for x in json.load(open("configs/seeds-f2-qed-pen.json"))["roles"]["elite"] if x.get("score_is_objective")]
print(min(float(x["score"]) for x in e) if e else 0.0)
PY
)
      echo "AGENT_LOOP_WAKE_qed_pen {\"prompt\":\"Meta dead. Diagnose logs/f2_qed_pen_v3h_meta.log and latest runs; apply bounded edits; relaunch toward -11.5. Current best=$best\",\"event\":\"meta_dead\",\"best\":$best}"
    fi
  fi
  sleep 30
done
