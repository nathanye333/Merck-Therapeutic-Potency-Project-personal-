"""Tests for named offline_wave recipes, schema validation, and meta wiring."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from meta_harness.offline_wave import (
    DEFAULT_PROMOTE_THRESHOLD,
    RECIPE_NAMES,
    apply_pose_guidance,
    dock_queue_content_hash,
    expand_wave_candidates,
    filter_dock_queue,
    in_limit,
    keeps_me_and_fluorines,
    merge_promoted_into_seeds,
    promoted_seed_payload,
    run_offline_wave,
    validate_wave_spec,
)
from meta_harness.patch import parse_meta_response
from meta_harness.propose import build_meta_user_message

ROOT = Path(__file__).resolve().parents[1]


def test_validate_wave_spec_defaults_and_rejects_unknown():
    spec = validate_wave_spec({"recipe": "ha37_contract"})
    assert spec["recipe"] == "ha37_contract"
    assert spec["dock_budget"] == 48
    assert spec["seed"] == 974528263
    assert spec["dry_run"] is False
    assert spec["promote_threshold"] == DEFAULT_PROMOTE_THRESHOLD == -15.2
    assert spec["force"] is False
    assert spec["score_metric"] == "docking"

    with pytest.raises(ValueError, match="Unknown wave keys"):
        validate_wave_spec({"recipe": "ha37_contract", "smarts": "C"})

    with pytest.raises(ValueError, match="wave.recipe"):
        validate_wave_spec({"recipe": "invent_chemistry"})

    with pytest.raises(ValueError, match="dock_budget"):
        validate_wave_spec({"recipe": "ha37_contract", "dock_budget": 0})

    with pytest.raises(ValueError, match="dock_budget"):
        validate_wave_spec({"recipe": "ha37_contract", "dock_budget": 999})


def test_qed_pen_local_sar_requires_parents_and_uses_f_metric():
    parent = (
        "CC1=NC=C2C=C[C@@]3(C=C2N1)N=C(c1cc(C)cc([C@@H]2N=c4cccc(C)c4=N2)c1)C=NN3"
    )
    with pytest.raises(ValueError, match="parents"):
        validate_wave_spec({"recipe": "qed_pen_local_sar", "dock_budget": 16})

    spec = validate_wave_spec({
        "recipe": "qed_pen_local_sar",
        "dock_budget": 16,
        "parents": [parent],
    })
    assert spec["score_metric"] == "f2_qed_pen"
    assert spec["promote_threshold"] == -12.0
    assert spec["parents"][0]["smiles"]

    kids = expand_wave_candidates(
        "qed_pen_local_sar", parents=[parent], limit=30
    )
    assert kids
    assert {k.get("kind") for k in kids} & {"grow_me", "grow_f", "swap"}


def test_parse_meta_response_offline_wave_clears_auto_patch():
    parsed = parse_meta_response({
        "decision": "offline_wave",
        "rationale": "near −15.5 gap",
        "auto_patch": {"planner": {"enum_edits_n": 99}},
        "wave": {"recipe": "cl_pyridazine_net_ha0", "dock_budget": 32},
        "suggestions": [],
    })
    assert parsed["decision"] == "offline_wave"
    assert parsed["auto_patch"] == {}
    assert parsed["wave"]["recipe"] == "cl_pyridazine_net_ha0"
    assert parsed["wave"]["dock_budget"] == 32

    with pytest.raises(ValueError, match="only allowed when decision=offline_wave"):
        parse_meta_response({
            "decision": "restart",
            "auto_patch": {},
            "wave": {"recipe": "ha37_contract"},
            "suggestions": [],
        })

    with pytest.raises(ValueError, match="wave is required"):
        parse_meta_response({
            "decision": "offline_wave",
            "auto_patch": {},
            "suggestions": [],
        })


def test_meta_user_message_lists_wave_recipes():
    msg = build_meta_user_message(
        champion_config={"selection": {}, "planner": {}, "analysis": {}, "round": {"max_proposals": 64}},
        campaign_score={"top5pct_mean": -14.8, "best_dock": -15.3},
    )
    assert "offline_wave" in msg
    assert "ha37_contract" in msg
    assert "cl_pyridazine_net_ha0" in msg
    assert "qed_pen_local_sar" not in json.loads(msg.split("\n\n", 1)[1])["offline_wave_recipes"]
    assert "near_threshold" in msg or "offline_wave_recipes" in msg


def test_ha37_contract_children_are_in_limit():
    kids = expand_wave_candidates("ha37_contract", max_depth=2, limit=200)
    assert kids, "expected shrink/contract children from HA37 parents"
    kinds = {k.get("kind") for k in kids}
    # Stronger ops should surface coded nobridge/diene deletes when chemistry allows.
    assert kinds & {"nobridge", "shrink", "swap"}
    for kid in kids:
        assert in_limit(kid["smiles"]), kid
        assert kid["ha"] <= 36
        assert kid["charge"] == 0
        assert kid["unassigned_stereo"] == 0
        assert kid["smiles"] != kid["parent"]
        assert not str(kid.get("edit", "")).startswith("grow_me")
        assert keeps_me_and_fluorines(kid["parent"], kid["smiles"]), kid


def test_cl_pyridazine_net_ha0_preserves_ha():
    kids = expand_wave_candidates("cl_pyridazine_net_ha0", max_depth=1, limit=300)
    assert kids, "expected net-HA0 edits"
    # Parents are HA36; children must stay HA36.
    for kid in kids:
        assert kid["ha"] == 36, kid
        assert in_limit(kid["smiles"])
        assert kid["kind"] in {"swap", "brics"} or kid["edit"]


def test_open_ring_tighten_rejects_ha37_reclose():
    kids = expand_wave_candidates("open_ring_tighten", max_depth=1, limit=300)
    assert kids
    for kid in kids:
        assert kid["ha"] <= 36
        assert in_limit(kid["smiles"])


def test_all_gaps_merges_recipes():
    kids = expand_wave_candidates("all_gaps", max_depth=1, limit=50)
    recipes = {k.get("recipe") for k in kids}
    assert kids
    assert recipes & RECIPE_NAMES or recipes <= {
        "ha37_contract", "cl_pyridazine_net_ha0", "open_ring_tighten"
    }


def test_pose_guidance_prefers_contact_keepers():
    parent_pose = {
        "status": "ok",
        "interactions": {"Hydrophobic": ["ALA190", "TRP215", "CYS191"]},
    }
    child_keep = {
        "smiles": "C",
        "parent": "P",
        "score": -15.1,
        "pose_report": {
            "status": "ok",
            "interactions": {"Hydrophobic": ["ALA190", "TRP215", "CYS191", "TYR228"]},
        },
    }
    child_lose = {
        "smiles": "CC",
        "parent": "P",
        "score": -15.4,
        "pose_report": {
            "status": "ok",
            "interactions": {"Hydrophobic": ["LEU99"]},
        },
    }
    ranked = apply_pose_guidance(
        [child_lose, child_keep],
        parent_poses={"P": parent_pose},
        min_shared_contacts=3,
    )
    assert ranked[0]["smiles"] == "C"
    assert ranked[0]["pose_keep"] is True
    assert ranked[1]["pose_keep"] is False


def test_promoted_seeds_merge(tmp_path: Path):
    seeds = tmp_path / "seeds.json"
    seeds.write_text(json.dumps({
        "schema_version": 1,
        "roles": {
            "elite": [{"smiles": "CCO", "score": -12.0, "role": "elite"}],
            "diverse": [],
            "explore": [],
        },
    }), encoding="utf-8")
    promoted = promoted_seed_payload(
        [{"smiles": "Cc1ccccc1", "score": -15.2, "edit": "aza"}],
        promote_threshold=-15.0,
        recipe="open_ring_tighten",
    )
    # Benzene is in-limit; ensure promote path works even if empty after filters.
    # Use a known in-limit parent child from expansion.
    kids = expand_wave_candidates("open_ring_tighten", max_depth=1, limit=5)
    assert kids
    promoted = promoted_seed_payload(
        [{**kids[0], "score": -15.2}],
        promote_threshold=-15.0,
        recipe="open_ring_tighten",
    )
    assert promoted["n_promoted"] == 1
    info = merge_promoted_into_seeds(seeds, promoted)
    assert info["n_elite"] >= 2
    data = json.loads(seeds.read_text(encoding="utf-8"))
    assert data["roles"]["elite"][0]["smiles"] == kids[0]["smiles"]
    assert seeds.with_suffix(".json.pre_wave.bak").is_file()


def test_run_offline_wave_dry_run(tmp_path: Path):
    result = run_offline_wave(
        {"recipe": "ha37_contract", "dock_budget": 8, "dry_run": True, "max_depth": 1},
        out_dir=tmp_path / "wave",
    )
    assert result["status"] == "dry_run"
    assert result["n_candidates"] > 0
    assert result["wave"]["promote_threshold"] == -15.2
    assert (tmp_path / "wave" / "candidates.json").is_file()
    assert (tmp_path / "wave" / "wave_result.json").is_file()


def test_filter_dock_queue_bans_parents_and_echoes():
    rows = [
        {"smiles": "CCO", "parent": "CCO"},  # parent echo
        {"smiles": "CCC", "parent": "CCO"},
        {"smiles": "CCC", "parent": "CCO"},  # dup
        {"smiles": "CCCC", "parent": "CCO"},
    ]
    kept, stats = filter_dock_queue(rows, ban={"CCCC"})
    assert [r["smiles"] for r in kept] == ["CCC"]
    assert stats["parent_echo"] == 1
    assert stats["banned"] == 1
    assert stats["dup_in_queue"] == 1


def test_cli_default_does_not_scan_output_siblings(tmp_path: Path):
    """Regression: out under a busy outputs/ dir must not empty the queue."""
    busy = tmp_path / "outputs"
    poison = busy / "old_exp"
    poison.mkdir(parents=True)
    # Fake prior expansion list (must NOT ban — not a real dock result).
    (poison / "candidates.json").write_text(
        json.dumps([{"smiles": "CCO"}, {"smiles": "CCC"}]), encoding="utf-8"
    )
    result = run_offline_wave(
        {"recipe": "open_ring_tighten", "dock_budget": 8, "dry_run": True, "max_depth": 1},
        out_dir=busy / "offline_wave_v2",
        prior_wave_dirs=[],
    )
    assert result["status"] == "dry_run"
    assert result["n_dock_queue"] > 0
    assert result["filter_stats"]["banned"] == 0 or result["n_candidates_after_ban"] > 0


def test_dock_queue_hash_stable_and_dedup(tmp_path: Path):
    queue = [
        {"smiles": "CCO", "parent": "C"},
        {"smiles": "CCC", "parent": "C"},
    ]
    h1 = dock_queue_content_hash(queue)
    h2 = dock_queue_content_hash(list(reversed(queue)))
    assert h1 == h2

    hist = tmp_path / "wave_queue_hashes.jsonl"
    # First completed wave records the hash.
    first = run_offline_wave(
        {
            "recipe": "open_ring_tighten",
            "dock_budget": 4,
            "dry_run": False,
            "max_depth": 1,
        },
        out_dir=tmp_path / "waves" / "w1",
        history_path=hist,
        dock_fn=lambda queue, **_k: [
            {**dict(row), "score": -15.1, "status": "ok", "pose_report": None}
            for row in queue
        ],
    )
    assert first["status"] == "completed"
    assert first["n_docked"] > 0
    assert hist.is_file()

    # Identical queue (same recipe/depth) must skip without docking.
    calls = {"n": 0}

    def counting_dock(queue, **kwargs):
        calls["n"] += 1
        return [
            {**dict(row), "score": -15.1, "status": "ok", "pose_report": None}
            for row in queue
        ]

    second = run_offline_wave(
        {
            "recipe": "open_ring_tighten",
            "dock_budget": 4,
            "dry_run": False,
            "max_depth": 1,
        },
        out_dir=tmp_path / "waves" / "w2",
        history_path=hist,
        # Empty prior list disables sibling SMILES ban so hash dedup is what fires.
        prior_wave_dirs=[],
        dock_fn=counting_dock,
    )
    assert second["status"] == "skipped_duplicate"
    assert calls["n"] == 0
    assert second["queue_hash"] == first["queue_hash"]

    # force=true overrides dedup.
    forced = run_offline_wave(
        {
            "recipe": "open_ring_tighten",
            "dock_budget": 4,
            "dry_run": False,
            "max_depth": 1,
            "force": True,
        },
        out_dir=tmp_path / "waves" / "w3",
        history_path=hist,
        prior_wave_dirs=[],
        dock_fn=counting_dock,
    )
    assert forced["status"] == "completed"
    assert calls["n"] == 1


def test_promote_threshold_includes_le152_near_misses():
    kids = expand_wave_candidates("open_ring_tighten", max_depth=1, limit=3)
    assert kids
    soft = promoted_seed_payload(
        [{**kids[0], "score": -15.2}],
        promote_threshold=-15.2,
        recipe="open_ring_tighten",
    )
    hard = promoted_seed_payload(
        [{**kids[0], "score": -15.2}],
        promote_threshold=-15.5,
        recipe="open_ring_tighten",
    )
    assert soft["n_promoted"] == 1
    assert hard["n_promoted"] == 0
    # Parent echo never promotes.
    echo = promoted_seed_payload(
        [{"smiles": kids[0]["parent"], "parent": kids[0]["parent"], "score": -15.3}],
        promote_threshold=-15.2,
        recipe="open_ring_tighten",
    )
    assert echo["n_promoted"] == 0


def test_meta_campaign_loop_handles_offline_wave_propose_only(tmp_path: Path, monkeypatch):
    path = ROOT / "scripts" / "meta_campaign_loop.py"
    spec = importlib.util.spec_from_file_location("meta_campaign_loop_wave", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Minimal champion config that load_config would not be called for propose-only wave.
    cfg = {
        "mode": "team",
        "round": {
            "run_id": "team_f2_wave_test",
            "round_id": 1,
            "target": "F2",
            "max_proposals": 64,
            "docking_budget": 8,
            "seed": 974528263,
            "seeds_file": "seeds-le155-focus153.json",
        },
        "output_root": str(tmp_path / "runs"),
        "selection": {"weights": {"potency": 1.0}},
        "planner": {"enabled": True, "soft_threshold": -15.5},
        "analysis": {"success_score_threshold": -15.5},
    }
    cfg_path = tmp_path / "champion.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    # Fake baseline run artifacts for scoring.
    run_dir = tmp_path / "runs" / "team_f2_wave_test"
    round_dir = run_dir / "round_001"
    round_dir.mkdir(parents=True)
    (round_dir / "docking_ranking.csv").write_text(
        "rank,candidate_id,score\n1,mol_1,-15.3\n", encoding="utf-8"
    )
    (round_dir / "round_metrics.json").write_text(json.dumps({
        "best_dock_in_run": -15.3,
        "best_dock_this_round": -15.3,
        "diversity": {"n_scaffolds": 4, "internal_diversity": 0.5},
        "novelty": {"fraction_novel_exact": 1.0, "mean_novelty": 0.7},
        "potency": {"success_rate_of_docked": 0.0, "n_success": 0, "rounds_since_improvement": 6},
    }), encoding="utf-8")

    def fake_propose(**kwargs):
        return {
            "decision": "offline_wave",
            "rationale": "near_threshold_gap",
            "auto_patch": {},
            "wave": {"recipe": "open_ring_tighten", "dock_budget": 16},
            "suggestions": [],
            "usage": {},
            "model": "test",
            "messages": [],
            "raw_text": "{}",
        }

    # Point META dirs into tmp.
    monkeypatch.setattr(mod, "META_TRIALS_DIR", tmp_path / "meta_trials")
    monkeypatch.setattr(mod, "META_ROOT", tmp_path / "meta")

    rc = mod.run_meta_loop(
        config_path=cfg_path,
        rounds=1,
        trials=1,
        env_file=None,
        from_run=run_dir,
        propose_only=True,
        verbose=False,
        model="fake",
        diversity_factor=0.85,
        propose_fn=fake_propose,
        refresh_seeds=False,
        harvest_archive=False,
        interrupt_rsi=0,
    )
    assert rc == 0
    series = tmp_path / "meta" / "team_f2_wave_test"
    trials = (series / "trials.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert trials
    row = json.loads(trials[-1])
    assert row["decision"] == "offline_wave"
    assert row.get("wave", {}).get("recipe") == "open_ring_tighten"
