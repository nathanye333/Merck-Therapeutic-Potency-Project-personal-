#!/usr/bin/env bash
# Event watcher for meta-agent loop: wake on hit / meta death / soft stop / long stall.
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
LOG="${1:-logs/f2_qed_pen_v3h_meta.log}"
TARGET="${2:--12.5}"
INTERVAL="${3:-180}"

best_seed() {
  python3 - <<'PY'
import json
from pathlib import Path
for path in (
    "configs/seeds-f2-qed-pen-live-focus.json",
    "configs/seeds-f2-qed-pen.json",
):
    p = Path(path)
    if not p.is_file():
        continue
    e = [
        x for x in json.load(open(p))["roles"]["elite"]
        if x.get("score_is_objective") or x.get("score") is not None
    ]
    if e:
        print(min(float(x["score"]) for x in e))
        break
else:
    print(0.0)
PY
}

SEED=$(best_seed)
PID=$(pgrep -f meta_campaign_loop.py | head -1 || true)
echo "watch_start best=$SEED target=$TARGET pid=${PID:-none} log=$LOG"
LAST_BEST="$SEED"
STALL_TICKS=0

while true; do
  sleep "$INTERVAL"
  SEED=$(best_seed)
  echo "tick $(date -Is) best=$SEED"

  if python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) <= float(sys.argv[2]) else 1)" "$SEED" "$TARGET"; then
    echo "AGENT_LOOP_WAKE_qed_pen {\"prompt\":\"Goal hit: seed best $SEED <= $TARGET. Confirm molecule and stop meta loop.\",\"event\":\"hit\",\"best\":$SEED}"
    exit 0
  fi

  if ! pgrep -f meta_campaign_loop.py >/dev/null; then
    echo "AGENT_LOOP_WAKE_qed_pen {\"prompt\":\"Meta dead. Diagnose logs/f2_qed_pen_v3h_meta.log and latest runs/team_f2_qed_pen_v3h*; apply bounded edits; relaunch toward -12.5. Current best=$SEED\",\"event\":\"meta_dead\",\"best\":$SEED}"
    exit 0
  fi

  if python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) < float(sys.argv[2]) - 1e-4 else 1)" "$SEED" "$LAST_BEST"; then
    LAST_BEST="$SEED"
    STALL_TICKS=0
  else
    STALL_TICKS=$((STALL_TICKS + 1))
  fi

  # ~30 min stall without seed improvement while meta still running → nudge
  if [[ "$STALL_TICKS" -ge 10 ]]; then
    echo "AGENT_LOOP_WAKE_qed_pen {\"prompt\":\"Seed best stalled at $SEED for ~30m under live meta. Check RSI/proposal state; prefer offline_wave qed_pen_local_sar with meta-picked parents if plateaued. Goal -12.5.\",\"event\":\"stall\",\"best\":$SEED}"
    exit 0
  fi

  if grep -E -q 'Meta stopped|Campaign complete|soft_threshold met|Hit soft|KEEP|REVERT' "$LOG" 2>/dev/null; then
    # only wake on terminal meta messages, not every KEEP mid-loop
    if grep -E -q 'Meta stopped|Campaign complete|soft_threshold met|Hit soft' "$LOG" 2>/dev/null; then
      echo "AGENT_LOOP_WAKE_qed_pen {\"prompt\":\"Meta log reports completion/stop. Review keep/revert, best=$SEED vs -12.5, and continue or stop.\",\"event\":\"meta_log_done\",\"best\":$SEED}"
      exit 0
    fi
  fi
done
