#!/usr/bin/env python3
from __future__ import annotations

import csv
import json
from collections import defaultdict
from pathlib import Path

from rdkit import Chem
from rdkit.Chem import QED

RUN = Path("runs/team_f2_qed_pen_v3h2_ablation_nomolopt_52dc3af46239")


def mode_of(row: dict) -> str:
    prop = row.get("proposal") if isinstance(row.get("proposal"), dict) else {}
    for k in ("mode", "search_mode"):
        if prop.get(k):
            return str(prop[k])
    seed = str(prop.get("parent_seed_id") or prop.get("seed_id") or "")
    if seed.startswith("reseed_"):
        return "explore"
    # ranked selection has mode in analysis; fall back via parent heuristics
    return "?"


def f_of(dock: float, smiles: str) -> float | None:
    mol = Chem.MolFromSmiles(smiles)
    if mol is None:
        return None
    q = float(QED.qed(mol))
    return dock + 10.0 * (1.0 - q)


def main() -> int:
    # Use docking_analysis per_mode across rounds + reconstruct f from csv
    rounds = sorted(RUN.glob("round_*"))
    print("=== per_mode from docking_analysis (all rounds) ===")
    explore_bests = []
    local_bests = []
    for rd in rounds:
        path = rd / "docking_analysis.json"
        if not path.is_file():
            continue
        a = json.loads(path.read_text())
        pm = a.get("per_mode") or {}
        ex = pm.get("explore") or {}
        lo = pm.get("local") or {}
        if ex.get("best_score") is not None:
            explore_bests.append(float(ex["best_score"]))
        if lo.get("best_score") is not None:
            local_bests.append(float(lo["best_score"]))
        if rd.name in {f"round_{i:03d}" for i in range(20, 34)}:
            print(
                rd.name,
                "explore: proposed=",
                ex.get("n_proposed"),
                "selected=",
                ex.get("n_selected"),
                "docked=",
                ex.get("n_docked_ok"),
                "best_f=",
                ex.get("best_score"),
                "med_f=",
                ex.get("median_score"),
                "| local: sel=",
                lo.get("n_selected"),
                "docked=",
                lo.get("n_docked_ok"),
                "best_f=",
                lo.get("best_score"),
            )

    print(
        "\nexplore best_f over rounds: best-of-best=",
        min(explore_bests) if explore_bests else None,
        "median-of-round-bests=",
        sorted(explore_bests)[len(explore_bests) // 2] if explore_bests else None,
        "n_rounds_with_explore_dock=",
        len(explore_bests),
    )
    print(
        "local best_f over rounds: best-of-best=",
        min(local_bests) if local_bests else None,
        "median-of-round-bests=",
        sorted(local_bests)[len(local_bests) // 2] if local_bests else None,
        "n_rounds_with_local_dock=",
        len(local_bests),
    )

    # Raw dock scores for explore selected from round_033 via analysis ranked + csv
    a = json.loads((RUN / "round_033" / "docking_analysis.json").read_text())
    ranked = (a.get("selection") or {}).get("ranked") or []
    id_mode = {r["candidate_id"]: r.get("mode") for r in ranked if isinstance(r, dict)}
    docks = {}
    with (RUN / "round_033" / "docking_results.csv").open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            meas = json.loads(row["measurement"]) if row.get("measurement") else {}
            docks[row["candidate_id"]] = (
                float(meas["score"]),
                row["canonical_smiles"],
            )
    print("\n=== round_033 docked molecules (raw dock + f) ===")
    by = defaultdict(list)
    for cid, (dock, smi) in docks.items():
        mode = id_mode.get(cid, "?")
        f = f_of(dock, smi)
        by[mode].append((f, dock, smi))
        print(f"  {mode:7s} dock={dock:5.1f} f={f:7.3f} {smi[:55]}")
    for mode, rows in by.items():
        rows = sorted(rows, key=lambda x: x[0] if x[0] is not None else 999)
        print(
            f"summary {mode}: n={len(rows)} best_f={rows[0][0]} best_dock={rows[0][1]}"
        )

    m0 = json.loads((RUN / "round_001" / "round_metrics.json").read_text())
    m15 = json.loads((RUN / "round_015" / "round_metrics.json").read_text())
    m33 = json.loads((RUN / "round_033" / "round_metrics.json").read_text())
    print(
        "\nrun-best timeline: R1=",
        m0.get("best_objective_in_run"),
        "R15=",
        m15.get("best_objective_in_run"),
        "R33=",
        m33.get("best_objective_in_run"),
    )
    print(
        "elite_score_threshold likely -10.5; elites size R33=",
        (m33.get("elites") or {}).get("size"),
        "promoted=",
        (m33.get("elites") or {}).get("n_promoted"),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
