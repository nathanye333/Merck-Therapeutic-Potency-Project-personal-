"""Unit tests for campaign meta-harness scoring, patches, and propose-only loop."""

from __future__ import annotations

import csv
import importlib.util
import json
from pathlib import Path

import pytest

from meta_harness.context import (
    build_campaign_diagnosis,
    build_symptoms,
    summarize_changes_tried,
    summarize_offline_wave_history,
    window_summaries,
)
from meta_harness.patch import (
    apply_auto_patch,
    parse_meta_response,
    set_dotted_path,
    validate_auto_patch,
)
from meta_harness.preflight import (
    rebase_config_paths,
    resolve_archive_path,
    resolve_seeds_path,
)
from meta_harness.propose import (
    build_meta_user_message,
    is_qed_pen_config,
    maybe_override_stale_offline_wave,
)
from meta_harness.repair import repair_config_constraints
from meta_harness.score import (
    campaign_score_from_run,
    is_better,
    passes_diversity_gate,
    top5pct_mean,
)

ROOT = Path(__file__).resolve().parents[1]


def _write_ranking(path: Path, scores: list[float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=["rank", "candidate_id", "score"])
        writer.writeheader()
        for i, score in enumerate(scores, start=1):
            writer.writerow({
                "rank": i,
                "candidate_id": f"mol_{i}",
                "score": score,
            })


def _write_round_metrics(
    path: Path,
    *,
    diversity: dict,
    best: float = -12.0,
    best_this_round: float | None = None,
    rounds_since_improvement: int = 0,
    success_rate: float = 0.1,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "best_dock_this_round": best if best_this_round is None else best_this_round,
        "best_dock_in_run": best,
        "diversity": diversity,
        "novelty": {"fraction_novel_exact": 1.0, "mean_novelty": 0.7},
        "potency": {
            "success_rate_of_docked": success_rate,
            "n_success": 1,
            "rounds_since_improvement": rounds_since_improvement,
            "best_this_round": best if best_this_round is None else best_this_round,
        },
    }), encoding="utf-8")


def test_window_summaries_every_five_rounds(tmp_path: Path):
    run_dir = tmp_path / "camp"
    for rid in range(1, 13):
        round_dir = run_dir / f"round_{rid:03d}"
        _write_ranking(round_dir / "docking_ranking.csv", [-10.0 - rid * 0.1])
        _write_round_metrics(
            round_dir / "round_metrics.json",
            diversity={"n_scaffolds": 3 + (rid % 3), "internal_diversity": 0.5},
            best=-10.0 - rid * 0.1,
            best_this_round=-10.0 - rid * 0.05,
            rounds_since_improvement=max(0, rid - 3),
        )
        (round_dir / "strategy_decision.json").write_text(json.dumps({
            "stance": "exploit_lineage" if rid < 8 else "explore",
            "rationale": f"r{rid}",
        }), encoding="utf-8")
        (round_dir / "agent_traces.json").write_text(json.dumps({
            "planner": {
                "mix": {"local": 5, "diverse": 0, "explore": 3},
                "rationale_short": f"plan {rid}",
            },
            "critic": {
                "status": "completed",
                "findings": [{"category": "plateau", "text": "no gain"}] if rid >= 6 else [],
                "next_steps": [{"action": "diversify", "text": "open explore"}],
            },
        }), encoding="utf-8")

    diagnosis = build_campaign_diagnosis(run_dir, prior_trials=[], window_size=5)
    assert diagnosis["n_rounds_observed"] == 12
    assert len(diagnosis["windows"]) == 3  # 1-5, 6-10, 11-12
    assert diagnosis["windows"][0]["rounds"] == "1-5"
    assert diagnosis["windows"][1]["rounds"] == "6-10"
    assert "plateau" in " ".join(diagnosis["symptoms"]) or any(
        "plateau" in str(s) for s in diagnosis["symptoms"]
    )
    assert diagnosis["windows"][1]["findings"]

    msg = build_meta_user_message(
        champion_config={"selection": {"weights": {"potency": 1.0}}, "planner": {}, "analysis": {}},
        campaign_score={"top5pct_mean": -12.0},
        diagnosis=diagnosis,
    )
    assert "windows" in msg
    assert "changes_tried" in msg
    assert "symptoms" in msg


def test_summarize_changes_tried_avoid_repeating():
    summary = summarize_changes_tried([
        {
            "trial_id": "t01",
            "auto_patch": {"planner": {"enum_edits_n": 20}},
            "kept": False,
            "baseline_score": {"top5pct_mean": -12.0},
            "trial_score": {"top5pct_mean": -11.5},
            "rationale": "more enum",
        },
        {
            "trial_id": "t02",
            "auto_patch": {"selection": {"weights": {"potency": 0.7, "diversity": 0.2, "novelty": 0.1}}},
            "kept": True,
            "baseline_score": {"top5pct_mean": -12.0},
            "trial_score": {"top5pct_mean": -12.5},
            "rationale": "weight potency",
        },
    ])
    assert "planner.enum_edits_n" in summary["avoid_repeating"][0]
    assert "kept:" in summary["one_liner"]
    assert summary["trials"][1]["kept"] is True


