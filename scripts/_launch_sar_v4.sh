#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
mkdir -p logs

python scripts/_gen_parent_sar_v4_hitpush.py

# Patch inject paths
python - <<'PY'
from pathlib import Path
p = Path('scripts/_inject_parent_sar_partial.py')
t = p.read_text()
if 'parent_sar_v4' not in t:
    t = t.replace(
        'ROOT / "scripts/outputs/parent_sar_v3b/results.jsonl",',
        'ROOT / "scripts/outputs/parent_sar_v3b/results.jsonl",\n    ROOT / "scripts/outputs/parent_sar_v4/results.jsonl",',
    )
    p.write_text(t)
    print('inject paths updated')
else:
    print('inject paths ok')
PY

nohup python scripts/dock_smiles_queue.py \
  --queue scripts/outputs/parent_sar_v4/queue.json \
  --out-dir scripts/outputs/parent_sar_v4 \
  --workers 4 \
  >> logs/parent_sar_v4_dock.log 2>&1 < /dev/null &
echo "v4=$!"

cat > scripts/_wait_score_v4.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
while pgrep -f 'scripts/dock_smiles_queue.py --queue scripts/outputs/parent_sar_v4' >/dev/null; do
  sleep 20
done
# require nonempty results
if [[ ! -s scripts/outputs/parent_sar_v4/results.jsonl ]]; then
  echo "v4 empty results"; exit 1
fi
python scripts/_inject_parent_sar_partial.py
python - <<'PY'
import json
from pathlib import Path
from rdkit import Chem
from rdkit.Chem import QED
best=None; hits=[]
for path in Path('scripts/outputs').glob('parent_sar_v*/results.jsonl'):
  for line in path.read_text().splitlines():
    if not line.strip(): continue
    r=json.loads(line)
    if r.get('score') is None: continue
    m=Chem.MolFromSmiles(r['smiles'])
    if m is None: continue
    q=float(QED.qed(m)); obj=float(r['score'])+10*(1-q)
    if best is None or obj<best[0]: best=(obj,float(r['score']),q,r['smiles'],path.parent.name)
    if obj<=-11.5: hits.append((obj,float(r['score']),q,r['smiles']))
for h in sorted(hits)[:5]:
  print(f"HIT obj={h[0]:.4f} dock={h[1]:.3f} qed={h[2]:.4f} {h[3]}")
print('OVERALL_BEST', best)
print('HIT_FLAG', bool(hits))
live=json.load(open('configs/seeds-f2-qed-pen-live-focus.json'))['roles']['elite']
print('LIVE_BEST', min(float(x['score']) for x in live))
PY
echo 'AGENT_LOOP_WAKE_qed_pen {"prompt":"parent_sar_v4 hit-push docks finished. Score/inject. If f<=-11.5 stop meta; else continue from live best (was -11.427).","event":"parent_sar_v4_scored"}'
EOF
chmod +x scripts/_wait_score_v4.sh
nohup bash scripts/_wait_score_v4.sh >> logs/parent_sar_v4_wake.log 2>&1 < /dev/null &
echo "wait=$!"
sleep 2
pgrep -af 'parent_sar_v4|dock_smiles_queue' || true
head -n 5 logs/parent_sar_v4_dock.log || true
