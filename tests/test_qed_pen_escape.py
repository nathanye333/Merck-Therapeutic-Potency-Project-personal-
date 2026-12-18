"""f2_qed_pen escape rails: polish, pin, recovery, dual incubate, near-miss f."""

from __future__ import annotations

from pathlib import Path

from strategy_planner.incubate_parents import (
    DOCK_POLISH_LABEL,
    QED_POTENCY_LABEL,
    select_incubate_parents,
)
from strategy_planner.qed_pen_escape import (
    is_dock_up_f_down,
    load_qed_recovery,
    update_qed_recovery_from_outcomes,
    upsert_qed_recovery_parents,
)
from strategy_planner.schemas import EliteMolecule, PlannerRequest
from strategy_planner.strategist import decide_strategy


def _qed_pen_request(**overrides) -> PlannerRequest:
    payload = {
        "round_id": "r10",
        "round_index": 9,
        "human_objective": {
            "target": "F2",
            "goal": "lower f",
            "soft_threshold": -12.5,
        },
        "budgets": {
            "max_propose": 50,
            "max_dock_k": 8,
            "max_rounds": 100,
            "rounds_remaining": 90,
        },
        "elite_pool": [
            {
                "seed_id": "champ",
                "smiles": "CC(=O)Oc1ccccc1C(=O)O",
                "dock": -10.5,
            }
        ],
        "digest": {"rounds_since_improvement": 2, "avoid_smarts": []},
        "objective": "strong_diverse_lineages",
        "objective_prompt": "f2_qed_pen optimize f = F2 + 10*(1-QED)",
        "qed_polish_rounds": 6,
        "best_f_pin_rsi": 12,
        "lineage_summary": {
            "n_lineages_le_12_5": 0,
            "leader_dock_fraction": 0.2,
            "best_dock": -10.5,
            "best_score": -10.5,
            "score_metric": "f2_qed_pen",
            "lineages": [
                {
                    "murcko": "champ_mk",
                    "best_dock": -13.1,
                    "best_score": -10.5,
                    "n_docked": 20,
                    "fraction_of_all_docks": 0.2,
                    "trend": "flat",
                    "rounds_since_lineage_improve": 2,
                }
            ],
        },
    }
    payload.update(overrides)
    return PlannerRequest.model_validate(payload)


def test_polish_window_exploits_best_f_before_diversify():
    # best_f=-10.5 is within 2.5 of soft=-12.5 → polish.
    decision = decide_strategy(
        _qed_pen_request(
            digest={
                "rounds_since_improvement": 2,
                "best_dock_so_far": -10.5,
                "avoid_smarts": [],
            }
        )
    )
    assert decision.stance == "exploit_lineage"
    assert "polish window" in decision.rationale.lower()


def test_polish_window_skips_early_weak_best():
    decision = decide_strategy(
        _qed_pen_request(
            digest={
                "rounds_since_improvement": 1,
                "best_dock_so_far": -8.5,
                "avoid_smarts": [],
            },
            elite_pool=[
                {"seed_id": "weak", "smiles": "CC(=O)Oc1ccccc1C(=O)O", "dock": -8.5}
            ],
            lineage_summary={
                "n_lineages_le_12_5": 0,
                "leader_dock_fraction": 0.2,
                "best_dock": -8.5,
                "best_score": -8.5,
                "score_metric": "f2_qed_pen",
                "lineages": [],
            },
        )
    )
    assert decision.stance == "diversify"


def test_phase_a_diversifies_when_polish_exhausted_and_no_f_lineages():
    decision = decide_strategy(
        _qed_pen_request(
            digest={
                "rounds_since_improvement": 20,
                "best_dock_so_far": -10.5,
                "avoid_smarts": [],
            },
            plateau_deepen_max_rsi=12,
        )
    )
    assert decision.stance == "diversify"
    assert "high-RSI pivot" in decision.rationale or "n_lineages_le_12_5=0" in decision.rationale
    # Live best-f scaffold must be in avoid so focus sanitize can strip it.
    assert decision.avoid_lineage_ids


