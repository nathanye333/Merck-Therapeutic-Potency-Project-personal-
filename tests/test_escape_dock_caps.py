"""Escape-active docking budget/batch caps."""

from __future__ import annotations

import csv
from types import SimpleNamespace

from docking_selection.batch_allocator import ScaffoldLedger
from docking_selection.provenance import mode_for
from strategy_planner.escape_budget import resolve_escape_budget
from workflow_controller.contracts import RoundConfig
from workflow_controller.controller import (
    _assign_scaffold_workers,
    _designer_nomination_pair,
    _effective_escape_dock_caps,
    _filter_scaffold_redesigns,
    _iter_local_parent_refs,
    _measured_scaffold_redesign_parent,
    _pick_underlimit_plateau_enum,
    _pick_qed_plateau_followup,
    _pick_qed_plateau_high_qed_probe,
    _qed_plateau_active,
    _qed_escape_near_hit_drought,
    _qed_near_hit_trial,
    _qed_parent_retirement,
    _qed_plateau_parents,
    _qed_repeating_parents,
    _resolve_f2_plateau_dock_mix,
    _underlimit_enum_block,
    _underlimit_followup,
    _underlimit_measured_parents,
)
from workflow_controller.state import write_json


def test_scaffold_workers_keep_both_sources_and_register_retrieved_parents():
    payload = {
        "meta": {},
        "workers": [
            {"worker_id": str(i), "mode": "explore", "smiles": "CC", "seed_id": "old"}
            for i in range(4)
        ],
    }
    _assign_scaffold_workers(payload, [{"smiles": "c1ccccc1"}, {"smiles": "c1ccncc1"}])
    assert list(payload["meta"]["scaffold_worker_routes"].values()) == [
        "de_novo_scaffold", "de_novo_scaffold", "scaffold_hop_parent", "scaffold_hop_parent",
    ]
    assert [worker["smiles"] for worker in payload["workers"]] == [None, None, "c1ccccc1", "c1ccncc1"]
    assert [ref["smiles"] for ref in _iter_local_parent_refs([], payload)] == ["c1ccccc1", "c1ccncc1"]


def test_scaffold_redesign_uses_measured_run_parent_and_leaves_a_de_novo_worker():
    metric = SimpleNamespace(qed_of=lambda _: 0.8, from_docking=lambda raw, qed: raw + 10 * (1 - qed))
    fingerprint = SimpleNamespace(scaffold=lambda *_args, **_kwargs: "core")
    attempts = [
        {"candidate_id": cid, "round_id": round_id, "status": "completed", "is_synthetic": synthetic,
         "canonical_smiles": "c1ccccc1", "measurement": {"score": raw}}
        for cid, round_id, synthetic, raw in (
            ("old", 12, False, -14), ("synthetic", 19, True, -15), ("retired", 20, False, -13),
            ("current", 22, False, -14), ("measured", 19, False, -12),
        )
    ]
    parent = _measured_scaffold_redesign_parent(attempts, 22, -10, metric, fingerprint, retired={"retired"})
    assert parent["candidate_id"] == "measured"
    payload = {"meta": {}, "workers": [{"worker_id": str(i), "mode": "explore"} for i in range(3)]}
    _assign_scaffold_workers(payload, [], redesign_parent=parent)
    assert payload["meta"]["scaffold_worker_routes"] == {"0": "de_novo_scaffold", "1": "scaffold_redesign"}
    assert payload["workers"][0]["seed_id"] is None
    assert payload["workers"][1]["dock"] == -12
    assert list(_iter_local_parent_refs([], payload)) == [{"seed_id": "measured", "smiles": "c1ccccc1"}]


def test_scaffold_redesign_and_de_novo_compete_for_same_route_preference():
    pool = [
        {"candidate_id": cid, "canonical_smiles": cid, "score": score, "proposal": {"hypothesis": route}}
        for cid, score, route in (
            ("de_novo", -8, "de_novo_scaffold"), ("redesign", -9, "scaffold_redesign"),
            ("other", -10, "brics_replace"),
        )
    ]
    batch = ScaffoldLedger(2, lambda smiles, **_: smiles, pool)
    picks = batch.escape(pool, 2, parents_for=lambda _: [], incumbent="anchor", attempts=[],
                         rank=lambda row: row["score"], ceiling=None, strong_pivot=True)
    assert [pick["candidate_id"] for pick in picks] == ["redesign", "other"]


