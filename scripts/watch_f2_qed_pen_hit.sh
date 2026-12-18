#!/usr/bin/env bash
# Poll until meta dies or seeds best hits soft target. Avoids flaky OneDrive tail -F.
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
LOG="${1:-logs/f2_qed_pen_v3e_meta.log}"
TARGET="${2:--12.5}"
INTERVAL="${3:-180}"

best_score() {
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

BEST0=$(best_score)
echo "watch_start best=$BEST0 target=$TARGET pid=$(pgrep -f meta_campaign_loop.py | head -1) log=$LOG"

while true; do
  sleep "$INTERVAL"
  if ! pgrep -f meta_campaign_loop.py >/dev/null; then
    echo "AGENT_WAKE meta_dead $(date -Is) best=$(best_score)"
    exit 0
  fi
  BEST=$(best_score)
  echo "tick $(date -Is) best=$BEST"
  python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) <= float(sys.argv[2]) else 1)" "$BEST" "$TARGET" \
    && echo "AGENT_WAKE hit_target best=$BEST" && exit 0
  if grep -E -q 'Meta stopped|Campaign complete|soft_threshold met|Hit soft' "$LOG" 2>/dev/null; then
    echo "AGENT_WAKE meta_log_done best=$BEST"
    exit 0
  fi
done