def test_top5pct_mean_basic():
    # 20 scores: best 5% → 1 molecule (the minimum / best under minimize)
    scores = list(range(-20, 0))  # -20 best
    assert top5pct_mean(scores, direction="minimize", fraction=0.05) == -20.0
    # 40 scores → top 5% = 2 molecules
    scores40 = list(range(-40, 0))
    assert top5pct_mean(scores40, direction="minimize", fraction=0.05) == pytest.approx(-39.5)
    assert top5pct_mean([], direction="minimize") is None
    assert top5pct_mean([-1.0], direction="minimize") == -1.0


def test_campaign_score_and_diversity_gate(tmp_path: Path):
    run_dir = tmp_path / "run_a"
    _write_ranking(run_dir / "round_001" / "docking_ranking.csv", [-10.0, -11.0, -12.0, -9.0])
    _write_ranking(run_dir / "round_002" / "docking_ranking.csv", [-13.0, -8.0])
    _write_round_metrics(
        run_dir / "round_002" / "round_metrics.json",
        diversity={
            "n_scaffolds": 5,
            "internal_diversity": 0.5,
            "mean_nearest_neighbor_similarity": 0.4,
            "scaffold_entropy": 1.2,
        },
        best=-13.0,
    )
    score = campaign_score_from_run(run_dir)
    assert score["n_docked"] == 6
    assert score["best_dock"] == -13.0
    assert score["top5pct_mean"] == -13.0  # max(1, int(6*0.05))=1 → best only
    assert score["diversity"]["n_scaffolds"] == 5

    baseline = score
    good_trial = {
        "top5pct_mean": -14.0,
        "diversity": {"n_scaffolds": 5, "internal_diversity": 0.48},
    }
    assert passes_diversity_gate(baseline, good_trial, factor=0.85)
    assert is_better(baseline, good_trial, factor=0.85)

    collapsed = {
        "top5pct_mean": -15.0,
        "diversity": {"n_scaffolds": 1, "internal_diversity": 0.1},
    }
    assert not passes_diversity_gate(baseline, collapsed, factor=0.85)
    assert not is_better(baseline, collapsed, factor=0.85)

    worse = {
        "top5pct_mean": -12.0,
        "diversity": {"n_scaffolds": 5, "internal_diversity": 0.5},
    }
    assert not is_better(baseline, worse, factor=0.85)


def test_validate_and_apply_auto_patch_rejects_unknown():
    with pytest.raises(ValueError, match="Unknown selection"):
        validate_auto_patch({"selection": {"epsilon": 0.1}})
    with pytest.raises(ValueError, match="Unknown planner"):
        validate_auto_patch({"planner": {"objective_prompt": "nope"}})
    with pytest.raises(ValueError, match="Unknown auto_patch"):
        validate_auto_patch({"round": {"seed": 1}})

    patch = validate_auto_patch({
        "selection": {"weights": {"potency": 2, "diversity": 1, "novelty": 1}},
        "planner": {"enum_edits_n": 12},
        "analysis": {
            "elite_size": 8,
            "success_score_threshold": -15.0,
            "elite_score_threshold": -11.0,
        },
    })
    assert patch["selection"]["weights"]["potency"] == pytest.approx(0.5)
    assert patch["planner"]["enum_edits_n"] == 12
    assert patch["analysis"]["elite_score_threshold"] == pytest.approx(-11.0)

    config = {
        "selection": {"weights": {"potency": 0.55, "diversity": 0.25, "novelty": 0.2}},
        "planner": {
            "enum_edits_enabled": True,
            "enum_edits_n": 4,
            "objective_prompt": "keep me",
        },
        "analysis": {"elite_size": 10},
    }
    merged = apply_auto_patch(config, {
        "selection": {"weights": {"potency": 0.7, "diversity": 0.2, "novelty": 0.1}},
        "planner": {"enum_edits_n": 12},
    })
    assert merged["planner"]["enum_edits_n"] == 12
    assert merged["planner"]["objective_prompt"] == "keep me"
    assert sum(merged["selection"]["weights"].values()) == pytest.approx(1.0)


def test_apply_auto_patch_drops_inactive_tool_budgets():
    from meta_harness.patch import extract_whitelisted_excerpt

    config = {
        "selection": {},
        "planner": {
            "enum_edits_enabled": True,
            "enum_edits_n": 8,
            "ga_mutate_enabled": False,
            "crossover_enabled": True,
            "crossover_n": 16,
        },
        "analysis": {},
    }
    excerpt = extract_whitelisted_excerpt(config)
    assert "ga_mutate_n" in excerpt["inactive_planner_knobs"]
    assert "ga_mutate_n" not in excerpt["planner"]

    merged = apply_auto_patch(
        config,
        {"planner": {"ga_mutate_n": 48, "crossover_n": 24}},
    )
    assert "ga_mutate_n" not in merged["planner"]
    assert merged["planner"]["crossover_n"] == 24