def test_dock_up_f_down_detection_and_recovery_state(tmp_path: Path):
    parent = "CC(=O)Oc1ccccc1C(=O)O"
    # Aspirin QED ~0.55 ⇒ parent_f=-8.0 implies parent_dock ≈ -12.5.
    # Child dock −14 beats parent; child f −7 is worse than −8.
    assert is_dock_up_f_down(
        parent_smiles=parent,
        parent_f=-8.0,
        best_child_dock=-14.0,
        best_child_f=-7.0,
    )
    flagged = update_qed_recovery_from_outcomes(
        tmp_path,
        [
            {
                "parent": parent,
                "parent_f": -8.0,
                "best_child_dock": -14.0,
                "best_child_f": -7.0,
            }
        ],
        ttl=3,
    )
    assert parent in flagged
    state = load_qed_recovery(tmp_path)
    assert state["parents"][0]["smiles"] == parent
    assert state["parents"][0]["ttl"] == 3
    upsert_qed_recovery_parents(tmp_path, [parent], ttl=5)
    assert load_qed_recovery(tmp_path)["parents"][0]["ttl"] == 5


def test_dual_incubate_tracks():
    ranking = [
        {
            "candidate_id": "docky",
            "smiles": "CCCCCCCCCCCCN",  # greasy-ish amine
            "score": -9.0,
            "raw_docking_score": -11.5,
            "qed": 0.58,
            "mode": "explore",
        },
        {
            "candidate_id": "qeddy",
            "smiles": "CC(=O)Oc1ccccc1C(=O)O",
            "score": -9.2,
            "raw_docking_score": -9.6,
            "qed": 0.80,
            "mode": "explore",
        },
    ]
    parents = select_incubate_parents(
        ranking,
        run_best=-9.5,
        dock_ceil=-9.5,
        qed_floor=0.70,
        f_margin=0.75,
        max_parents=4,
    )
    labels = {p.short_label for p in parents}
    assert DOCK_POLISH_LABEL in labels or any(
        (p.short_label or "").startswith("incubate:") for p in parents
    )
    assert QED_POTENCY_LABEL in labels or any(p.seed_id == "qeddy" for p in parents)


def test_pick_near_miss_f_docks():
    from workflow_controller.controller import _pick_near_miss_f_docks

    # Aspirin QED ~0.55 ⇒ pred_dock=-12 → pred_f ≈ -7.5 (within 1 of run_best=-7.0).
    scored = [
        {
            "candidate_id": "near",
            "canonical_smiles": "CC(=O)Oc1ccccc1C(=O)O",
            "prediction": {"score": -12.0},
        },
        {
            "candidate_id": "far",
            "canonical_smiles": "CCCCCCCCCCCCN",
            "prediction": {"score": -6.0},
        },
    ]
    picks = _pick_near_miss_f_docks(
        scored, n=2, run_best_f=-7.0, margin=1.0, weight=10.0
    )
    ids = [p["candidate_id"] for p in picks]
    assert "near" in ids
    assert "far" not in ids


def test_escape_hop_predicted_f_gate_drops_greasy_kids():
    from workflow_controller.controller import _pick_escape_hop_docks, _predicted_f

    # Ibuprofen QED ~0.9; long amine is greasy → worse predicted f despite stronger dock.
    scored = [
        {
            "candidate_id": "hop_greasy",
            "canonical_smiles": "CCCCCCCCCCCCN",
            "proposal": {
                "hypothesis": "rxn_explore|x",
                "smiles": "CCCCCCCCCCCCN",
                "mode": "explore",
            },
            "prediction": {"score": -12.5},
        },
        {
            "candidate_id": "hop_druglike",
            "canonical_smiles": "CC(C)Cc1ccc(C(C)C(=O)O)cc1",
            "proposal": {
                "hypothesis": "scaffold_hop_retrieve|y",
                "smiles": "CC(C)Cc1ccc(C(C)C(=O)O)cc1",
                "mode": "explore",
            },
            "prediction": {"score": -10.0},
        },
    ]
    greasy_f = _predicted_f(scored[0], weight=10.0)
    drug_f = _predicted_f(scored[1], weight=10.0)
    assert greasy_f is not None and drug_f is not None
    assert greasy_f > drug_f

    picks = _pick_escape_hop_docks(
        scored,
        n=2,
        use_predicted_f=True,
        weight=10.0,
        run_best_f=-9.5,
        max_delta_f=1.5,
    )
    ids = [p["candidate_id"] for p in picks]
    assert ids == ["hop_druglike"]
    assert "predicted_f" in picks[0]["reason"]


def test_predicted_f_idempotent_after_metric_transform():
    from workflow_controller.controller import _predicted_f

    # Post-_apply_optimization_metric shape: score already f, raw dock preserved.
    row = {
        "canonical_smiles": "CC(C)Cc1ccc(C(C)C(=O)O)cc1",
        "prediction": {
            "score": -8.5,
            "endpoint": "F2_qed_pen",
            "units": "kcal/mol_eq",
            "direction": "minimize",
            "raw_docking_score": -10.0,
        },
    }
    assert _predicted_f(row, weight=10.0) == -8.5


