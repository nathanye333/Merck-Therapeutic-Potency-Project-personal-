#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
echo "=== meta log ==="
tail -n 60 logs/f2_qed_pen_v3h_meta.log || true
echo "=== dock log ==="
tail -n 20 logs/molopt_qed_lift_v2_dock.log || true
echo "=== procs ==="
pgrep -af 'meta_campaign_loop|dock_smiles_queue|watch_v3h_meta|sleep 7200' || true
echo "=== runs ==="
ls -lt runs | head -5
echo "=== qed lift results ==="
if [[ -f scripts/outputs/molopt_qed_lift_v2/results.jsonl ]]; then
  wc -l scripts/outputs/molopt_qed_lift_v2/results.jsonl
  python3 - <<'PY'
import json
from pathlib import Path
from rdkit import Chem
from rdkit.Chem import QED
rows=[]
for line in Path('scripts/outputs/molopt_qed_lift_v2/results.jsonl').read_text().splitlines():
    if not line.strip():
        continue
    r=json.loads(line)
    if r.get('score') is None:
        continue
    m=Chem.MolFromSmiles(r['smiles'])
    q=float(QED.qed(m)) if m else None
    if q is None: continue
    obj=float(r['score'])+10*(1-q)
    rows.append((obj,float(r['score']),q,r['smiles']))
rows.sort()
print('scored',len(rows),'best',rows[0] if rows else None)
for r in rows[:8]:
    print(f'  obj={r[0]:.4f} dock={r[1]:.3f} qed={r[2]:.4f} {r[3][:60]}')
print('hit', any(r[0]<=-11.5 for r in rows))
PY
fi