def test_parse_meta_response_splits_suggestions():
    raw = """```json
    {
      "decision": "restart",
      "rationale": "push enum",
      "auto_patch": {"planner": {"enum_edits_n": 20}},
      "suggestions": [
        {"path": "planner.objective_prompt", "proposed": "Focus LE", "why": "clearer"}
      ]
    }
    ```"""
    parsed = parse_meta_response(raw)
    assert parsed["decision"] == "restart"
    assert parsed["rationale"] == "push enum"
    assert parsed["auto_patch"]["planner"]["enum_edits_n"] == 20
    assert parsed["suggestions"][0]["path"] == "planner.objective_prompt"
    assert parsed["wave"] is None

    resumed = parse_meta_response({
        "decision": "resume",
        "auto_patch": {"planner": {"enum_edits_n": 9}},
        "suggestions": [],
    })
    assert resumed["decision"] == "resume"
    assert resumed["auto_patch"] == {}
    assert resumed["wave"] is None

    with pytest.raises(ValueError, match="suggestion"):
        parse_meta_response({
            "auto_patch": {},
            "suggestions": [{"path": "round.seeds_file", "proposed": "x"}],
        })


def test_set_dotted_path():
    cfg = set_dotted_path({"planner": {"objective": "a"}}, "planner.objective_prompt", "hello")
    assert cfg["planner"]["objective_prompt"] == "hello"
    assert cfg["planner"]["objective"] == "a"


