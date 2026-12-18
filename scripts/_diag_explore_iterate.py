#!/usr/bin/env python3
"""Was explore iterated on? Dock-limited or QED-limited?"""
from __future__ import annotations

import csv
import json
from collections import defaultdict
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED

RUN = Path("runs/team_f2_qed_pen_v3h2_ablation_nomolopt_52dc3af46239")


def mode_of_cand(row: dict) -> str:
    prop = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
    for k in ("mode", "search_mode"):
        if prop.get(k):
            return str(prop[k])
    seed = str(prop.get("parent_seed_id") or prop.get("seed_id") or "")
    if seed.startswith("reseed_"):
        return "explore"
    # selection ranked has authoritative mode; candidates often omit it
    return "?"


def qed_of(smiles: str) -> float | None:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    return float(QED.qed(mol))


def main() -> int:
    rounds = sorted(RUN.glob("round_*"))

    # Build map: candidate_id -> first-seen mode from docking_analysis ranked
    id_mode: dict[str, str] = {}
    id_round: dict[str, str] = {}
    explore_stats = []  # (round, dock, qed, f)

    for rd in rounds:
        analysis_path = rd / "docking_analysis.json"
        dock_csv = rd / "docking_results.csv"
        if not analysis_path.is_file() or not dock_csv.is_file():
            continue
        a = json.loads(analysis_path.read_text())
        ranked = (a.get("selection") or {}).get("ranked") or []
        for r in ranked:
            if not isinstance(r, dict):
                continue
            cid = str(r.get("candidate_id") or "")
            mode = str(r.get("mode") or "?")
            if cid and cid not in id_mode:
                id_mode[cid] = mode
                id_round[cid] = rd.name

        docks = {}
        with dock_csv.open(newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                if row.get("status") != "completed" or not row.get("measurement"):
                    continue
                meas = json.loads(row["measurement"])
                docks[row["candidate_id"]] = (
                    float(meas["score"]),
                    row["canonical_smiles"],
                )

        for cid, (dock, smi) in docks.items():
            mode = id_mode.get(cid)
            if mode != "explore":
                # also check ranked this round
                for r in ranked:
                    if r.get("candidate_id") == cid:
                        mode = r.get("mode")
                        break
            if mode != "explore":
                continue
            q = qed_of(smi)
            if q is None:
                continue
            f = dock + 10.0 * (1.0 - q)
            explore_stats.append((rd.name, cid, dock, q, f, smi))

    print("=== explore docked molecules: dock vs QED vs f ===")
    if not explore_stats:
        print("none found")
        return 1
    docks = [x[2] for x in explore_stats]
    qeds = [x[3] for x in explore_stats]
    fs = [x[4] for x in explore_stats]
    print(
        f"n_explore_docked={len(explore_stats)} "
        f"dock: best={min(docks):.1f} med={sorted(docks)[len(docks)//2]:.1f} "
        f"QED: best={max(qeds):.3f} med={sorted(qeds)[len(qeds)//2]:.3f} "
        f"f: best={min(fs):.3f} med={sorted(fs)[len(fs)//2]:.3f}"
    )
    # classify failure vs run-best -9.558
    run_best = -9.558053
    for label, pred in (
        ("dock>=-11 (strong raw)", lambda d, q, f: d <= -11),
        ("dock>=-10", lambda d, q, f: d <= -10),
        ("dock>=-9", lambda d, q, f: d <= -9),
        ("QED>=0.75", lambda d, q, f: q >= 0.75),
        ("QED>=0.70", lambda d, q, f: q >= 0.70),
        ("f better than run-best", lambda d, q, f: f < run_best),
        ("f<=-9.0", lambda d, q, f: f <= -9.0),
        ("strong dock but f weak (QED tax)", lambda d, q, f: d <= -10 and f > -9.0),
        ("ok QED but weak dock", lambda d, q, f: q >= 0.75 and d > -9.5),
    ):
        n = sum(1 for _, _, d, q, f, _ in explore_stats if pred(d, q, f))
        print(f"  {label}: {n}/{len(explore_stats)} ({100*n/len(explore_stats):.1f}%)")

    # Top 10 explore by f
    print("\n=== top 10 explore by f ===")
    for rd, cid, d, q, f, smi in sorted(explore_stats, key=lambda x: x[4])[:10]:
        print(f"  {rd} f={f:.3f} dock={d:.1f} QED={q:.3f} {smi[:55]}")

    # Iteration: local parents that were previously explore-mode candidates
    print("\n=== iteration: local workers whose parent was an explore hit? ===")
    explore_ids = {cid for _, cid, *_ in explore_stats}
    # also any ranked explore ids
    for rd in rounds:
        a_path = rd / "docking_analysis.json"
        if not a_path.is_file():
            continue
        ranked = (json.loads(a_path.read_text()).get("selection") or {}).get("ranked") or []
        for r in ranked:
            if r.get("mode") == "explore" and r.get("candidate_id"):
                explore_ids.add(r["candidate_id"])

    n_local_workers = 0
    n_local_from_explore = 0
    examples = []
    for rd in rounds:
        req_path = rd / "planner_request.json"
        # worker parents from agent_traces or round_spec / planning
        traces = rd / "agent_traces.json"
        if traces.is_file():
            try:
                t = json.loads(traces.read_text())
            except json.JSONDecodeError:
                continue
            workers = []
            if isinstance(t, dict):
                workers = t.get("workers") or t.get("designer_workers") or []
            elif isinstance(t, list):
                workers = t
            for w in workers:
                if not isinstance(w, dict):
                    continue
                mode = str(w.get("mode") or "")
                parent = str(
                    w.get("seed_id")
                    or w.get("parent_id")
                    or w.get("parent_seed_id")
                    or ""
                )
                if mode != "local":
                    continue
                n_local_workers += 1
                if parent in explore_ids:
                    n_local_from_explore += 1
                    if len(examples) < 8:
                        examples.append((rd.name, parent, w.get("instruction", "")[:60]))

        # also from candidates: local proposals whose parent_id is explore
        cands_path = rd / "candidates.json"
        if not cands_path.is_file():
            continue
        for row in json.loads(cands_path.read_text()):
            prop = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
            # mode from ranked this round
            continue

    print(f"local workers seen in traces: {n_local_workers}")
    print(f"local workers with explore-hit parent id: {n_local_from_explore}")
    for ex in examples:
        print("  ", ex)

    # From candidates: local children of explore parents
    n_local_props = 0
    n_from_explore_parent = 0
    for rd in rounds:
        cands_path = rd / "candidates.json"
        analysis_path = rd / "docking_analysis.json"
        if not cands_path.is_file() or not analysis_path.is_file():
            continue
        ranked = {
            r["candidate_id"]: r.get("mode")
            for r in ((json.loads(analysis_path.read_text()).get("selection") or {}).get("ranked") or [])
            if isinstance(r, dict) and r.get("candidate_id")
        }
        for row in json.loads(cands_path.read_text()):
            cid = row.get("candidate_id")
            mode = ranked.get(cid) or mode_of_cand(row)
            if mode != "local":
                continue
            n_local_props += 1
            prop = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
            parent = str(prop.get("parent_id") or prop.get("parent_seed_id") or "")
            if parent in explore_ids:
                n_from_explore_parent += 1

    print(
        f"local proposals: {n_local_props}; "
        f"with parent previously explore-docked: {n_from_explore_parent}"
    )

    # Elite archive empty?
    last = rounds[-2] if len(rounds) > 1 else rounds[-1]
    elites = json.loads((last / "elites.json").read_text())
    print(
        f"\nelites in {last.name}: n={len(elites.get('members') or [])} "
        f"RSI={elites.get('rounds_since_improvement')} "
        f"summary={elites.get('summary')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
