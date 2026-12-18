import csv
import json
from collections import Counter
from pathlib import Path

A = Path("runs/team_f2_qed_pen_ablation_fresh_v1_4f8695582f9a")
B = Path("runs/team_f2_qed_pen_ablation_fresh_v1_cf34b57456e0")


def round_best(run: Path, i: int):
    p = run / f"round_{i:03d}" / "docking_analysis.json"
    if not p.is_file():
        return None
    rank = json.loads(p.read_text(encoding="utf-8")).get("ranking") or []
    scores = [x["score"] for x in rank if isinstance(x.get("score"), (int, float))]
    return min(scores) if scores else None


def elite_best(run: Path, i: int):
    p = run / f"round_{i:03d}" / "elites.json"
    if not p.is_file():
        return None, None
    mem = json.loads(p.read_text(encoding="utf-8")).get("members") or []
    if not mem:
        return None, None
    m0 = mem[0]
    return m0.get("score"), (m0.get("smiles") or "")[:60]


def reason_summary(run: Path, start: int, end: int):
    c = Counter()
    n_rounds = 0
    for i in range(start, end + 1):
        p = run / f"round_{i:03d}" / "candidates.csv"
        if not p.is_file():
            continue
        n_rounds += 1
        for row in csv.DictReader(p.open(encoding="utf-8")):
            if (row.get("docking_status") or "").lower() != "completed":
                continue
            reason = row.get("selection_reason") or ""
            head = reason.split("|", 1)[0].strip() or "unknown"
            c[head] += 1
    return n_rounds, c


print("=== best_f cumulative by round ===")
ba = bb = None
last = 0
for i in range(1, 101):
    sa, sb = round_best(A, i), round_best(B, i)
    if sa is None and sb is None:
        if i > last + 2:
            break
        continue
    last = i
    if sa is not None:
        ba = sa if ba is None else min(ba, sa)
    if sb is not None:
        bb = sb if bb is None else min(bb, sb)
    mark = ""
    if ba is not None and bb is not None:
        if bb < ba - 1e-6:
            mark = "  cf34 AHEAD"
        elif ba < bb - 1e-6:
            mark = "  4f869 AHEAD"
    print(
        f"R{i:02d}: 4f869={ba if ba is not None else None} "
        f"(r {sa}) | cf34={bb if bb is not None else None} (r {sb}){mark}"
    )

print("\n=== cf34 latest elite ===")
# find last completed
for i in range(100, 0, -1):
    sc, smi = elite_best(B, i)
    if sc is not None:
        print(f"round_{i:03d} elite0_f={sc} smi={smi}")
        break
print("=== 4f869 final elite ===")
for i in range(100, 0, -1):
    sc, smi = elite_best(A, i)
    if sc is not None:
        print(f"round_{i:03d} elite0_f={sc} smi={smi}")
        break

print("\n=== selection reasons R1-24 ===")
for label, run in (("4f869", A), ("cf34", B)):
    n, c = reason_summary(run, 1, 24)
    print(f"{label} rounds_with_csv={n}")
    for k, v in c.most_common(10):
        print(f"  {v:4d} {k}")

print("\n=== selection reasons cf34 R25-46 (post early) ===")
n, c = reason_summary(B, 25, 46)
print(f"rounds_with_csv={n}")
for k, v in c.most_common(10):
    print(f"  {v:4d} {k}")

# When did each first beat -10 and -10.5
print("\n=== milestones ===")
for label, run in (("4f869", A), ("cf34", B)):
    best = None
    hit10 = hit105 = hit109 = None
    for i in range(1, 101):
        sa = round_best(run, i)
        if sa is None:
            continue
        best = sa if best is None else min(best, sa)
        if hit10 is None and best <= -10.0:
            hit10 = i
        if hit105 is None and best <= -10.5:
            hit105 = i
        if hit109 is None and best <= -10.9:
            hit109 = i
    print(
        f"{label}: best={best} first_-10=R{hit10} first_-10.5=R{hit105} "
        f"first_-10.9=R{hit109}"
    )