def test_champion_family_f_prefers_near_champ_sar():
    from workflow_controller.controller import _pick_champion_family_f_docks

    champ = "CC(C)Cc1ccc(C(C)C(=O)O)cc1"  # ibuprofen
    scored = [
        {
            "candidate_id": "fam_child",
            "canonical_smiles": "CC(C)Cc1ccc(C(C)C(=O)O)cc1F",
            "proposal": {
                "hypothesis": "rxn_focus|parent",
                "smiles": "CC(C)Cc1ccc(C(C)C(=O)O)cc1F",
                "mode": "focus",
                "parent_smiles": champ,
            },
            "prediction": {"score": -10.2},
        },
        {
            "candidate_id": "distant",
            "canonical_smiles": "CCCCCCCCCCCCN",
            "proposal": {
                "hypothesis": "rxn_focus|other",
                "smiles": "CCCCCCCCCCCCN",
                "mode": "focus",
                "parent_smiles": "CCCCCCCCCC",
            },
            "prediction": {"score": -12.0},
        },
    ]
    picks = _pick_champion_family_f_docks(
        scored,
        n=2,
        champion_smiles=champ,
        run_best_f=-9.5,
        margin=2.0,
        weight=10.0,
        min_parent_similarity=0.4,
    )
    ids = [p["candidate_id"] for p in picks]
    assert "fam_child" in ids
    assert "distant" not in ids
    assert "champion_family_f_reserve" in picks[0]["reason"]


def test_other_murcko_f_excludes_champ_scaffold():
    from workflow_controller.controller import (
        _murcko_of_smiles,
        _pick_other_murcko_f_docks,
    )

    # Distinct fused Murcko (not bare benzene) vs a simple aryl acid.
    champ = "Cc1cccc(-c2cccc([C@@H]3C[C@H]3[C@]3(C)CC(=O)N(C)C(N)=N3)c2)c1"
    same = "Cc1cc(F)cc(-c2cccc([C@@H]3C[C@H]3[C@]3(C)CC(=O)N(C)C(N)=N3)c2)c1"
    other = "O=C(Nc1ccccc1)c1ccncc1"  # pyridine amide — different Murcko
    champ_m = _murcko_of_smiles(champ)
    assert champ_m
    assert _murcko_of_smiles(same) == champ_m
    assert _murcko_of_smiles(other) != champ_m
    scored = [
        {
            "candidate_id": "same_scaf",
            "canonical_smiles": same,
            "prediction": {
                "score": -9.4,
                "endpoint": "F2_qed_pen",
                "raw_docking_score": -10.5,
            },
        },
        {
            "candidate_id": "other_scaf",
            "canonical_smiles": other,
            "prediction": {
                "score": -8.5,
                "endpoint": "F2_qed_pen",
                "raw_docking_score": -9.5,
            },
        },
    ]
    picks = _pick_other_murcko_f_docks(
        scored,
        n=2,
        ban_murckos={champ_m},
        run_best_f=-9.0,
        margin=2.25,
        weight=10.0,
    )
    ids = [p["candidate_id"] for p in picks]
    assert "other_scaf" in ids
    assert "same_scaf" not in ids
    assert "other_murcko_f_reserve" in picks[0]["reason"]