def test_qed_plateau_followup_can_start_at_rsi_7_without_changing_the_default():
    settings = {
        "display_score": "f2_qed_pen", "qed_plateau_followup": True,
        "qed_polish_rounds": 6, "plateau_deepen_max_rsi": 12,
    }
    early = {**settings, "qed_plateau_followup_min_rsi": 7}
    assert not _qed_plateau_active(settings, 11)
    assert _qed_plateau_active(settings, 12)
    assert not _qed_plateau_active(early, 6)
    assert _qed_plateau_active(early, 7)


def test_plateau_high_qed_probe_reserves_one_measured_alternate(monkeypatch):
    from workflow_controller import controller

    parent_smiles = "c1ccccc1"
    measured_ids = {"alternate", "active", "retired", "synthetic", "failed", "weak"}
    monkeypatch.setattr(controller, "_parent_similarity", lambda *_: 0.9)
    attempts = [
        {"candidate_id": cid, "canonical_smiles": parent_smiles,
         "measurement": {"score": -10 if cid == "weak" else -12},
         "status": "failed" if cid == "failed" else "completed", "is_synthetic": cid == "synthetic"}
        for cid in measured_ids
    ]
    pool = [
        {"candidate_id": cid, "canonical_smiles": cid, "prediction": {"score": pred},
         "proposal": {"parent_id": parent, "hypothesis": "enum_edits|edit=shrink"}}
        for cid, parent, pred in (
            ("unmeasured_child", "unmeasured", -18), ("failed_child", "failed", -17),
            ("synthetic_child", "synthetic", -16), ("retired_child", "retired", -15),
            ("active_child", "active", -14), ("weak_child", "weak", -13), ("ineligible", "alternate", -12),
            ("best", "alternate", -11), ("second", "alternate", -10),
        )
    ]
    batch = ScaffoldLedger(2, lambda smiles, **_: smiles, pool)
    result = _pick_qed_plateau_high_qed_probe(
        pool, attempts, batch, best=-10, qed_floor=0.75, min_similarity=0.75,
        metric=SimpleNamespace(qed_of=lambda _: 0.8, from_docking=lambda raw, **_: raw + 2),
        eligible=lambda smiles: smiles != "ineligible", excluded_parents={"active", "retired"},
    )
    assert len(result) == 1
    assert result[0]["candidate_id"] == "best"
    assert result[0]["parent_id"] == "alternate"
    assert result[0]["parent_score"] == -10
    assert sum(batch.counts.values()) == 1


def test_plateau_near_hit_starts_next_round_and_caps_completed_docks(tmp_path):
    from pytest import approx

    metric = SimpleNamespace(weight=10, qed_of=lambda _: 0.6273,
                             from_docking=lambda raw, qed: raw + 10 * (1 - qed))
    fingerprint = SimpleNamespace(scaffold=lambda *_args, **_kwargs: "family")
    attempt = {"candidate_id": "near", "canonical_smiles": "CC", "status": "completed",
               "round_id": 81, "measurement": {"score": -14.1}}
    best = -10.4725
    trial = _qed_near_hit_trial(tmp_path, 82, [attempt], best, metric, fingerprint, retired=set())
    assert trial["candidate_id"] == "near"
    assert trial["required_qed_at_same_raw"] == approx(0.63725)
    assert _qed_near_hit_trial(tmp_path, 83, [attempt], best, metric, fingerprint, retired=set()) == trial
    assert _qed_near_hit_trial(tmp_path, 88, [attempt], best, metric, fingerprint, retired=set()) is None
    assert _qed_near_hit_trial(tmp_path, 82, [attempt], best, metric, fingerprint, retired={"near"}) is None

    analysis = tmp_path / "docking_analysis.json"
    trial["completed_before_round"] = 3
    outcome = {"selection_basis": "near_hit_trial", "score": None}
    report = {"selection": {"qed_plateau_followup": {"near_hit_trial": trial, "outcomes": [outcome]}}}
    write_json(analysis, report)
    assert _qed_near_hit_trial(tmp_path, 83, [], best, metric, fingerprint, retired=set()) == trial
    assert _qed_near_hit_trial(tmp_path, 88, [], best, metric, fingerprint, retired=set()) is None
    outcome["score"] = -10.0
    write_json(analysis, report)
    assert _qed_near_hit_trial(tmp_path, 83, [], best, metric, fingerprint, retired=set()) is None


