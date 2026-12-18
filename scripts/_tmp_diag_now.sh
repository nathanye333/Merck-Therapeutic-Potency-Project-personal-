#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
source .venv/bin/activate
echo "=== procs ==="
pgrep -af 'meta_campaign_loop|dock_smiles_queue|watch_v3h|_wait_score|_monitor_qed|sleep 7200' || true
echo "=== results ==="
wc -l scripts/outputs/parent_sar_v2/results.jsonl scripts/outputs/parent_sar_v3b/results.jsonl 2>/dev/null || true
echo "=== v2 log ==="
tail -n 12 logs/parent_sar_v2_dock.log || true
echo "=== v3b log ==="
tail -n 12 logs/parent_sar_v3b_dock.log || true
echo "=== meta log ==="
tail -n 25 logs/f2_qed_pen_v3h_meta.log || true
echo "=== live best ==="
python - <<'PY'
import json
e=json.load(open('configs/seeds-f2-qed-pen-live-focus.json'))['roles']['elite']
print(min(float(x['score']) for x in e))
for x in sorted(e, key=lambda r: float(r['score']))[:3]:
    print(float(x['score']), x['smiles'][:70])
PY
echo "=== latest run ==="
ls -lt runs | head -4
