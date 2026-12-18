import csv
import json
from collections import Counter
from pathlib import Path

from rdkit.Chem import MolFromSmiles, QED
from rdkit.Chem.Scaffolds import MurckoScaffold

RUNS = {
    "4f869 (hit -10.95)": Path(
        "runs/team_f2_qed_pen_ablation_fresh_v1_4f8695582f9a"
    ),
    "cf34 (current)": Path(
        "runs/team_f2_qed_pen_ablation_fresh_v1_cf34b57456e0"
    ),
}


def murcko(smi: str) -> str | None:
    mol = MolFromSmiles(smi)
    if mol is None:
        return None
    try:
        return MurckoScaffold.MurckoScaffoldSmiles(mol=mol)
    except Exception:
        return None


def trajectory(run: Path):
    best = None
    rows = []
    murcko_counts = Counter()
    reason_counts = Counter()
    for r in sorted(run.glob("round_*")):
        analysis = r / "docking_analysis.json"
        if not analysis.is_file():
            rows.append((r.name, None, best, "incomplete", None, None))
            continue
        d = json.loads(analysis.read_text(encoding="utf-8"))
        rank = d.get("ranking") or []
        scored = [
            (x.get("score"), x.get("smiles"))
            for x in rank
            if isinstance(x.get("score"), (int, float))
        ]
        if not scored:
            continue
        sc, smi = min(scored, key=lambda t: t[0])
        improved = best is None or sc < best - 1e-9
        if improved:
            best = sc
        # per-round docked murcko / reasons
        same = other = 0
        champ_m = murcko(smi) if improved else None
        # use running champ murcko from elites if present
        elites = r / "elites.json"
        run_champ_m = None
        if elites.is_file():
            el = json.loads(elites.read_text(encoding="utf-8"))
            mem = el.get("members") or []
            if mem:
                run_champ_m = murcko(mem[0].get("smiles") or "")
        cands = r / "candidates.csv"
        esc = om = local = 0
        if cands.is_file():
            for row in csv.DictReader(cands.open(encoding="utf-8")):
                if (row.get("docking_status") or "").lower() != "completed":
                    continue
                reason = row.get("selection_reason") or ""
                head = reason.split("|", 1)[0].strip()
                reason_counts[head] += 1
                if "other_murcko" in reason or "escape_floor" in reason:
                    om += 1
                if "escape_hop" in reason or "explore_other" in reason:
                    esc += 1
                if any(
                    k in reason
                    for k in (
                        "focus_parent",
                        "near_miss",
                        "champion_family",
                        "champion_parent",
                    )
                ):
                    local += 1
                m = murcko(row.get("canonical_smiles") or "")
                if run_champ_m and m == run_champ_m:
                    same += 1
                else:
                    other += 1
                if m:
                    murcko_counts[m] += 1
        rows.append(
            (
                r.name,
                sc,
                best,
                "IMPROVED" if improved else "plateau",
                f"{same}/{other}",
                f"local={local} hop={esc} other_m={om}",
            )
        )
    return rows, best, murcko_counts, reason_counts


for label, path in RUNS.items():
    if not path.is_dir():
        print(label, "MISSING")
        continue
    rows, best, murckos, reasons = trajectory(path)
    print(f"\n===== {label} =====")
    print(f"path={path.name}")
    n_done = sum(1 for r in rows if r[1] is not None)
    print(f"completed_rounds={n_done} final_best_f={best}")
    # print matched horizon: first min(n, 24) rounds briefly
    for r in rows:
        if r[1] is None:
            print(f"  {r[0]}: incomplete")
            continue
        print(
            f"  {r[0]}: round={r[1]:.3f} best={r[2]:.3f} {r[3]} "
            f"same/other={r[4]} {r[5]}"
        )
    print("top murckos by dock count:")
    for m, n in murckos.most_common(5):
        print(f"  n={n:3d} {m[:75]}")
    print("selection reason totals:")
    for k, n in reasons.most_common(12):
        print(f"  {n:3d} {k}")

# Head-to-head at same round index
print("\n===== head-to-head best_f by round =====")
a = RUNS["4f869 (hit -10.95)"]
b = RUNS["cf34 (current)"]
best_a = best_b = None
for i in range(1, 40):
    ra = a / f"round_{i:03d}" / "docking_analysis.json"
    rb = b / f"round_{i:03d}" / "docking_analysis.json"
    sa = sb = None
    if ra.is_file():
        rank = json.loads(ra.read_text(encoding="utf-8")).get("ranking") or []
        scores = [x["score"] for x in rank if isinstance(x.get("score"), (int, float))]
        if scores:
            sa = min(scores)
            best_a = sa if best_a is None else min(best_a, sa)
    if rb.is_file():
        rank = json.loads(rb.read_text(encoding="utf-8")).get("ranking") or []
        scores = [x["score"] for x in rank if isinstance(x.get("score"), (int, float))]
        if scores:
            sb = min(scores)
            best_b = sb if best_b is None else min(best_b, sb)
    if sa is None and sb is None:
        continue
    print(
        f"R{i:02d}: 4f869 best={best_a} (round {sa}) | "
        f"cf34 best={best_b} (round {sb})"
    )