def test_plateau_near_hit_accepts_objective_near_misses_across_qed_floor(tmp_path):
    fingerprint = SimpleNamespace(scaffold=lambda *_args, **_kwargs: "family")
    best = -10.373410506380807
    for raw, qed in ((-13.2, 0.6969358), (-12.5, 0.7740851)):
        metric = SimpleNamespace(weight=10, qed_of=lambda _: qed,
                                 from_docking=lambda raw, qed: raw + 10 * (1 - qed))
        attempt = {"candidate_id": "near", "canonical_smiles": "CC", "status": "completed",
                   "round_id": 61, "measurement": {"score": raw}}
        trial = _qed_near_hit_trial(tmp_path, 62, [attempt], best, metric, fingerprint, retired=set())
        assert trial["candidate_id"] == "near"
        assert 0 < trial["required_qed_at_same_raw"] - qed < 0.025


def test_raw_near_hit_queue_uses_raw_score_and_completed_docks(tmp_path):
    prev = tmp_path / "round_006"
    attempt = {"candidate_id": "near", "canonical_smiles": "CC", "status": "completed",
               "round_id": 5, "measurement": {"score": -13.0}}
    fingerprint = SimpleNamespace(scaffold=lambda *_args, **_kwargs: "family")
    trial = _qed_near_hit_trial(prev, 7, [attempt], -13.2, None, fingerprint, retired=(), raw_f2=True)
    assert trial["score"] == -13.0 and trial["qed"] is None
    trial.update(completed_before_round=3, selected_candidate_ids=["child"])
    write_json(prev / "docking_analysis.json", {
        "selection": {"raw_f2_near_hit_trial": trial}, "ranking": [{"candidate_id": "child"}],
    })
    assert _qed_near_hit_trial(prev, 7, [attempt], -13.2, None, fingerprint, retired=(), raw_f2=True) is None


def test_scaffold_redesign_gate_runs_before_prediction():
    fingerprint = SimpleNamespace(scaffold=lambda smiles, generic: smiles[:1])
    rows = [{"generation_source": "scaffold_redesign", "smiles": value} for value in ("A1", "B1", "")]
    rows.append({"generation_source": "designer", "smiles": "A2"})
    assert _filter_scaffold_redesigns(rows, {"smiles": "A0"}, fingerprint) == [rows[1], rows[3]]
    assert mode_for({"proposal": {"parent_id": "measured", "search_mode": "explore"}}) == "explore"


def test_scaffold_capacity_accounts_for_prior_reservations():
    rows = [{"candidate_id": cid, "canonical_smiles": cid[:1]} for cid in ("A1", "A2", "B1")]
    ledger = ScaffoldLedger(1, lambda smiles, **_: smiles, rows)
    assert ledger.available_capacity(rows) == 2
    ledger.admit("escape", [{"candidate_id": "A1"}])
    assert ledger.available_capacity(rows[1:]) == 1


def test_plateau_parent_id_and_measured_scaffold_are_unique(tmp_path):
    path = tmp_path / "round_040" / "docking_analysis.json"
    write_json(path, {"ranking": [{"candidate_id": "child", "smiles": "B0", "score": -10}],
                      "selection": {"qed_plateau_followup": {"selected": [
                          {"candidate_id": "child", "family": "A", "parent_score": -9.9},
                      ]}}})
    preferred = [{"candidate_id": "child", "family": "B", "smiles": "B0", "score": -10},
                 {"candidate_id": "other", "family": "C", "smiles": "C0", "score": -9.9}]
    parents, _ = _qed_plateau_parents(
        tmp_path, 41, [], -10, None, SimpleNamespace(scaffold=lambda smiles, generic: smiles[0]), preferred=preferred,
    )
    assert [(p["candidate_id"], p["family"]) for p in parents] == [("child", "B"), ("other", "C")]


def test_coverage_probe_requires_five_measured_rounds_without_a_near_hit(tmp_path):
    def save(round_id, best):
        write_json(tmp_path / f"round_{round_id:03d}" / "docking_analysis.json", {
            "improvement": {"best_before_round": {"score": -10}},
            "ranking": [{"score": best}],
        })

    for round_id in range(7, 11):
        save(round_id, -9.7)
    assert not _qed_escape_near_hit_drought(tmp_path, 11)
    save(6, -9.7)
    assert _qed_escape_near_hit_drought(tmp_path, 11)
    save(8, -9.75)
    assert not _qed_escape_near_hit_drought(tmp_path, 11)


