"""Ablation wave parents must not fall back to MolOpt live-focus seeds."""

from __future__ import annotations

import json
from pathlib import Path

from meta_harness.propose import (
    _resolve_wave_parent_candidates,
    _wave_parents_from_run_only,
)


def test_ablation_run_id_enables_isolation():
    cfg = {
        "round": {"run_id": "team_f2_qed_pen_v3h2_ablation_nomolopt"},
        "planner": {"objective_prompt": "hello"},
    }
    assert _wave_parents_from_run_only(cfg) is True


def test_ablation_parents_exclude_live_focus_molopt(tmp_path: Path):
    run = tmp_path / "run"
    rd = run / "round_001"
    rd.mkdir(parents=True)
    (rd / "elites.json").write_text(
        json.dumps({"members": [{"candidate_id": "a", "smiles": "CCO", "score": -8.5}]}),
        encoding="utf-8",
    )
    (rd / "docking_analysis.json").write_text(
        json.dumps(
            {
                "ranking": [
                    {
                        "candidate_id": "b",
                        "smiles": "CCN",
                        "score": -9.2,
                        "mode": "explore",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    seeds = tmp_path / "seeds.json"
    seeds.write_text(
        json.dumps(
            {
                "roles": {
                    "elite": [
                        {
                            "smiles": "CCC",
                            "score": -9.0,
                            "objective_score": -8.8,
                            "role": "elite",
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    cfg_path = tmp_path / "ablation.json"
    cfg = {
        "round": {
            "run_id": "team_ablation_nomolopt",
            "seeds_file": str(seeds.name),
        },
        "planner": {
            "wave_parents_from_run_only": True,
            "objective_prompt": "f2_qed_pen ABLATION no-MolOpt",
        },
        "optimization_metric": {"kind": "f2_qed_pen", "weight": 10.0},
    }
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    # Point seeds_file relative resolution: write seeds next to config.
    (tmp_path / seeds.name).write_text(seeds.read_text(encoding="utf-8"), encoding="utf-8")

    parents = _resolve_wave_parent_candidates(
        cfg, run_dir=run, config_path=cfg_path, max_n=12
    )
    smiles = {p["smiles"] for p in parents}
    assert "CCO" in smiles or "CCN" in smiles or "CCC" in smiles
    # Must not silently inject live-focus MolOpt defaults.
    assert not any("NC=C2C=C" in s for s in smiles)
