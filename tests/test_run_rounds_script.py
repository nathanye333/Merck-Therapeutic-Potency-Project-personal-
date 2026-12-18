"""Unit tests for scripts/run_rounds.py helpers (no live NRP)."""

from __future__ import annotations

import importlib.util
import csv
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_script():
    path = ROOT / "scripts" / "run_rounds.py"
    spec = importlib.util.spec_from_file_location("run_rounds_script", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_round_seed_option_applies_only_to_fresh_runs(monkeypatch):
    mod = _load_script()
    received = {}
    monkeypatch.setattr(mod, "run_multi_round", lambda **kwargs: received.update(kwargs) or 0)
    assert mod.main(["--round-seed", "123"]) == 0
    assert received["round_seed"] == 123 and received["run_id"] is None
    with pytest.raises(SystemExit):
        mod.main(["--run-id", "existing", "--round-seed", "123"])


def test_underlimit_reserve_outcomes_use_saved_measurements(tmp_path):
    mod = _load_script()
    with (tmp_path / "docking_results.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["candidate_id", "status", "measurement"])
        writer.writeheader()
        writer.writerow({"candidate_id": "hit", "status": "completed",
                         "measurement": json.dumps({"score": -13.4})})
        writer.writerow({"candidate_id": "failed", "status": "failed"})
    mod._write_underlimit_reserve_outcomes(tmp_path, {"selection": {
        "underlimit_plateau_enum": {
            "prior_run_best": -13.0,
            "selected": [{"candidate_id": "hit", "parent_score": -12.8},
                         {"candidate_id": "failed", "parent_score": -13.0}],
        },
    }})
    hit, failed = json.loads((tmp_path / "underlimit_reserve_outcomes.json").read_text())
    assert hit["improvement_vs_parent"] == 0.6
    assert hit["improvement_vs_run_best"] == 0.4
    assert failed["status"] == "failed"
    assert failed["improvement_vs_parent"] is None


def test_load_seeds_file_json_and_text(tmp_path):
    from workflow_controller.__main__ import load_seeds_file

    json_path = tmp_path / "seeds.json"
    json_path.write_text(json.dumps({"seeds": ["CCO", "c1ccccc1"]}), encoding="utf-8")
    assert load_seeds_file(json_path) == ("CCO", "c1ccccc1")

    list_path = tmp_path / "list.json"
    list_path.write_text(json.dumps(["CCN"]), encoding="utf-8")
    assert load_seeds_file(list_path) == ("CCN",)

    txt_path = tmp_path / "seeds.txt"
    txt_path.write_text("# comment\nCCO\n\nc1ccccc1\n", encoding="utf-8")
    assert load_seeds_file(txt_path) == ("CCO", "c1ccccc1")

    empty = tmp_path / "empty.txt"
    empty.write_text("\n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        load_seeds_file(empty)

    portfolio = tmp_path / "portfolio.json"
    portfolio.write_text(json.dumps({
        "target": "F2",
        "roles": {
            "elite": [{"smiles": "CCO", "score": -10.0}],
            "diverse": [{"smiles": "CCN", "score": -9.5}],
        },
    }), encoding="utf-8")
    assert load_seeds_file(portfolio) == ("CCO", "CCN")
    assert load_seeds_file(portfolio, target="F2") == ("CCO", "CCN")
    with pytest.raises(ValueError, match="target"):
        load_seeds_file(portfolio, target="OTHER")

    repo_portfolio = ROOT / "seeds.json"
    if repo_portfolio.is_file():
        loaded = load_seeds_file(repo_portfolio, target="F2")
        assert len(loaded) == 6
        assert all(isinstance(s, str) and s for s in loaded)


def test_load_config_resolves_seeds_file(tmp_path):
    from workflow_controller.__main__ import load_config

    seeds_path = tmp_path / "starting-seeds.json"
    seeds_path.write_text(json.dumps({"seeds": ["CCO", "CCN"]}), encoding="utf-8")
    proposals = tmp_path / "proposals.json"
    proposals.write_text(json.dumps({"proposals": []}), encoding="utf-8")

    def _demo_config(**round_extra):
        return {
            "mode": "demo",
            "round": {
                "run_id": "seed_file_test",
                "round_id": 1,
                "target": "F2",
                "max_proposals": 4,
                "docking_budget": 2,
                "docking_batch_size": 2,
                "seed": 1,
                **round_extra,
            },
            "proposals_file": str(proposals),
            "output_root": str(tmp_path / "runs"),
        }

    config_path = tmp_path / "team.json"
    config_path.write_text(json.dumps(_demo_config(seeds_file="starting-seeds.json")), encoding="utf-8")
    config, _, _ = load_config(config_path)
    assert config.seeds == ("CCO", "CCN")

    both = tmp_path / "both.json"
    both.write_text(json.dumps(_demo_config(seeds=["CCO"], seeds_file="starting-seeds.json")), encoding="utf-8")
    with pytest.raises(ValueError, match="seeds or round.seeds_file"):
        load_config(both)


def test_extract_round_metrics_and_traces(tmp_path):
    mod = _load_script()
    round_dir = tmp_path / "round_001"
    gen = round_dir / "generation" / "worker_001"
    gen.mkdir(parents=True)
    (round_dir / "round_spec.json").write_text(json.dumps({
        "round_id": "r1",
        "stop": False,
        "rationale_short": "explore first",
        "round_spec": {"mix": {"local": 1, "diverse": 3, "explore": 6}, "dock_k": 8, "n_propose": 50},
        "workers": [{"worker_id": "W01", "mode": "explore", "seed_id": None, "smiles": None,
                     "instruction": "broad", "n_propose": 5}],
        "meta": {"source": "rules"},
    }))
    (gen / "designer_request.json").write_text(json.dumps({
        "seed": {"seed_id": "W01", "mode": "explore", "instruction": "broad", "smiles": None},
    }))
    (gen / "designer_response.json").write_text(json.dumps({
        "mode": "explore",
        "candidates": [{"smiles": "CCO", "note": "alcohol"}],
        "meta": {"requested": 5, "accepted": 1, "attempts": 1, "warnings": ["partial"]},
    }))
    (round_dir / "generation" / "usage.json").write_text(json.dumps({"api_calls": 10, "tokens": {"total_tokens": 99}}))

    traces = mod.collect_agent_traces(round_dir)
    assert traces["planner"]["rationale_short"] == "explore first"
    assert traces["planner"]["mix"]["explore"] == 6
    assert traces["designers"][0]["accepted"] == 1
    assert traces["designers"][0]["warnings"] == ["partial"]

    analysis = {
        "improvement": {
            "best_this_round": {"candidate_id": "mol_x", "score": -9.1},
            "improved": True,
            "delta_vs_best": -0.2,
            "delta_vs_seed_baseline": -0.5,
            "rounds_since_improvement": 0,
            "last_improvement_round": 1,
        },
        "diversity": {"docked_this_round": {"n_scaffolds": 3, "internal_diversity": 0.7}},
        "novelty": {"docked_this_round": {"available": True, "fraction_novel_exact": 1.0, "mean_novelty": 0.4}},
        "success": {"success_rate_of_docked": 0.5, "n_success": 1},
        "elites": {"size": 2, "max_size": 10, "promoted": [{}], "demoted": [], "cross_mode_promotions": 1},
    }
    summary = {
        "status": "completed",
        "counts": {"proposed": 50, "predicted": 40, "docking_succeeded": 8},
        "best_docked_this_round": {"measurement": {"score": -9.1}},
        "best_docked_in_run": {"measurement": {"score": -9.1}},
        "budget": {"used": 8, "remaining": 32},
    }
    metrics = mod.extract_round_metrics(analysis, summary)
    assert metrics["potency"]["best_this_round"] == -9.1
    assert metrics["diversity"]["n_scaffolds"] == 3
    assert metrics["novelty"]["fraction_novel_exact"] == 1.0
    assert metrics["elites"]["n_promoted"] == 1