def test_coverage_probe_can_choose_beyond_ceiling_with_a_scaffold_effort_cap():
    candidates = [
        {"candidate_id": name, "canonical_smiles": name, "score": score}
        for name, score in (("used", -9), ("fresh", -5), ("anchor", -10), ("ineligible", -10))
    ]
    batch = ScaffoldLedger(2, lambda smiles, **_: smiles, candidates)
    options = dict(
        parents_for=lambda _: ["anchor"], incumbent="anchor", rank=lambda row: row["score"],
        attempts=[{"canonical_smiles": "used"}] * 3,
        eligible=lambda smiles: smiles != "ineligible",
    )
    standard = batch.escape(candidates, 4, ceiling=-6, **options)
    assert [row["candidate_id"] for row in standard] == ["used"]
    probe = batch.escape(candidates, 1, ceiling=None, max_scaffold_attempts=2, **options)
    assert [row["candidate_id"] for row in probe] == ["fresh"]


def test_qed_plateau_escape_trial_expires_unless_its_child_improves(tmp_path):
    fingerprint = SimpleNamespace(scaffold=lambda smiles, generic: smiles[0])
    metric = SimpleNamespace(from_docking=lambda raw, smiles: raw)

    def report(round_id, ranking, selection):
        directory = tmp_path / f"round_{round_id:03d}"
        directory.mkdir(exist_ok=True)
        write_json(directory / "docking_analysis.json", {"ranking": ranking, "selection": selection})

    escape = {"candidate_id": "escape", "smiles": "A0", "score": -9.1}
    parent = {"candidate_id": "incumbent", "canonical_smiles": "B0", "round_id": 1,
              "status": "completed", "measurement": {"score": -9.5}}
    report(10, [escape], {"escape_hop_reserve": {"candidate_ids": ["escape"]}})
    for round_id in (11, 12):
        parents, tracked = _qed_plateau_parents(tmp_path, round_id, [parent], -9.5, metric, fingerprint)
        assert [item["candidate_id"] for item in parents] == ["escape", "incumbent"]
        assert tracked == ["A"]

    trial = {"tracked_families": tracked, "selected": [
        {"candidate_id": "child", "parent_score": -9.1, "family": "A"},
    ]}
    child = {"candidate_id": "child", "smiles": "A1", "score": -9.0}
    report(12, [child], {"qed_plateau_followup": trial})
    parents, _ = _qed_plateau_parents(tmp_path, 13, [parent], -9.5, metric, fingerprint)
    assert [item["candidate_id"] for item in parents] == ["incumbent"]
    report(12, [{**child, "score": -9.3}], {"qed_plateau_followup": trial})
    parents, _ = _qed_plateau_parents(tmp_path, 13, [parent], -9.5, metric, fingerprint)
    assert [item["candidate_id"] for item in parents] == ["child", "incumbent"]


def test_qed_plateau_retires_only_repeatedly_duplicate_unproductive_parents(tmp_path):
    attempts = [{"candidate_id": "repeated", "round_id": 3}]
    for round_id in (10, 11):
        directory = tmp_path / f"round_{round_id:03d}"
        directory.mkdir()
        parents = [{"candidate_id": cid} for cid in ("stale", "productive", "same_batch")]
        write_json(directory / "docking_analysis.json", {
            "selection": {"qed_plateau_followup": {"parents": parents}},
            "ranking": [{"candidate_id": "gain", "parent_id": "productive", "score": -9.9,
                         "parent_improvement": 0.1,
                         "baseline_source": "docked_in_run"}],
        })
        with (directory / "candidates.csv").open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["parent_id", "candidate_id", "status"])
            for parent in ("stale", "productive", "same_batch"):
                repeated = "new_this_round" if parent == "same_batch" else "repeated"
                writer.writerows([[parent, repeated, "duplicate"]] * 3 + [[parent, "new", "eligible"]])

    assert not _qed_repeating_parents(tmp_path, 11, attempts)
    retired = _qed_repeating_parents(tmp_path, 12, attempts)
    assert list(retired) == ["stale"]
    assert [row["round"] for row in retired["stale"]] == [10, 11]
    assert all(row["repeats"] == 3 for row in retired["stale"])

    candidate_attempts = [
        {"candidate_id": cid, "round_id": 3, "status": "completed",
         "canonical_smiles": smiles, "measurement": {"score": score}}
        for cid, smiles, score in (("stale", "A0", -10.0), ("replacement", "B0", -9.8))
    ]
    parents, _ = _qed_plateau_parents(
        tmp_path, 12, candidate_attempts, -10.0,
        SimpleNamespace(from_docking=lambda raw, smiles: raw),
        SimpleNamespace(scaffold=lambda smiles, generic: smiles[0]), retired=retired,
    )
    assert [item["candidate_id"] for item in parents] == ["replacement"]
    directory = tmp_path / "round_012"
    directory.mkdir()
    write_json(directory / "docking_analysis.json", {
        "selection": {"qed_plateau_followup": {"retired_parents": retired}},
    })
    assert _qed_repeating_parents(tmp_path, 16, attempts) == retired


