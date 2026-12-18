#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
mkdir -p logs

python scripts/_gen_deepen_v5.py

python - <<'PY'
from pathlib import Path
p = Path('scripts/_inject_parent_sar_partial.py')
t = p.read_text()
needle = 'ROOT / "scripts/outputs/parent_sar_v4/results.jsonl",'
add = needle + '\n    ROOT / "scripts/outputs/parent_sar_v5/results.jsonl",'
if 'parent_sar_v5' not in t:
    if needle not in t:
        # fallback append before closing bracket of list
        t = t.replace(
            'ROOT / "scripts/outputs/parent_sar_v3b/results.jsonl",',
            'ROOT / "scripts/outputs/parent_sar_v3b/results.jsonl",\n    ROOT / "scripts/outputs/parent_sar_v4/results.jsonl",\n    ROOT / "scripts/outputs/parent_sar_v5/results.jsonl",',
        )
    else:
        t = t.replace(needle, add)
    p.write_text(t)
    print('inject updated')
else:
    print('inject ok')
PY

# Free some CPU from nearly-done / low-value queues
pkill -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v2' 2>/dev/null || true
pkill -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v4' 2>/dev/null || true
sleep 1

nohup python scripts/dock_smiles_queue.py \
  --queue scripts/outputs/parent_sar_v5/queue.json \
  --out-dir scripts/outputs/parent_sar_v5 \
  --workers 4 \
  >> logs/parent_sar_v5_dock.log 2>&1 < /dev/null &
echo "v5=$!"

cat > scripts/_wait_score_v5.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
while pgrep -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v5' >/dev/null; do
  sleep 25
done
[[ -s scripts/outputs/parent_sar_v5/results.jsonl ]] || { echo empty; exit 1; }
python scripts/_inject_parent_sar_partial.py
python scripts/_tmp_score_all_now.py
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"parent_sar_v5 deepen docks finished. Inject/score. If f<=-11.5 stop; else continue. Live best was -11.427 needing dock~-13.7.","event":"parent_sar_v5_scored"}'
EOF
chmod +x scripts/_wait_score_v5.sh
nohup bash scripts/_wait_score_v5.sh >> logs/parent_sar_v5_wake.log 2>&1 < /dev/null &
echo "wait=$!"
sleep 3
pgrep -af 'dock_smiles_queue|meta_campaign_loop' || true
head -n 8 logs/parent_sar_v5_dock.log || true
