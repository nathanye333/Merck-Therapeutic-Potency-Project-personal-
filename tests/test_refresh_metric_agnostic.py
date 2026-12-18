"""Refresh / preflight keep LE and QED-pen campaigns isolated by metric + prefix."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]


def _load_refresh():
    path = _ROOT / "scripts" / "refresh_multi_lineage_seeds.py"
    name = "refresh_multi_lineage_seeds_under_test"
    # Always reload so syntax fixes in the script are picked up mid-session.
    sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_preflight():
    sys.path.insert(0, str(_ROOT / "src"))
    from meta_harness.preflight import campaign_run_id_prefix, _metric_argv

    return campaign_run_id_prefix, _metric_argv


def test_run_metric_kind_handles_endpoint_dict(tmp_path):
    mod = _load_refresh()
    run = tmp_path / "team_f2_qed_pen_v9"
    round_dir = run / "round_001"
    round_dir.mkdir(parents=True)
    (round_dir / "docking_analysis.json").write_text(
        json.dumps(
            {
                "endpoint": {
                    "name": "F2_docking_score",
                    "units": "kcal/mol",
                    "direction": "minimize",
                }
            }
        ),
        encoding="utf-8",
    )
    assert mod._run_metric_kind(run) == "docking"


def test_match_run_prefix_isolates_qed_pen_from_le():
    mod = _load_refresh()
    assert mod._match_run_prefix("team_f2_qed_pen_v2", "team_f2_qed_pen")
    assert mod._match_run_prefix("team_f2_qed_pen", "team_f2_qed_pen")
    assert not mod._match_run_prefix("team_f2_le155_focus153_v2", "team_f2_qed_pen")
    assert not mod._match_run_prefix("team_f2_qed_pen_v2", "team_f2_le155_focus153")
    # Legacy default (no prefix): any team_f2_*
    assert mod._match_run_prefix("team_f2_le155_focus153", None)
    assert mod._match_run_prefix("team_f2_qed_pen_v2", None)


def test_ranking_score_remaps_raw_docking_to_f():
    mod = _load_refresh()
    from docking_selection.optimization_metric import OptimizationMetric

    metric = OptimizationMetric(kind="f2_qed_pen", weight=10.0)
    # Benzene has a stable QED; just check remapping moves score up vs raw.
    smiles = "c1ccccc1"
    ranking, objective, qed = mod._ranking_score(
        smiles=smiles, raw_score=-10.0, metric=metric, already_metric=False
    )
    assert qed is not None and 0.0 < qed <= 1.0
    assert objective == pytest.approx(-10.0 + 10.0 * (1.0 - qed))
    assert ranking == objective
    # Same-metric live elites already store f in score.
    already, obj2, _ = mod._ranking_score(
        smiles=smiles, raw_score=-8.5, metric=metric, already_metric=True
    )
    assert already == -8.5 and obj2 == -8.5


def test_harvest_live_scopes_prefix_and_ranks_by_f(tmp_path):
    mod = _load_refresh()
    from docking_selection.fingerprints import Fingerprinter
    from docking_selection.optimization_metric import OptimizationMetric

    runs = tmp_path / "runs"
    # LE run with a raw-strong / QED-poor elite should be ignored under qed prefix.
    le = runs / "team_f2_le155_focus153_v1" / "round_001"
    le.mkdir(parents=True)
    (le / "elites.json").write_text(
        json.dumps(
            {
                "members": [
                    {
                        "candidate_id": "le1",
                        "smiles": "CCCCCCCCCCCCCCCCCCCC(=O)O",  # greasy
                        "score": -14.0,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    # QED-pen run: score already in f-units.
    qed_run = runs / "team_f2_qed_pen_v2" / "round_001"
    qed_run.mkdir(parents=True)
    (qed_run / "docking_analysis.json").write_text(
        json.dumps({"optimization_metric": {"kind": "f2_qed_pen", "weight": 10.0}}),
        encoding="utf-8",
    )
    good = "Cc1ccc(C(=O)Nc2ccccc2N)cc1"  # compact amide-ish
    (qed_run / "elites.json").write_text(
        json.dumps(
            {
                "members": [
                    {"candidate_id": "q1", "smiles": good, "score": -8.2},
                ]
            }
        ),
        encoding="utf-8",
    )

    metric = OptimizationMetric(kind="f2_qed_pen", weight=10.0)
    ranked = mod._harvest_live(
        runs,
        Fingerprinter(),
        score_floor=-7.0,
        limits={"min_mw": 0.0, "max_mw": 2000.0, "max_heavy": 150, "max_rot": 50},
        metric=metric,
        run_id_prefix="team_f2_qed_pen",
    )
    assert len(ranked) == 1
    assert ranked[0]["smiles"] == good
    assert ranked[0]["_rank"] == pytest.approx(-8.2)
    assert ranked[0]["objective_score"] == pytest.approx(-8.2)
    assert ranked[0]["score_is_objective"] is True


def test_campaign_run_id_prefix_and_metric_argv():
    campaign_run_id_prefix, metric_argv = _load_preflight()
    assert campaign_run_id_prefix({"optimization_metric": {"kind": "f2_qed_pen"}}) == (
        "team_f2_qed_pen"
    )
    assert campaign_run_id_prefix(
        {"round": {"run_id": "team_f2_le155_focus153_v2"}, "optimization_metric": {"kind": "docking"}}
    ) == "team_f2_le155_focus153"
    assert metric_argv({"optimization_metric": {"kind": "f2_qed_pen", "weight": 10}}) == [
        "--metric-kind",
        "f2_qed_pen",
        "--metric-weight",
        "10.0",
    ]


def test_load_known_scores_prefers_objective_not_raw_f2(tmp_path):
    sys.path.insert(0, str(_ROOT / "src"))
    from docking_selection.analysis import load_known_scores
    from docking_selection.fingerprints import Fingerprinter
    from docking_selection.optimization_metric import OptimizationMetric

    smiles = "c1ccccc1"
    path = tmp_path / "seeds.json"
    path.write_text(
        json.dumps(
            {
                "target": "F2",
                "roles": {
                    "elite": [
                        {
                            "smiles": smiles,
                            "score": -11.2,  # raw F2
                            "qed": 0.8111,
                            "objective_score": -9.311,
                            "score_metric": "f2_qed_pen",
                        }
                    ]
                },
            }
        ),
        encoding="utf-8",
    )
    metric = OptimizationMetric(kind="f2_qed_pen", weight=10.0)
    known = load_known_scores(path, target="F2", metric=metric)
    key = Fingerprinter().canonical(smiles)
    assert known[key] == pytest.approx(-9.311)