def test_qed_plateau_uses_a_novelty_probe_with_a_bounded_prediction_gap():
    from docking_selection.fingerprints import Fingerprinter

    parent = {"candidate_id": "p", "smiles": "c1ccccc1", "score": -10, "family": "benzene"}
    pool = [{
        "candidate_id": cid, "canonical_smiles": smiles,
        "proposal": {"parent_id": "p"},
        "prediction": {"score": score, "endpoint": "F2_qed_pen"},
    } for cid, smiles, score in [
        ("first", "Cc1ccccc1", -10),
        ("second", "Oc1ccccc1", -9.9),
        ("similar", "Nc1ccccc1", -9.8),
        ("probe", "C1CCNCC1", -9.2),
        ("too_weak", "CC", -7.9),
    ]]
    fingerprint = Fingerprinter()
    picks = _pick_qed_plateau_followup(
        pool, [parent], ScaffoldLedger(2, fingerprint.scaffold, pool),
        limit=3, weight=10, eligible=lambda _: True, fingerprint=fingerprint,
        history={"p": [parent["smiles"], "Nc1ccccc1"]},
    )
    assert [pick["candidate_id"] for pick in picks] == ["first", "second", "probe"]
    assert [pick["selection_basis"] for pick in picks] == [
        "predicted_objective", "predicted_objective", "novelty_probe",
    ]
    limited = _pick_qed_plateau_followup(
        pool, [parent], ScaffoldLedger(2, fingerprint.scaffold, pool),
        limit=3, weight=10, eligible=lambda _: True, fingerprint=fingerprint,
        history={"p": [parent["smiles"]]}, remaining_docks={"p": 1},
    )
    assert [pick["candidate_id"] for pick in limited] == ["first"]


def test_qed_plateau_counts_successful_docks_and_resets_on_measured_gain(tmp_path):
    directory = tmp_path / "round_010"
    directory.mkdir()
    write_json(directory / "docking_analysis.json", {"selection": {"qed_plateau_followup": {
        "docks_since_parent_gain": {"stalled": 7, "productive": 7, "incomplete": 7},
        "selected": [
            {"candidate_id": parent, "parent_id": parent, "parent_score": -10.0}
            for parent in ("stalled", "productive", "incomplete")
        ],
        "outcomes": [
            {"candidate_id": "stalled", "score": -9.9},
            {"candidate_id": "productive", "score": -10.1},
            {"candidate_id": "incomplete", "score": None},
        ],
    }}})
    retired, counts = _qed_parent_retirement(tmp_path, 11, [], 8)
    assert counts == {"stalled": 8, "productive": 0, "incomplete": 7}
    assert list(retired) == ["stalled"]
    assert retired["stalled"][0]["reason"] == "no_measured_gain"


def test_nomination_pair_uses_one_measured_parent_and_two_budget_slots():
    def child(cid, parent, score, nominee=False):
        return {"candidate_id": cid, "canonical_smiles": "shared_scaffold",
                "proposal": {"parent_id": parent, "generation_source": "designer",
                             "designer_nominee": nominee},
                "prediction": {"score": score}}

    pool = [child("nominee", "parent", -10, True), child("chemprop", "parent", -11),
            child("unmeasured", "other_parent", -12)]
    attempts = [{"candidate_id": "parent", "status": "completed",
                 "measurement": {"direction": "minimize", "score": -11.5}}]
    selector = SimpleNamespace(config=SimpleNamespace(exclude_reference_members=False),
                               reference=None, dockability=None)
    batch = ScaffoldLedger(2, lambda smiles, **_: smiles, pool)
    selected, report = _designer_nomination_pair(pool, attempts, batch, selector)
    assert [row["candidate_id"] for row in selected] == ["nominee", "chemprop"]
    assert batch.counts["shared_scaffold"] == 2
    assert report["parent_score"] == -11.5
    high_only = ScaffoldLedger(2, lambda smiles, **_: smiles, pool)
    assert _designer_nomination_pair(pool, attempts, high_only, selector, parent_cutoff=-12.5) == ([], None)
    assert not high_only.counts
    blocked = ScaffoldLedger(1, lambda smiles, **_: smiles, pool)
    assert _designer_nomination_pair(pool, attempts, blocked, selector) == ([], None)
    assert not blocked.counts


