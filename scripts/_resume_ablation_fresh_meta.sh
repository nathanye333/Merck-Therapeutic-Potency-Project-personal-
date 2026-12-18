#!/usr/bin/env bash
# Resume fresh-ablation meta: finish crashed champion, then meta trials.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT="$(pwd)"
RUN_ID="team_f2_qed_pen_ablation_fresh_v1_7c55f93a65d7"
CFG="configs/team-planner-critic-f2-qed-pen-ablation-fresh.json"
LOG="logs/ablation_fresh_meta_resume_$(date +%Y%m%d_%H%M%S).log"
mkdir -p logs

{
  echo "[$(date -Is)] finish champion rounds 8..40 on ${RUN_ID}"
  PYTHONPATH=src .venv/bin/python scripts/run_rounds.py \
    --config "${CFG}" \
    --run-id "${RUN_ID}" \
    --start-round 8 \
    --rounds 33 \
    --interrupt-rsi 20 \
    --env-file .env \
    || echo "[$(date -Is)] run_rounds exited $? (interrupt or error); continuing to meta"

  echo "[$(date -Is)] meta trials from-run ${RUN_ID}"
  PYTHONPATH=src .venv/bin/python scripts/meta_campaign_loop.py \
    --config "${CFG}" \
    --from-run "runs/${RUN_ID}" \
    --rounds 40 \
    --trials 3 \
    --no-refresh-seeds \
    --no-harvest-archive \
    --interrupt-rsi 20 \
    --env-file .env
  echo "[$(date -Is)] meta done exit=$?"
} >>"${LOG}" 2>&1

echo "log=${ROOT}/${LOG}"