def test_resolve_f2_plateau_dock_mix_modes():
    from workflow_controller.controller import _resolve_f2_plateau_dock_mix

    settings = {
        "qed_polish_rounds": 6,
        "plateau_escape_patience_rsi": 8,
        "plateau_deepen_max_rsi": 12,
        "focus_parent_dock_slots": 5,
        "near_miss_f_dock_slots": 4,
        "champion_family_f_dock_slots": 5,
        "champion_lineage_dock_slots": 2,
        "escape_hop_dock_slots": 4,
        "other_murcko_f_dock_slots": 5,
        "escape_floor_dock_slots": 5,
        "near_miss_productive_min": 2,
        "stale_escape_floor_dock_slots": 1,
        "diversify_focus_dock_slots": 2,
        "diversify_near_miss_dock_slots": 2,
        "diversify_family_f_dock_slots": 2,
        "diversify_champion_lineage_dock_slots": 1,
        "deepen_escape_floor_dock_slots": 2,
        "deepen_focus_dock_slots": 5,
        "deepen_near_miss_dock_slots": 4,
        "deepen_family_f_dock_slots": 4,
        "deepen_champion_lineage_dock_slots": 2,
        "pivot_escape_floor_dock_slots": 8,
        "pivot_escape_hop_dock_slots": 6,
        "pivot_other_murcko_f_dock_slots": 6,
        "pivot_same_murcko_dock_cap": 4,
    }
    polish = _resolve_f2_plateau_dock_mix(
        settings,
        rsi=2,
        n_near_miss_tight=0,
        force_hop_docks=True,
        diversify_escape=True,
    )
    assert polish["mode"] == "polish"
    assert polish["escape_floor"] == 0
    assert polish["n_focus"] == 5
    assert polish["plateau_escape"] is False

    deepen = _resolve_f2_plateau_dock_mix(
        settings,
        rsi=7,
        n_near_miss_tight=3,
        force_hop_docks=True,
        diversify_escape=True,
    )
    assert deepen["mode"] == "deepen"
    assert deepen["escape_floor"] == 2
    assert deepen["n_focus"] >= 5
    assert deepen["n_family"] >= 4

    # Brief sterile window before deepen-max.
    escape = _resolve_f2_plateau_dock_mix(
        settings,
        rsi=7,
        n_near_miss_tight=0,
        force_hop_docks=True,
        diversify_escape=True,
    )
    assert escape["mode"] == "escape"
    assert escape["escape_floor"] >= 5
    assert escape["n_focus"] == 2

    # High RSI + productive near-misses → still escape (deepen expired).
    pivot = _resolve_f2_plateau_dock_mix(
        settings,
        rsi=14,
        n_near_miss_tight=7,
        force_hop_docks=True,
        diversify_escape=True,
    )
    assert pivot["mode"] == "escape"
    assert pivot["escape_timed_out"] is True
    assert pivot["escape_floor"] >= 8
    assert pivot["n_hop"] >= 6
    assert pivot["n_champ"] == 0
    assert pivot["n_family"] == 0
    assert pivot["ban_champ_murcko"] is True
    assert pivot["same_murcko_cap"] == 0

    # Brief escape (pre-deepen-max) still keeps a thin local quota.
    assert escape["ban_champ_murcko"] is False
    assert escape["n_champ"] >= 1


def test_partition_escape_priority_tools():
    from workflow_controller.controller import _partition_escape_priority_tools

    kids = [
        ("enum_edits", {"smiles": "a"}),
        ("scaffold_hop_retrieve", {"smiles": "b"}),
        ("brics_crossover", {"smiles": "c"}),
        ("rxn_explore", {"smiles": "d"}),
        ("selfies_mutate", {"smiles": "e"}),
    ]
    pri, rest = _partition_escape_priority_tools(kids)
    assert [t for t, _ in pri] == [
        "scaffold_hop_retrieve",
        "rxn_explore",
        "selfies_mutate",
    ]
    assert [t for t, _ in rest] == ["enum_edits", "brics_crossover"]


def test_enforce_same_murcko_cap_drops_excess():
    from workflow_controller.controller import (
        _enforce_same_murcko_cap,
        _murcko_of_smiles,
    )

    champ = "Cc1cccc(-c2cccc([C@@H]3C[C@H]3[C@]3(C)CC(=O)N(C)C(N)=N3)c2)c1"
    same_b = "Cc1cc(F)cc(-c2cccc([C@@H]3C[C@H]3[C@]3(C)CC(=O)N(C)C(N)=N3)c2)c1"
    same_d = "Cc1cc(Cl)cc(-c2cccc([C@@H]3C[C@H]3[C@]3(C)CC(=O)N(C)C(N)=N3)c2)c1"
    other = "O=C(Nc1ccccc1)c1ccncc1"
    champ_m = _murcko_of_smiles(champ)
    assert _murcko_of_smiles(same_b) == champ_m
    assert _murcko_of_smiles(same_d) == champ_m
    assert _murcko_of_smiles(other) != champ_m
    scored_by_id = {
        "a": {"candidate_id": "a", "canonical_smiles": champ},
        "b": {"candidate_id": "b", "canonical_smiles": same_b},
        "c": {"candidate_id": "c", "canonical_smiles": other},
        "d": {"candidate_id": "d", "canonical_smiles": same_d},
    }
    reserved = [
        {"candidate_id": "a", "reason": "x"},
        {"candidate_id": "b", "reason": "x"},
        {"candidate_id": "c", "reason": "x"},
        {"candidate_id": "d", "reason": "x"},
    ]
    kept = _enforce_same_murcko_cap(
        reserved, scored_by_id=scored_by_id, champ_murcko=champ_m, cap=2
    )
    ids = [r["candidate_id"] for r in kept]
    assert ids == ["a", "b", "c"]  # d dropped; other-scaffold c kept