def test_escape_dock_caps_raise_only_when_active():
    cfg = RoundConfig(
        run_id="escape_caps",
        docking_budget=15,
        docking_batch_size=15,
        docking_budget_scope="round",
    )
    settings = {"escape_docking_budget": 30, "escape_docking_batch_size": 30}
    assert _effective_escape_dock_caps(settings, cfg, escape_active=False) == (15, 15)
    assert _effective_escape_dock_caps(settings, cfg, escape_active=True) == (30, 30)


def test_high_rsi_raises_underlimit_caps_outside_frontier():
    cfg = RoundConfig(run_id="underlimit_rsi", docking_budget=15, docking_batch_size=15)
    settings = {
        "soft_threshold": -15.0,
        "escape_soft_relative_to_frontier": True,
        "escape_frontier_horizon": 2.5,
        "escape_docking_min_rsi": 20,
        "escape_docking_budget": 30,
        "escape_docking_batch_size": 30,
    }
    for rsi, reason, slots in ((19, None, 15), (20, "rsi", 30), (21, "rsi", 30), (0, None, 15)):
        decision = resolve_escape_budget(
            settings, best_score=-11.8, n_lineages_le_soft=0, rounds_since_improvement=rsi,
        )
        assert decision.reason == reason
        assert _effective_escape_dock_caps(settings, cfg, escape_active=decision.active) == (slots, slots)

    baseline = {key: value for key, value in settings.items() if key != "escape_docking_min_rsi"}
    assert not resolve_escape_budget(
        baseline, best_score=-11.8, n_lineages_le_soft=0, rounds_since_improvement=20,
    ).active


def test_phase_a_does_not_raise_caps_before_explicit_rsi_trigger():
    cfg = RoundConfig(run_id="underlimit_phase_a", docking_budget=15, docking_batch_size=15)
    settings = {
        "soft_threshold": -13.0,
        "escape_docking_min_rsi": 20,
        "escape_docking_budget": 30,
        "escape_docking_batch_size": 30,
    }
    for rsi, reason, slots in ((0, "phase_a", 15), (19, "phase_a", 15), (20, "rsi", 30)):
        decision = resolve_escape_budget(settings, best_score=-11.8, rounds_since_improvement=rsi)
        assert decision.reason == reason
        assert _effective_escape_dock_caps(
            settings, cfg, escape_active=decision.active, escape_reason=decision.reason,
        ) == (slots, slots)


def test_escape_dock_caps_batch_follows_budget_when_batch_unset():
    cfg = RoundConfig(
        run_id="escape_caps2",
        docking_budget=15,
        docking_batch_size=15,
        docking_budget_scope="round",
    )
    settings = {"escape_docking_budget": 30}
    assert _effective_escape_dock_caps(settings, cfg, escape_active=True) == (30, 30)


def test_qed_deepen_requires_a_measured_gain_after_short_trial():
    settings = {"display_score": "f2_qed_pen", "qed_polish_rounds": 6}
    for rsi, measured, expected in (
        (6, False, "deepen"),
        (7, False, "deepen"),
        (8, False, "escape"),
        (8, True, "deepen"),
        (12, True, "escape"),
    ):
        mix = _resolve_f2_plateau_dock_mix(
            settings, rsi=rsi, n_near_miss_tight=2, force_hop_docks=True,
            diversify_escape=True, measured_near_best_gain=measured,
        )
        assert mix["mode"] == expected
        assert mix["escape_floor"] == (8 if rsi == 12 else 5 if expected == "escape" else 2)


