#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
mkdir -p logs

pkill -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v1' 2>/dev/null || true
sleep 1

nohup python scripts/dock_smiles_queue.py \
  --queue scripts/outputs/parent_sar_v1/queue.json \
  --out-dir scripts/outputs/parent_sar_v1 \
  --workers 4 \
  >> logs/parent_sar_v1_dock.log 2>&1 < /dev/null &
echo "sar_dock_pid=$!"

cat > scripts/_wait_parent_sar_wake.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
while pgrep -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v1' >/dev/null; do
  sleep 20
done
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"parent_sar_v1 docks finished. Score f2_qed_pen; inject any beat of -11.107; if hit <=-11.5 stop; else nudge meta/config toward -11.5.","event":"parent_sar_v1_dock_done"}'
EOF
chmod +x scripts/_wait_parent_sar_wake.sh

nohup bash scripts/_wait_parent_sar_wake.sh >> logs/parent_sar_v1_wake.log 2>&1 < /dev/null &
echo "sar_wake_pid=$!"

# refresh 2h fallback from now
pkill -f 'sleep 7200' 2>/dev/null || true
nohup bash -c 'sleep 7200; echo "AGENT_LOOP_WAKE_qed_pen {\"prompt\":\"2h plateau check. Live best -11.107. Read meta + parent_sar_v1; if no improvement over -11.107, pull/adjust MolOpt seeds and nudge toward -11.5.\",\"event\":\"qed_pen_seed_fallback\"}"' \
  >> logs/f2_qed_pen_v3h_2h_wake.log 2>&1 < /dev/null &
echo "wake2h_pid=$!"

sleep 3
pgrep -af 'dock_smiles_queue|meta_campaign_loop|watch_v3h|sleep 7200|_wait_parent' || true
head -n 40 logs/f2_qed_pen_v3h_meta.log || true
head -n 10 logs/parent_sar_v1_dock.log || true
