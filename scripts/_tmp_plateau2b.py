import json, csv
from pathlib import Path
from rdkit.Chem import MolFromSmiles, QED

run = Path("runs/team_f2_qed_pen_ablation_fresh_v1_344f6402b168")
best_f = -9.7017
w = 10.0

def pred_f(dock, smi):
    mol = MolFromSmiles(smi)
    if mol is None:
        return None
    q = QED.qed(mol)
    return float(dock) + w * (1 - q), q

print("=== docked kids predicted-f vs actual (recent rounds) ===")
for r in range(18, 25):
    rd = run / f"round_{r:03d}"
    csvp = rd / "candidates.csv"
    if not csvp.is_file():
        continue
    rows = list(csv.DictReader(csvp.open(encoding="utf-8")))
    docked = [x for x in rows if str(x.get("docking_status") or "").lower() == "completed"]
    print(f"\nR{r} n={len(docked)}")
    scored = []
    for x in docked:
        try:
            dock = float(x.get("docking_score") or x.get("score"))
        except Exception:
            continue
        smi = x.get("canonical_smiles") or x.get("smiles")
        if not smi:
            continue
        pf, q = pred_f(dock, smi)  # actual f from dock
        # chemprop pred if present
        try:
            pred_dock = float(x.get("predicted_score") or x.get("prediction_score") or "nan")
        except Exception:
            pred_dock = None
        src = x.get("generation_source") or "?"
        scored.append((pf, dock, q, src, smi[:50], pred_dock))
    scored.sort(key=lambda t: t[0] if t[0] is not None else 99)
    for pf, dock, q, src, smi, pred_dock in scored[:6]:
        dbest = None if pf is None else pf - best_f
        print(f"  f={pf:.3f} Δbest={dbest:+.3f} dock={dock:.1f} qed={q:.2f} src={src} pred_dock={pred_dock}")

# planner settings from request
print("\n=== planner_request settings sample ===")
for r in (2, 20, 24):
    pr = run / f"round_{r:03d}" / "planner_request.json"
    if not pr.is_file():
        continue
    d = json.loads(pr.read_text())
    # may be large; look for knobs
    text = pr.read_text()
    for k in ("near_miss_f", "escape_hop", "diversify_focus", "focus_parent_dock", "display_score"):
        if k in text:
            print(f"R{r} has {k}")
    print(f"R{r} objective_prompt snippet:", (d.get("objective_prompt") or "")[:80])
    print(f"R{r} keys sample", [k for k in d.keys() if "qed" in k or "parent" in k or "focus" in k or "diversify" in k])

# Compare: are we docking molecules with predicted f near best?
print("\n=== were near-best predicted-f candidates left undocked? ===")
for r in (22, 23, 24):
    rd = run / f"round_{r:03d}"
    csvp = rd / "candidates.csv"
    rows = list(csv.DictReader(csvp.open(encoding="utf-8")))
    near = []
    for x in rows:
        smi = x.get("canonical_smiles") or x.get("smiles")
        try:
            pred_dock = float(x.get("predicted_score") or x.get("prediction") or "nan")
        except Exception:
            # try potency file
            continue
        if smi is None:
            continue
        mol = MolFromSmiles(smi)
        if mol is None:
            continue
        q = QED.qed(mol)
        pf = pred_dock + w * (1 - q)
        status = x.get("docking_status")
        near.append((pf, status, x.get("generation_source"), smi[:40]))
    near.sort(key=lambda t: t[0])
    print(f"R{r} top predicted-f candidates:")
    for pf, status, src, smi in near[:8]:
        print(f"  pred_f={pf:.3f} status={status} src={src} {smi}")
