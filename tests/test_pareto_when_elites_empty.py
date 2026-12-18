"""Pareto + incubate still merge when scalar elite archive is empty."""

from __future__ import annotations

import json
from pathlib import Path

from workflow_controller.planning import build_planner_request


def test_pareto_and_incubate_when_elites_empty(tmp_path: Path):
    prev = tmp_path / "round_002"
    prev.mkdir()
    ranking = [
        {
            "rank": 1,
            "candidate_id": "ex_hit",
            "smiles": "Cc1cc(F)ccc1",
            "score": -9.30,
            "raw_docking_score": -11.5,
            "qed": 0.78,
            "mode": "explore",
            "seed_id": None,
            "parent_id": None,
        },
        {
            "rank": 2,
            "candidate_id": "ex_ok",
            "smiles": "Cc1ccccc1",
            "score": -9.10,
            "raw_docking_score": -9.8,
            "qed": 0.82,
            "mode": "explore",
            "seed_id": None,
            "parent_id": None,
        },
    ]
    (prev / "docking_analysis.json").write_text(
        json.dumps(
            {
                "optimization_metric": {"kind": "f2_qed_pen", "weight": 10.0},
                "ranking": ranking,
                "improvement": {
                    "rounds_since_improvement": 5,
                    "best_known_f": {"score": -9.56},
                },
                "funnel": {},
                "novelty": {},
                "diversity": {},
                "success": {},
                "parent_improvement": {},
                "elites": {"members": [], "diversity": {}},
            }
        ),
        encoding="utf-8",
    )
    (prev / "elites.json").write_text(
        json.dumps(
            {
                "members": [],
                "summary": "best_known -9.56; 0/12 elites",
                "rounds_since_improvement": 5,
            }
        ),
        encoding="utf-8",
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    starters = [
        {
            "candidate_id": "seed1",
            "canonical_smiles": "c1ccccc1",
        }
    ]
    req = build_planner_request(
        round_id="r3",
        round_index=3,
        target="F2",
        soft_threshold=-12.5,
        max_propose=50,
        max_dock_k=50,
        max_rounds=100,
        rounds_remaining=97,
        starter_seeds=starters,
        previous_round_dir=prev,
        known_scores={"c1ccccc1": -8.0},
        incubate_enabled=True,
        incubate_reserved_local_seats=3,
        incubate_dock_ceil=-9.5,
        incubate_qed_floor=0.75,
        incubate_f_margin=0.5,
        incubate_max_parents=4,
        incubate_ttl_rounds=3,
        run_dir=run_dir,
    )
    labels = [e.short_label or "" for e in req.elite_pool]
    assert any(lab.startswith("pareto:") for lab in labels) or any(
        e.seed_id == "ex_hit" for e in req.elite_pool
    )
    assert any((e.short_label or "").startswith("incubate:") for e in req.elite_pool)
    assert req.incubate_reserved_local_seats == 3
    assert (run_dir / "incubate_parents.json").is_file()
