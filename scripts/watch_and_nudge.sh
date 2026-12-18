#!/usr/bin/env bash
# Poll for hit / meta death / run plateau; print AGENT_WAKE lines for the agent.
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
LOG="${1:-logs/f2_qed_pen_v3f_meta.log}"
TARGET="${2:--11.5}"
INTERVAL="${3:-120}"
# wake if run-best stalls this many completed rounds without beating seed best
PLATEAU_ROUNDS="${4:-3}"

best_seed() {
  python3 - <<'PY'
import json
e=[x for x in json.load(open("configs/seeds-f2-qed-pen.json"))["roles"]["elite"] if x.get("score_is_objective")]
print(min(x["score"] for x in e))
PY
}

run_best_and_rounds() {
  python3 - <<'PY'
import json, re
from pathlib import Path
log = Path("logs/f2_qed_pen_v3f_meta.log")
text = log.read_text(errors="replace") if log.exists() else ""
# also check v3e if v3f empty of rounds
vals = [float(m.group(1)) for m in re.finditer(
    r"best f=F2\+10\(1-QED\) in run\s+│\s+(-?\d+\.\d+)", text)]
rounds = len(re.findall(r"NEW ROUND\s+team_f2_qed_pen_v3f", text)) + len(
    re.findall(r"NEW EXPERIMENT\s+team_f2_qed_pen_v3f", text))
rb = min(vals) if vals else None
print(f"{rb if rb is not None else 'None'} {rounds}")
PY
}

SEED=$(best_seed)
echo "watch_start seed_best=$SEED target=$TARGET log=$LOG interval=$INTERVAL"
LAST_IMPROVE_ROUND=0
LAST_BEST="None"

while true; do
  sleep "$INTERVAL"
  if ! pgrep -f meta_campaign_loop.py >/dev/null; then
    echo "AGENT_WAKE meta_dead $(date -Is) seed_best=$(best_seed)"
    exit 0
  fi
  SEED=$(best_seed)
  read -r RUNB ROUNDS <<<"$(run_best_and_rounds)"
  echo "tick $(date -Is) seed=$SEED run_best=$RUNB rounds=$ROUNDS"

  python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) <= float(sys.argv[2]) else 1)" "$SEED" "$TARGET" \
    && echo "AGENT_WAKE hit_target seed_best=$SEED" && exit 0

  if [[ "$RUNB" != "None" ]]; then
    if [[ "$LAST_BEST" == "None" ]] || python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) < float(sys.argv[2]) - 1e-6 else 1)" "$RUNB" "$LAST_BEST"; then
      LAST_BEST="$RUNB"
      LAST_IMPROVE_ROUND="$ROUNDS"
    fi
    STALL=$((ROUNDS - LAST_IMPROVE_ROUND))
    # plateau vs seed: run not beating seed AND stalled
    BEATS_SEED=0
    python3 -c "import sys; sys.exit(0 if float(sys.argv[1]) < float(sys.argv[2]) - 1e-4 else 1)" "$RUNB" "$SEED" && BEATS_SEED=1 || true
    if [[ "$STALL" -ge "$PLATEAU_ROUNDS" && "$BEATS_SEED" -eq 0 ]]; then
      echo "AGENT_WAKE plateau run_best=$RUNB seed=$SEED stall_rounds=$STALL $(date -Is)"
      exit 0
    fi
  fi

  if grep -E -q 'Meta stopped|Campaign complete|soft_threshold met|Hit soft' "$LOG" 2>/dev/null; then
    echo "AGENT_WAKE meta_log_done seed_best=$SEED"
    exit 0
  fi
done
