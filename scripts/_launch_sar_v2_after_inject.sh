#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate

python scripts/_inject_parent_sar_partial.py
python scripts/_gen_parent_sar_v2.py

# If v1 still running, wait briefly then start v2 (separate out-dir)
if pgrep -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v1' >/dev/null; then
  echo "parent_sar_v1 still docking; waiting for completion before v2"
  while pgrep -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v1' >/dev/null; do
    sleep 15
  done
  echo "v1 done; reinject full results"
  python scripts/_inject_parent_sar_partial.py
fi

nohup python scripts/dock_smiles_queue.py \
  --queue scripts/outputs/parent_sar_v2/queue.json \
  --out-dir scripts/outputs/parent_sar_v2 \
  --workers 4 \
  >> logs/parent_sar_v2_dock.log 2>&1 < /dev/null &
echo "sar_v2_pid=$!"

cat > scripts/_wait_parent_sar_v2_wake.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
while pgrep -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v2' >/dev/null; do
  sleep 20
done
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"parent_sar_v2 docks finished. Score/inject; if f<=-11.5 stop; else continue nudge. Current live best should be >= -11.148 from v1.","event":"parent_sar_v2_dock_done"}'
EOF
chmod +x scripts/_wait_parent_sar_v2_wake.sh
nohup bash scripts/_wait_parent_sar_v2_wake.sh >> logs/parent_sar_v2_wake.log 2>&1 < /dev/null &
echo "sar_v2_wake_pid=$!"

# nudge objective prompt with new best parent
python - <<'PY'
import json
from pathlib import Path
p = Path('configs/team-planner-critic-f2-qed-pen.json')
cfg = json.loads(p.read_text())
cfg['planner']['objective_prompt'] = (
    "QED-pen f<=-11.5. LIVE parents only (incl. new F-pyrimidinone -11.148: "
    "CC1=NC(NC(=O)c2cc(F)cc([C@]34C=CC=C3C(C)=C(C)C4=O)c2)=NC(=O)[C@@H]1F). "
    "NO BRICS/basin/plateau reseed; backtrack_max_fraction=0. "
    "Priority: deepen this F-pyrimidinone lineage (dock -13.0 → <=-13.4) or raise QED to >=0.85; "
    "also raise QED of dock~-13.1/13.2 deep chemotype to >=0.84. Ban sulfonamide junk and -10.45 lineage."
)
p.write_text(json.dumps(cfg, indent=2) + '\n')
print('updated objective_prompt')
PY

pgrep -af 'meta_campaign_loop|dock_smiles_queue|watch_v3h|sleep 7200' || true
python - <<'PY'
import json
e=json.load(open('configs/seeds-f2-qed-pen-live-focus.json'))['roles']['elite']
print('live best', min(float(x['score']) for x in e))
for x in sorted(e, key=lambda r: float(r['score']))[:5]:
    print(f"  {float(x['score']):.4f} {x['smiles'][:55]}")
PY