def _load_meta_loop():
    path = ROOT / "scripts" / "meta_campaign_loop.py"
    spec = importlib.util.spec_from_file_location("meta_campaign_loop_script", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_discover_run_dir_matches_fresh_run_truncated_prefix(tmp_path: Path):
    module = _load_meta_loop()
    configured_id = "team_f2_qed_pen_" + "x" * 80
    config_dir = tmp_path / "configs"
    runs_dir = tmp_path / "runs"
    config_dir.mkdir()
    runs_dir.mkdir()
    config_path = config_dir / "campaign.json"
    config_path.write_text(json.dumps({
        "output_root": "../runs",
        "round": {"run_id": configured_id},
    }), encoding="utf-8")
    fresh_dir = runs_dir / f"{configured_id[:67]}_0123456789ab"
    fresh_dir.mkdir()

    assert module._discover_run_dir(config_path) == fresh_dir


def test_propose_only_writes_suggestions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    module = _load_meta_loop()

    run_dir = tmp_path / "baseline_run"
    _write_ranking(run_dir / "round_001" / "docking_ranking.csv", [-14.0, -13.0, -12.0, -11.0])
    _write_round_metrics(
        run_dir / "round_001" / "round_metrics.json",
        diversity={"n_scaffolds": 4, "internal_diversity": 0.55},
        best=-14.0,
    )
    (run_dir / "multi_round_report.json").write_text(json.dumps({
        "run_id": "baseline_run",
        "history": [{"round_id": 1, "metrics": {"best_dock_in_run": -14.0}}],
    }), encoding="utf-8")

    config_path = tmp_path / "champion.json"
    config_path.write_text(json.dumps({
        "mode": "team",
        "round": {"run_id": "meta_test_series", "round_id": 1, "target": "F2",
                  "max_proposals": 4, "docking_budget": 2, "docking_batch_size": 2, "seed": 1},
        "output_root": str(tmp_path / "runs"),
        "selection": {"weights": {"potency": 0.5, "diversity": 0.3, "novelty": 0.2}},
        "planner": {"enum_edits_n": 4, "objective_prompt": "old"},
        "analysis": {"elite_size": 5, "success_score_threshold": -12.0},
    }), encoding="utf-8")

    monkeypatch.setattr(module, "META_ROOT", tmp_path / "meta")
    monkeypatch.setattr(module, "META_TRIALS_DIR", tmp_path / "meta_trials")
    monkeypatch.setattr(module, "load_config", lambda *_a, **_k: None)

    def fake_propose(**kwargs):
        return {
            "decision": "restart",
            "rationale": "more enum",
            "auto_patch": {"planner": {"enum_edits_n": 16}},
            "suggestions": [{
                "path": "planner.objective_prompt",
                "proposed": "new prompt",
                "why": "focus",
            }],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            "model": "fake",
            "call": {"temperature": 0.4, "enable_thinking": False, "model": "fake"},
            "messages": [
                {"role": "system", "content": "meta system"},
                {"role": "user", "content": "meta user payload"},
            ],
            "raw_text": '{"decision":"restart","rationale":"more enum","auto_patch":{"planner":{"enum_edits_n":16}}}',
        }

    code = module.run_meta_loop(
        config_path=config_path,
        rounds=100,
        trials=1,
        env_file=None,
        from_run=run_dir,
        propose_only=True,
        verbose=False,
        model="fake",
        diversity_factor=0.85,
        refresh_seeds=False,
        harvest_archive=False,
        propose_fn=fake_propose,
    )
    assert code == 0
    series_dir = tmp_path / "meta" / "meta_test_series"
    suggestions = (series_dir / "suggestions.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(suggestions) == 1
    sug = json.loads(suggestions[0])
    assert sug["proposed"] == "new prompt"
    trials = (series_dir / "trials.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert json.loads(trials[0])["propose_only"] is True
    trial_configs = list((tmp_path / "meta_trials").glob("*.json"))
    assert trial_configs
    patched = json.loads(trial_configs[0].read_text(encoding="utf-8"))
    assert patched["planner"]["enum_edits_n"] == 16
    assert patched["planner"]["objective_prompt"] == "old"
    proposal_files = list(series_dir.glob("proposal_*.json"))
    assert proposal_files
    proposal = json.loads(proposal_files[0].read_text(encoding="utf-8"))
    assert proposal["raw_text"]
    assert proposal["messages"]
    assert proposal["call"]["enable_thinking"] is False
    assert proposal.get("diagnosis")
    assert list(series_dir.glob("diagnosis_*.json"))


def test_keep_revert_with_mocked_campaign(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    module = _load_meta_loop()

    def make_run(name: str, top: float, scaffolds: int) -> Path:
        run_dir = tmp_path / "runs" / name
        _write_ranking(run_dir / "round_001" / "docking_ranking.csv", [top, top + 1, top + 2])
        _write_round_metrics(
            run_dir / "round_001" / "round_metrics.json",
            diversity={"n_scaffolds": scaffolds, "internal_diversity": 0.5},
            best=top,
        )
        (run_dir / "campaign_score.json").write_text(json.dumps({
            "top5pct_mean": top,
            "best_dock": top,
            "diversity": {"n_scaffolds": scaffolds, "internal_diversity": 0.5},
            "n_docked": 3,
        }), encoding="utf-8")
        return run_dir

    baseline = make_run("baseline", -14.0, 5)
    better = make_run("better", -15.0, 5)

    config_path = tmp_path / "champion.json"
    config_path.write_text(json.dumps({
        "mode": "team",
        "round": {"run_id": "keep_series", "round_id": 1, "target": "F2",
                  "max_proposals": 4, "docking_budget": 2, "docking_batch_size": 2, "seed": 1},
        "selection": {"weights": {"potency": 0.5, "diversity": 0.3, "novelty": 0.2}},
        "planner": {"enum_edits_n": 4},
        "analysis": {"elite_size": 5},
    }), encoding="utf-8")

    monkeypatch.setattr(module, "META_ROOT", tmp_path / "meta")
    monkeypatch.setattr(module, "META_TRIALS_DIR", tmp_path / "meta_trials")
    monkeypatch.setattr(module, "load_config", lambda *_a, **_k: None)

    launches: list[Path] = []

    def fake_launch(cfg: Path, **_kw):
        launches.append(cfg)
        return better

    preflight_calls: list[str] = []

    def fake_preflight(cfg, cfg_path, **kwargs):
        preflight_calls.append(str(cfg_path))
        return {
            "refresh_seeds": {"skipped": False, "out": "/tmp/seeds.json"},
            "harvest_archive": {
                "skipped": False,
                "out": "/tmp/archive.json",
                "members": 3,
                "sources": 1,
                "global_backtrack_enabled": False,
            },
        }

    code = module.run_meta_loop(
        config_path=config_path,
        rounds=100,
        trials=1,
        env_file=None,
        from_run=baseline,
        propose_only=False,
        verbose=False,
        model="fake",
        diversity_factor=0.85,
        refresh_seeds=True,
        harvest_archive=True,
        run_campaign_fn=fake_launch,
        preflight_fn=fake_preflight,
        interrupt_rsi=0,
        propose_fn=lambda **_k: {
            "decision": "restart",
            "rationale": "x",
            "auto_patch": {"planner": {"enum_edits_n": 9}},
            "suggestions": [],
            "usage": {"total_tokens": 3},
            "model": "fake",
            "call": {"temperature": 0.4, "enable_thinking": False, "model": "fake"},
            "messages": [{"role": "user", "content": "hi"}],
            "raw_text": "{}",
        },
    )
    assert code == 0
    assert launches
    assert preflight_calls, "preflight should run before trial campaign launch"
    trial_row = json.loads((tmp_path / "meta" / "keep_series" / "trials.jsonl").read_text().strip())
    assert trial_row["kept"] is True
    champion = tmp_path / "meta_trials" / "keep_series_champion.json"
    assert champion.is_file()
    assert json.loads(champion.read_text())["planner"]["enum_edits_n"] == 9
    assert list((tmp_path / "meta" / "keep_series").glob("preflight_*.json"))


def test_rsi_interrupt_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    module = _load_meta_loop()

    def make_run(name: str, top: float, scaffolds: int = 5) -> Path:
        run_dir = tmp_path / "runs" / name
        _write_ranking(run_dir / "round_001" / "docking_ranking.csv", [top, top + 1])
        _write_round_metrics(
            run_dir / "round_001" / "round_metrics.json",
            diversity={"n_scaffolds": scaffolds, "internal_diversity": 0.5},
            best=top,
            rounds_since_improvement=20,
        )
        (run_dir / "campaign_score.json").write_text(json.dumps({
            "top5pct_mean": top,
            "best_dock": top,
            "diversity": {"n_scaffolds": scaffolds, "internal_diversity": 0.5},
            "n_docked": 2,
        }), encoding="utf-8")
        return run_dir

    interrupted = make_run("interrupted", -14.0)
    (interrupted / "meta_interrupt.json").write_text(json.dumps({
        "reason": "rsi",
        "rsi": 20,
        "threshold": 20,
        "round_id": 20,
        "run_id": "interrupted",
        "next_round_id": 21,
    }), encoding="utf-8")
    resumed = make_run("interrupted", -14.2)  # same dir overwritten ok
    # ensure interrupt cleared path after resume mock: leave file; handler resumes via launch

    config_path = tmp_path / "champion.json"
    config_path.write_text(json.dumps({
        "mode": "team",
        "round": {"run_id": "rsi_series", "round_id": 1, "target": "F2",
                  "max_proposals": 4, "docking_budget": 2, "docking_batch_size": 2, "seed": 1},
        "selection": {"weights": {"potency": 0.5, "diversity": 0.3, "novelty": 0.2}},
        "planner": {"enum_edits_n": 4},
        "analysis": {"elite_size": 5},
    }), encoding="utf-8")

    monkeypatch.setattr(module, "META_ROOT", tmp_path / "meta")
    monkeypatch.setattr(module, "META_TRIALS_DIR", tmp_path / "meta_trials")
    monkeypatch.setattr(module, "load_config", lambda *_a, **_k: None)

    launches: list[dict] = []

    def fake_launch(cfg: Path, **kwargs):
        launches.append({"cfg": str(cfg), **kwargs})
        if kwargs.get("run_id") == "interrupted":
            # resume segment — no interrupt
            if (interrupted / "meta_interrupt.json").exists():
                (interrupted / "meta_interrupt.json").unlink()
            return {"run_dir": interrupted, "run_id": "interrupted", "interrupt": None}
        # first launch returns interrupt
        return {"run_dir": interrupted, "run_id": "interrupted", "interrupt": {
            "reason": "rsi", "rsi": 20, "threshold": 20,
            "round_id": 20, "run_id": "interrupted", "next_round_id": 21,
        }}

    code = module.run_meta_loop(
        config_path=config_path,
        rounds=40,
        trials=1,
        env_file=None,
        from_run=None,
        propose_only=False,
        verbose=False,
        model="fake",
        diversity_factor=0.85,
        refresh_seeds=False,
        harvest_archive=False,
        interrupt_rsi=20,
        run_campaign_fn=fake_launch,
        propose_fn=lambda **kw: {
            "decision": "resume" if kw.get("mode") == "rsi_interrupt" else "stop",
            "rationale": "keep going",
            "auto_patch": {},
            "suggestions": [],
            "usage": {},
            "model": "fake",
            "call": {},
            "messages": [],
            "raw_text": "{}",
        },
    )
    assert code == 0
    assert any(c.get("run_id") == "interrupted" for c in launches)
    trials = list((tmp_path / "meta" / "rsi_series").glob("proposal_interrupt_*.json"))
    assert trials
    assert json.loads(trials[0].read_text())["decision"] == "resume"


def test_resolve_seeds_and_archive_paths(tmp_path: Path):
    cfg_path = tmp_path / "team.json"
    cfg = {
        "round": {"seeds_file": "seeds-local.json"},
        "planner": {
            "global_backtrack_path": "../data/f2_inlimit_near_hits_backtrack.json",
        },
    }
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    seeds = resolve_seeds_path(cfg, cfg_path)
    assert seeds == (tmp_path / "seeds-local.json").resolve()
    archive = resolve_archive_path(cfg, cfg_path)
    assert archive.name == "f2_inlimit_near_hits_backtrack.json"


def test_rebase_config_paths_for_meta_trials(tmp_path: Path):
    src = tmp_path / "configs"
    dest = src / "meta_trials"
    src.mkdir()
    dest.mkdir()
    (src / "seeds-le155-focus153.json").write_text("{}", encoding="utf-8")
    cfg = {
        "round": {"seeds_file": "seeds-le155-focus153.json"},
        "output_root": "../runs",
        "analysis": {"seed_scores_file": "seeds-le155-focus153.json"},
        "planner": {"global_backtrack_path": "../data/f2_inlimit_near_hits_backtrack.json"},
        "scoring": {"model_path": "../models/x.ckpt", "metadata_path": "../models/m.json"},
        "evaluation": {
            "context": {
                "dataset_dir": "../models/f2_pic50/dataset_v1",
                "assay_snapshot_dir": "../models/f2_pic50_data_audit",
                "documents": ["../docs/critic-project-context.md"],
            }
        },
    }
    rebase_config_paths(cfg, src_dir=src, dest_dir=dest)
    assert cfg["round"]["seeds_file"] == "../seeds-le155-focus153.json"
    assert cfg["analysis"]["seed_scores_file"] == "../seeds-le155-focus153.json"
    assert cfg["output_root"] == "../../runs"
    assert cfg["planner"]["global_backtrack_path"] == "../../data/f2_inlimit_near_hits_backtrack.json"
    assert cfg["scoring"]["model_path"] == "../../models/x.ckpt"
    assert cfg["evaluation"]["context"]["dataset_dir"] == "../../models/f2_pic50/dataset_v1"
    assert cfg["evaluation"]["context"]["assay_snapshot_dir"] == "../../models/f2_pic50_data_audit"
    assert cfg["evaluation"]["context"]["documents"] == ["../../docs/critic-project-context.md"]
    # Resolved paths must match the originals under configs/.
    assert (dest / cfg["round"]["seeds_file"]).resolve() == (src / "seeds-le155-focus153.json").resolve()
    assert (dest / cfg["output_root"]).resolve() == (tmp_path / "runs").resolve()
    assert (dest / cfg["evaluation"]["context"]["dataset_dir"]).resolve() == (
        tmp_path / "models" / "f2_pic50" / "dataset_v1"
    ).resolve()


def test_repair_clamps_n_workers_product_to_max_proposals():
    cfg = {
        "round": {"max_proposals": 64},
        "planner": {"n_workers": 8, "n_per_worker": 10},
    }
    fixes = repair_config_constraints(cfg)
    assert cfg["planner"]["n_workers"] * cfg["planner"]["n_per_worker"] <= 64
    assert cfg["planner"]["n_per_worker"] == 8
    assert cfg["planner"]["n_workers"] == 8
    assert any("max_proposals" in note for note in fixes)


def test_repair_no_op_when_product_already_fits():
    cfg = {
        "round": {"max_proposals": 64},
        "planner": {"n_workers": 8, "n_per_worker": 5},
    }
    assert repair_config_constraints(cfg) == []
    assert cfg["planner"]["n_per_worker"] == 5


def test_meta_user_message_includes_validation_error_and_max_proposals():
    msg = build_meta_user_message(
        champion_config={
            "round": {"max_proposals": 64},
            "planner": {"n_workers": 8, "n_per_worker": 5},
            "selection": {},
            "analysis": {},
        },
        campaign_score={"top5pct_mean": -12.0},
        validation_error="planner.n_workers * n_per_worker must be <= round.max_proposals",
    )
    assert "validation_error" in msg
    assert "max_proposals" in msg
    assert "64" in msg


def test_write_trial_config_repairs_invalid_topology(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = ROOT / "scripts" / "meta_campaign_loop.py"
    spec = importlib.util.spec_from_file_location("meta_campaign_loop_repair", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    trials_dir = tmp_path / "meta_trials"
    trials_dir.mkdir()
    monkeypatch.setattr(module, "META_TRIALS_DIR", trials_dir)
    monkeypatch.setattr(module, "load_config", lambda *_a, **_k: None)

    champion = {
        "mode": "team",
        "round": {
            "run_id": "series",
            "max_proposals": 64,
            "seeds_file": "seeds.json",
        },
        "planner": {"n_workers": 8, "n_per_worker": 5},
        "selection": {},
        "analysis": {},
    }
    source = tmp_path / "configs" / "champ.json"
    source.parent.mkdir(parents=True)
    source.write_text("{}", encoding="utf-8")
    (source.parent / "seeds.json").write_text("{}", encoding="utf-8")

    out_path, repairs = module._write_trial_config(
        champion_config=champion,
        auto_patch={"planner": {"n_per_worker": 10}},
        trial_id="t_bad_topo",
        series="series",
        env_file=None,
        source_config_path=source,
    )
    written = json.loads(out_path.read_text(encoding="utf-8"))
    assert written["planner"]["n_workers"] * written["planner"]["n_per_worker"] <= 64
    assert any("max_proposals" in note for note in repairs)


def test_propose_validated_retry_then_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    path = ROOT / "scripts" / "meta_campaign_loop.py"
    spec = importlib.util.spec_from_file_location("meta_campaign_loop_retry", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    trials_dir = tmp_path / "meta_trials"
    trials_dir.mkdir()
    monkeypatch.setattr(module, "META_TRIALS_DIR", trials_dir)

    calls: list[str | None] = []

    def fake_propose(**kwargs):
        calls.append(kwargs.get("validation_error"))
        return {
            "decision": "restart",
            "rationale": "try again",
            "auto_patch": {"planner": {"n_per_worker": 10}},
            "suggestions": [],
        }

    def boom_load(*_a, **_k):
        raise ValueError("still invalid after repair")

    monkeypatch.setattr(module, "load_config", boom_load)
    monkeypatch.setattr(module, "repair_config_constraints", lambda _c: [])

    from rich.console import Console

    champion = {
        "mode": "team",
        "round": {"run_id": "s", "max_proposals": 64},
        "planner": {"n_workers": 8, "n_per_worker": 5},
    }
    source = tmp_path / "champ.json"
    source.write_text("{}", encoding="utf-8")

    proposal, out, repairs = module._propose_validated_trial(
        propose=fake_propose,
        console=Console(force_terminal=False),
        champion_config=champion,
        champion_path=source,
        campaign_score={"top5pct_mean": -1.0},
        prior_trials=[],
        history_summary=[],
        diagnosis={},
        interrupt=None,
        mode="end_of_campaign",
        run_dir=None,
        env_file=None,
        model="x",
        trial_id="t_retry",
        series="s",
        max_attempts=2,
    )
    assert out is None
    assert proposal["decision"] == "resume"
    assert proposal.get("validation_exhausted") is True
    assert calls[0] is None
    assert calls[1] is not None and "still invalid" in calls[1]
    assert repairs == []


def test_apply_meta_suggestion_script(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = ROOT / "scripts" / "apply_meta_suggestion.py"
    spec = importlib.util.spec_from_file_location("apply_meta_suggestion_script", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)

    series = "apply_series"
    meta_dir = tmp_path / "meta" / series
    meta_dir.mkdir(parents=True)
    champion = tmp_path / "champ.json"
    champion.write_text(json.dumps({
        "mode": "demo",
        "round": {
            "run_id": "apply_series",
            "round_id": 1,
            "target": "F2",
            "max_proposals": 2,
            "docking_budget": 1,
            "docking_batch_size": 1,
            "seed": 1,
            "proposals_file": str(tmp_path / "proposals.json"),
        },
        "planner": {"objective_prompt": "old"},
    }), encoding="utf-8")
    (tmp_path / "proposals.json").write_text(json.dumps({"proposals": []}), encoding="utf-8")

    suggestion_id = "t01_abc_planner_objective_prompt"
    (meta_dir / "suggestions.jsonl").write_text(json.dumps({
        "id": suggestion_id,
        "path": "planner.objective_prompt",
        "proposed": "reviewed prompt",
        "why": "human ok",
        "champion_config": str(champion),
    }) + "\n", encoding="utf-8")

    monkeypatch.setattr(module, "META_ROOT", tmp_path / "meta")
    monkeypatch.setattr(module, "META_TRIALS_DIR", tmp_path / "meta_trials")
    monkeypatch.setattr(module, "load_config", lambda *_a, **_k: None)

    out = module.apply_suggestion(
        series=series,
        suggestion_id=suggestion_id,
        config_path=None,
        out_path=None,
        env_file=None,
        run_id_suffix="x",
    )
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["planner"]["objective_prompt"] == "reviewed prompt"
    assert "sug_x" in data["round"]["run_id"]


def test_qed_pen_diagnosis_uses_f_not_raw_vina(tmp_path: Path):
    """Meta windows/symptoms must track f, not raw Vina, for f2_qed_pen runs."""
    run_dir = tmp_path / "qed_camp"
    round_dir = run_dir / "round_001"
    _write_ranking(round_dir / "docking_ranking.csv", [-8.8, -8.5, -8.2])
    round_dir.mkdir(parents=True, exist_ok=True)
    (round_dir / "round_metrics.json").write_text(json.dumps({
        "score_display": "f2_qed_pen",
        "best_dock_this_round": -15.3,  # raw Vina (greasy)
        "best_dock_in_run": -15.3,
        "best_objective_this_round": -8.84,
        "best_objective_in_run": -8.84,
        "diversity": {"n_scaffolds": 7, "internal_diversity": 0.78},
        "novelty": {"fraction_novel_exact": 1.0, "mean_novelty": 0.67},
        "potency": {
            "best_this_round": -8.84,
            "success_rate_of_docked": 0.0,
            "n_success": 0,
            "rounds_since_improvement": 19,
        },
    }), encoding="utf-8")

    champion = {
        "optimization_metric": {"kind": "f2_qed_pen", "weight": 10.0, "direction": "minimize"},
        "planner": {"soft_threshold": -9.5, "display_score": "f2_qed_pen"},
        "selection": {},
        "analysis": {},
    }
    diagnosis = build_campaign_diagnosis(
        run_dir,
        prior_trials=[],
        window_size=5,
        champion_config=champion,
    )
    assert diagnosis["score_display"] == "f2_qed_pen"
    assert diagnosis["windows"][0]["best_dock_min"] == pytest.approx(-8.84)
    assert diagnosis["windows"][0]["run_best_end"] == pytest.approx(-8.84)
    assert "near_threshold_gap" not in diagnosis["symptoms"]
    assert "near_soft_threshold_gap" not in diagnosis["symptoms"]  # -8.84 is > -9.5+0.5

    score = campaign_score_from_run(run_dir)
    assert score["best_dock_in_run"] == pytest.approx(-8.84)
    assert score["score_display"] == "f2_qed_pen"
    # Ranking scores are already f-units; expose explicit alias for meta telemetry.
    assert score["top5pct_mean"] == pytest.approx(-8.8)
    assert score["top5pct_mean_f"] == pytest.approx(-8.8)
    assert score["top5pct_mean_f"] == score["top5pct_mean"]

    msg = build_meta_user_message(
        champion_config=champion,
        campaign_score=score,
        diagnosis=diagnosis,
    )
    payload = json.loads(msg.split("\n\n", 1)[1])
    assert "offline_wave" in payload["allowed_decisions"]
    assert payload["offline_wave_recipes"] == ["qed_pen_local_sar"]
    assert "qed_pen_local_sar" in payload["offline_wave_notes"]
    assert "ha37_contract" not in payload["offline_wave_recipes"]
    assert is_qed_pen_config(champion)
    assert "f2_qed_pen" in payload["guidance"]
    assert "qed_pen_local_sar" in payload["guidance"]


def test_offline_wave_history_marks_empty_queue_loop():
    prior = [
        {
            "decision": "offline_wave",
            "wave": {"parents": ["AAA", "BBB"]},
            "wave_result": {"status": "empty_queue", "n_promoted": 0},
        },
        {
            "decision": "offline_wave",
            "wave": {"parents": ["AAA", "CCC"]},
            "wave_result": {"status": "completed", "n_promoted": 0},
        },
    ]
    hist = summarize_offline_wave_history(prior)
    assert hist["prefer_restart"] is True
    assert hist["consecutive_unproductive"] == 2
    assert "AAA" in hist["avoid_parents"]
    assert "CCC" in hist["avoid_parents"]

    parsed = maybe_override_stale_offline_wave(
        {
            "decision": "offline_wave",
            "wave": {"recipe": "qed_pen_local_sar", "parents": ["AAA"]},
            "auto_patch": {},
            "rationale": "try again",
        },
        prior_trials=prior,
        mode="end_of_campaign",
    )
    assert parsed["decision"] == "restart"
    assert parsed.get("wave") is None
    assert parsed["auto_patch"]["selection"]["mode_allocation"]["explore"] > 0
    assert parsed["offline_wave_override"]["reason"] == "stale_or_empty_queue_loop"

    msg = build_meta_user_message(
        champion_config={
            "optimization_metric": {"kind": "f2_qed_pen"},
            "selection": {},
            "planner": {"soft_threshold": -12.5},
            "analysis": {},
            "round": {"max_proposals": 64},
        },
        campaign_score={"best_dock": -12.4},
        prior_trials=prior,
        wave_parent_candidates=[
            {"smiles": "AAA", "score": -12.4},
            {"smiles": "ZZZ", "score": -11.9},
        ],
    )
    payload = json.loads(msg.split("\n\n", 1)[1])
    assert payload["offline_wave_history"]["prefer_restart"] is True
    assert "offline_wave_block" in payload
    assert payload["wave_parent_candidates"][0]["smiles"] == "ZZZ"


def test_near_threshold_gap_still_fires_for_raw_docking():
    snaps = [{
        "score_display": "docking",
        "best_dock_in_run": -15.3,
        "rounds_since_improvement": 2,
        "success_rate_of_docked": 0.1,
        "n_scaffolds": 5,
        "mix": {"local": 4, "diverse": 0, "explore": 4},
        "stance": "balanced",
        "findings": [],
    }]
    assert "near_threshold_gap" in build_symptoms(snaps)


def test_qed_pen_near_soft_threshold_gap():
    snaps = [{
        "score_display": "f2_qed_pen",
        "best_dock_in_run": -9.2,
        "rounds_since_improvement": 3,
        "success_rate_of_docked": 0.1,
        "n_scaffolds": 5,
        "mix": {"local": 4, "diverse": 0, "explore": 4},
        "stance": "balanced",
        "findings": [],
    }]
    symptoms = build_symptoms(snaps, soft_threshold=-9.5)
    assert "near_threshold_gap" not in symptoms
    assert "near_soft_threshold_gap" in symptoms