def test_raw_f2_dock_mix_escapes_by_rsi4():
    settings = {
        "display_score": "docking",
        "escape_floor_dock_slots": 10,
        "escape_hop_dock_slots": 6,
        "other_murcko_f_dock_slots": 8,
        "champion_stall_escape_rsi": 8,
        "plateau_deepen_max_rsi": 4,
        "qed_polish_rounds": 2,
    }
    mix = _resolve_f2_plateau_dock_mix(
        settings,
        rsi=4,
        n_near_miss_tight=0,
        force_hop_docks=True,
        diversify_escape=True,
    )
    assert mix["mode"] == "escape"
    assert mix["plateau_escape"] is True
    assert mix["escape_floor"] >= 10
    assert mix["ban_champ_murcko"] is True


def test_underlimit_followup_shares_caps_and_expires(tmp_path):
    write_json(tmp_path / "round_040" / "docking_analysis.json", {
        "improvement": {"improved": True, "best_this_round": {"candidate_id": "incumbent"}},
    })

    def attempt(candidate, score):
        return {
            "candidate_id": candidate,
            "round_id": 40,
            "status": "completed",
            "measurement": {"direction": "minimize", "score": score},
        }

    def child(candidate, parent, scaffold, score, hypothesis=""):
        return {
            "candidate_id": candidate,
            "canonical_smiles": scaffold,
            "prediction": {"score": score},
            "proposal": {"parent_id": parent, "hypothesis": hypothesis},
        }

    attempts = [attempt("incumbent", -13), attempt("alternate", -12.5), attempt("distant", -11)]
    seed = child("seed", None, "seed_scaffold", -12)
    pool = [
        child("blocked", "incumbent", "seed_scaffold", -15, "enum_edits|edit=grow_me"),
        child("grow", "incumbent", "first_scaffold", -10, "enum_edits|edit=grow_me"),
        child("local", "incumbent", "local_scaffold", -13),
        child("too_far", "distant", "distant_scaffold", -16),
        child("alternate", "alternate", "second_scaffold", -12),
    ]
    for round_id, limit, expected in ((41, 3, ["grow", "alternate"]), (42, 2, ["grow"]), (43, 3, [])):
        batch = ScaffoldLedger(1, lambda key, **_: key, [seed, *pool])
        seed_reserve = [{"candidate_id": "seed"}]
        source, reserve = _underlimit_followup(
            tmp_path, round_id, _underlimit_measured_parents(attempts), pool, batch, seed_reserve, limit,
        )
        assert [row["candidate_id"] for row in reserve] == expected
        assert source == (40 if expected else None)
        assert sum(batch.counts.values()) == (1 + len(expected) if expected else 0)


def test_underlimit_plateau_enum_reserves_distinct_edits_from_measured_parents():
    def candidate(name, scaffold, hypothesis, score, parent=None):
        return {
            "candidate_id": name,
            "canonical_smiles": scaffold,
            "proposal": {"hypothesis": hypothesis, "parent_id": parent},
            "prediction": {"score": score},
        }

    seed = candidate("seed", "occupied", "", -10)
    scored = [
        candidate("local", "local", "other", -14),
        candidate("blocked", "occupied", "enum_edits|edit=grow_f", -13, "strong"),
        candidate("tested", "free_a", "enum_edits|edit=shrink", -13, "strong"),
        candidate("untested", "free_b", "enum_edits|edit=grow_me", -11, "strong"),
        candidate("other_same_edit", "free_a", "enum_edits|edit=grow_me", -14, "competitive"),
        candidate("other_distinct", "free_c", "enum_edits|edit=grow_f", -12, "competitive"),
        candidate("weak", "free_d", "enum_edits|edit=grow_f", -16, "distant"),
    ]
    batch = ScaffoldLedger(1, lambda key, **_: key, [seed, *scored])
    batch.admit("seed", [{"candidate_id": "seed"}])
    assert [_underlimit_enum_block(rsi) for rsi in range(4, 11)] == [
        False, True, True, True, False, False, True,
    ]
    measured = {"strong": (-13, 4), "competitive": (-12.5, 3), "distant": (-12.4, 2)}
    tested = {("strong", "shrink")}
    assert _pick_underlimit_plateau_enum(scored, batch, measured=measured, tested=tested, available=0) == []
    selected = _pick_underlimit_plateau_enum(scored, batch, measured=measured, tested=tested, available=2)
    assert [row["candidate_id"] for row in selected] == ["untested", "other_distinct"]
    assert batch.counts == {"occupied": 1, "free_b": 1, "free_c": 1}
