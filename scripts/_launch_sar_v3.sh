#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
mkdir -p logs

python scripts/_gen_parent_sar_v3_qed_micro.py

# Don't starve meta docking too hard; use 3 workers
nohup python scripts/dock_smiles_queue.py \
  --queue scripts/outputs/parent_sar_v3/queue.json \
  --out-dir scripts/outputs/parent_sar_v3 \
  --workers 3 \
  >> logs/parent_sar_v3_dock.log 2>&1 < /dev/null &
echo "sar_v3_pid=$!"

cat > scripts/_wait_parent_sar_v3_wake.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
while pgrep -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v3' >/dev/null; do
  sleep 20
done
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"parent_sar_v3 QED-micro docks finished. Live best was -11.427 (need -11.5). Score/inject; if hit stop; else keep nudging.","event":"parent_sar_v3_dock_done"}'
EOF
chmod +x scripts/_wait_parent_sar_v3_wake.sh
nohup bash scripts/_wait_parent_sar_v3_wake.sh >> logs/parent_sar_v3_wake.log 2>&1 < /dev/null &
echo "sar_v3_wake_pid=$!"

# Update objective prompt for new best
python - <<'PY'
import json
from pathlib import Path
p = Path('configs/team-planner-critic-f2-qed-pen.json')
cfg = json.loads(p.read_text())
cfg['planner']['objective_prompt'] = (
    "QED-pen f<=-11.5. LIVE best -11.427: "
    "Cc1cc(C2=N[C@]3(C=CC4=CN=CNC4=C3)NN=C2)cc([C@@H]2N=c3cccc(C)c3=N2)c1 "
    "(dock -13.6, QED 0.783). ONLY raise QED to >=0.79 without losing >0.1 dock, "
    "or deepen dock by >=0.08. Also keep F-pyrimidinone -11.148 lineage. "
    "NO BRICS/basin/reseed; ban sulfonamides and -10.45 lineage."
)
p.write_text(json.dumps(cfg, indent=2) + '\n')
print('prompt updated')
PY

sleep 2
pgrep -af 'dock_smiles_queue|meta_campaign_loop' || true
head -n 5 logs/parent_sar_v3_dock.log || true
