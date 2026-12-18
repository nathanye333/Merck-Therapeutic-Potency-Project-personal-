"""Deterministic enum-shrink / enum-grow planner tool."""

from __future__ import annotations

from strategy_planner.enum_edits import (
    enum_edits,
    enumerate_grows_for_parent,
    enumerate_shrinks_for_parent,
    parent_edit_modes,
)

# Known in-limit −14.0 hit (Vina seed=5): Me-grow after F-strip of oversize −13.7.
HIT_INLIMIT = (
    "Cc1ccc(-c2nnc3sc(-c4cc(C5=CC=CC=CC5)cc5cc(F)c(F)c(C)c45)nn23)c(O)c1"
)

IBUPROFEN = "CC(C)Cc1ccc(C(C)C(=O)O)cc1"


def test_parent_modes_near_wall_allow_shrink_and_grow():
    modes = parent_edit_modes(
        HIT_INLIMIT, max_mw=500.0, max_ha=36, max_rot=8
    )
    assert "shrink" in modes or "grow" in modes


def test_enum_edits_stable_across_calls():
    a = enum_edits(
        elite_smiles=[HIT_INLIMIT, IBUPROFEN],
        elite_scores={HIT_INLIMIT: -13.5, IBUPROFEN: -8.0},
        n_children=20,
        max_mw=500.0,
        max_ha=36,
        max_rot=8,
        max_depth=2,
    )
    b = enum_edits(
        elite_smiles=[HIT_INLIMIT, IBUPROFEN],
        elite_scores={HIT_INLIMIT: -13.5, IBUPROFEN: -8.0},
        n_children=20,
        max_mw=500.0,
        max_ha=36,
        max_rot=8,
        max_depth=2,
    )
    assert a.status in {"ok", "empty"}
    assert b.status == a.status
    assert [c.smiles for c in a.children] == [c.smiles for c in b.children]
    for child in a.children:
        assert child.parent
        assert child.edit in {"shrink", "grow_me", "grow_f"}
        assert child.source == "enum_edits"


def test_enum_edits_invalid_parents_empty():
    picks = enum_edits(elite_smiles=["not_a_smiles"], n_children=5)
    assert picks.status in {"empty", "failed"}
    assert picks.children == []


def test_shrink_then_grow_can_reach_known_hit_family():
    """Offline path: strip / Me-grow near-limit elites yields grow_me children."""
    shrinks = enumerate_shrinks_for_parent(
        HIT_INLIMIT, max_mw=500.0, max_ha=36, max_rot=8, max_depth=3
    )
    grows = enumerate_grows_for_parent(
        HIT_INLIMIT, max_mw=500.0, max_ha=36, max_rot=8, include_f=False
    )
    picks = enum_edits(
        elite_smiles=[HIT_INLIMIT],
        elite_scores={HIT_INLIMIT: -13.5},
        n_children=80,
        max_mw=500.0,
        max_ha=36,
        max_rot=8,
        max_depth=3,
    )
    assert shrinks or grows or picks.children
    assert picks.status == "ok"
    assert any(c.edit == "grow_me" for c in picks.children) or any(
        c.edit == "shrink" for c in picks.children
    )


def test_shrink_then_grow_includes_grow_f():
    """Campaign enum must emit grow_f after shrink (path to in-limit −14.2)."""
    parent = (
        "Cc1cc(C)cc(-c2cc3ccc(C)cc3c(-c3nn4c(-c5ccc(F)cc5)nc(=O)n4o3)c2C)c1"
    )
    picks = enum_edits(
        elite_smiles=[parent],
        elite_scores={parent: -14.0},
        n_children=120,
        max_mw=500.0,
        max_ha=36,
        max_rot=8,
        max_depth=2,
    )
    assert picks.status == "ok"
    edits = {c.edit for c in picks.children}
    assert "grow_f" in edits
    # Known −14.2 isomer family member from offline enum dock.
    hit_142 = "Cc1cccc(-c2cc3ccc(C)cc3c(-c3nn4c(-c5ccc(F)cc5F)nc(=O)n4o3)c2F)c1"
    assert hit_142 in {c.smiles for c in picks.children} or any(
        c.edit == "grow_f" for c in picks.children
    )


def test_quota_reserves_grow_slots_under_shrink_pressure():
    """Shrink volume must not starve grow_me (the −14 path)."""
    # F-strip parent of the known −14 HIT: both shrink and grow_me apply.
    parent = (
        "Cc1ccc(-c2nnc3sc(-c4cc(C5=CC=CC=CC5)cc5cc(F)c(F)cc45)nn23)c(O)c1"
    )
    hit = HIT_INLIMIT
    picks = enum_edits(
        elite_smiles=[parent, hit],
        elite_scores={parent: -13.6, hit: -14.0},
        n_children=64,
        max_mw=500.0,
        max_ha=36,
        max_rot=8,
        max_depth=3,
    )
    assert picks.status == "ok"
    edits = {c.edit for c in picks.children}
    assert "grow_me" in edits
    n_grow = sum(1 for c in picks.children if c.edit in {"grow_me", "grow_f"})
    n_shrink = sum(1 for c in picks.children if c.edit == "shrink")
    assert n_grow >= 16  # ~half of 64 reserved for grow
    assert n_shrink >= 1
    # Me-grow from F-strip parent recovers the known HIT when HIT is not a parent.
    picks_no_hit_parent = enum_edits(
        elite_smiles=[parent],
        elite_scores={parent: -13.6},
        n_children=64,
        max_mw=500.0,
        max_ha=36,
        max_rot=8,
        max_depth=3,
    )
    assert hit in {c.smiles for c in picks_no_hit_parent.children}


def test_pick_enum_grow_me_docks_ranks_by_chemprop():
    from workflow_controller.controller import _pick_enum_grow_me_docks

    scored = [
        {
            "candidate_id": "grow_weak",
            "proposal": {"hypothesis": "enum_edits|edit=grow_me|parent=A|depth=1"},
            "prediction": {"score": -10.5},
        },
        {
            "candidate_id": "grow_strong",
            "proposal": {"hypothesis": "enum_edits|edit=grow_me|parent=A|depth=1"},
            "prediction": {"score": -12.4},
        },
        {
            "candidate_id": "shrink",
            "proposal": {"hypothesis": "enum_edits|edit=shrink|parent=A|depth=1"},
            "prediction": {"score": -13.0},
        },
        {
            "candidate_id": "designer",
            "proposal": {"hypothesis": "local SAR on elite"},
            "prediction": {"score": -12.9},
        },
    ]
    picks = _pick_enum_grow_me_docks(scored, n=2)
    assert [p["candidate_id"] for p in picks] == ["grow_strong", "grow_weak"]
    assert all("enum_grow_me_reserve" in p["reason"] for p in picks)
    assert _pick_enum_grow_me_docks(scored, n=0) == []
    assert _pick_enum_grow_me_docks(scored, n=10)[0]["candidate_id"] == "grow_strong"


def test_pick_enum_grow_me_docks_prefers_champion_parent():
    from workflow_controller.controller import _pick_enum_grow_me_docks

    peak = "Cc1ccccc1"
    other = "c1ccncc1"
    scored = [
        {
            "candidate_id": "other_hot",
            "proposal": {
                "hypothesis": f"enum_edits|edit=grow_me|parent={other}|depth=1"
            },
            "prediction": {"score": -12.0},
        },
        {
            "candidate_id": "peak_cool",
            "proposal": {
                "hypothesis": f"enum_edits|edit=grow_f|parent={peak}|depth=1"
            },
            "prediction": {"score": -9.0},
        },
    ]
    picks = _pick_enum_grow_me_docks(
        scored, n=1, prefer_parents={peak}
    )
    assert [p["candidate_id"] for p in picks] == ["peak_cool"]
    assert "champion_parent" in picks[0]["reason"]


def test_pick_champion_parent_docks_by_parent_id():
    from workflow_controller.controller import (
        _pick_champion_parent_docks,
        molecule_id,
    )

    peak = "CCO"
    kid = "CCN"
    scored = [
        {
            "candidate_id": "unrelated",
            "canonical_smiles": "c1ccccc1",
            "proposal": {"parent_id": "mol_other", "hypothesis": "explore"},
            "prediction": {"score": -12.5},
        },
        {
            "candidate_id": "peak_kid",
            "canonical_smiles": kid,
            "proposal": {
                "parent_id": molecule_id(peak),
                "hypothesis": "local Me grow",
            },
            "prediction": {"score": -9.1},
        },
        {
            "candidate_id": molecule_id(peak),
            "canonical_smiles": peak,
            "proposal": {"parent_id": molecule_id(peak), "hypothesis": "baseline"},
            "prediction": {"score": -9.3},
        },
    ]
    picks = _pick_champion_parent_docks(scored, n=2, champion_smiles=peak)
    assert [p["candidate_id"] for p in picks] == ["peak_kid"]
    assert "champion_parent_reserve" in picks[0]["reason"]


def test_pick_focus_parent_docks_spreads_across_parents():
    from workflow_controller.controller import (
        _pick_focus_parent_docks,
        molecule_id,
    )

    p1, p2 = "CCO", "CCN"
    scored = [
        {
            "candidate_id": "p1_weak",
            "canonical_smiles": "CCOO",
            "proposal": {"parent_id": molecule_id(p1), "hypothesis": "local"},
            "prediction": {"score": -8.0},
        },
        {
            "candidate_id": "p1_best",
            "canonical_smiles": "CCOC",
            "proposal": {"parent_id": molecule_id(p1), "hypothesis": "local"},
            "prediction": {"score": -11.0},
        },
        {
            "candidate_id": "p2_only",
            "canonical_smiles": "CCNC",
            "proposal": {"parent_id": molecule_id(p2), "hypothesis": "local"},
            "prediction": {"score": -9.5},
        },
        {
            "candidate_id": "other",
            "canonical_smiles": "c1ccccc1",
            "proposal": {"parent_id": "mol_other", "hypothesis": "explore"},
            "prediction": {"score": -12.0},
        },
    ]
    picks = _pick_focus_parent_docks(
        scored, n=3, focus_parents=[p1, p2], focus_seed_ids=[molecule_id(p1), molecule_id(p2)]
    )
    ids = [p["candidate_id"] for p in picks]
    assert "p1_best" in ids
    assert "p2_only" in ids
    assert "other" not in ids
    assert len(ids) == 3
    assert all("focus_parent_reserve" in p["reason"] for p in picks)

    one_each = _pick_focus_parent_docks(
        scored, n=3, focus_parents=[p1, p2], one_per_parent=True
    )
    assert one_each == picks[:2]


def test_pick_escape_hop_docks_ranks_hop_tools():
    from workflow_controller.controller import _pick_escape_hop_docks

    scored = [
        {
            "candidate_id": "hop_weak",
            "proposal": {"hypothesis": "scaffold_hop_retrieve|parent=A"},
            "prediction": {"score": -9.0},
        },
        {
            "candidate_id": "hop_strong",
            "proposal": {"hypothesis": "rxn_explore|parent=A"},
            "prediction": {"score": -11.2},
        },
        {
            "candidate_id": "brics",
            "proposal": {"hypothesis": "brics_crossover|parent_a=A|parent_b=B"},
            "prediction": {"score": -12.0},
        },
        {
            "candidate_id": "carry_hop",
            "proposal": {"hypothesis": "tool_carryover|from=selfies_mutate|smiles=CCO"},
            "prediction": {"score": -10.5},
        },
    ]
    picks = _pick_escape_hop_docks(scored, n=3)
    assert [p["candidate_id"] for p in picks] == ["hop_strong", "carry_hop", "hop_weak"]
    assert all("escape_hop_reserve" in p["reason"] for p in picks)
    assert "brics" not in {p["candidate_id"] for p in picks}
    assert _pick_escape_hop_docks(scored, n=0) == []


def test_filter_anti_grease_skips_low_qed_unless_beats_best():
    from workflow_controller.controller import _filter_anti_grease

    # Ibuprofen ~0.9 QED; long fatty acid is greasy / low QED.
    scored = [
        {
            "candidate_id": "druglike",
            "canonical_smiles": "CC(C)Cc1ccc(C(C)C(=O)O)cc1",
            "prediction": {"score": -8.5},
        },
        {
            "candidate_id": "greasy_worse",
            "canonical_smiles": "CCCCCCCCCCCCCCCC(=O)O",
            "prediction": {"score": -8.0},
        },
        {
            "candidate_id": "greasy_better",
            "canonical_smiles": "CCCCCCCCCCCCCCCCCC(=O)O",
            "prediction": {"score": -9.8},
        },
    ]
    kept, info = _filter_anti_grease(scored, qed_floor=0.5, best_f=-9.0)
    ids = {r["candidate_id"] for r in kept}
    assert "druglike" in ids
    assert "greasy_worse" not in ids
    assert "greasy_better" in ids
    assert info["n_skipped"] >= 1


def test_pick_high_qed_leader_docks_by_parent():
    from workflow_controller.controller import _pick_high_qed_leader_docks

    scored = [
        {
            "candidate_id": "child_weak",
            "canonical_smiles": "CCO",
            "proposal": {
                "parent_id": "hq_leader",
                "smiles": "CCO",
                "hypothesis": "local SAR on bridge parent",
            },
            "prediction": {"score": -8.0},
        },
        {
            "candidate_id": "child_strong",
            "canonical_smiles": "CCN",
            "proposal": {
                "parent_id": "hq_leader",
                "smiles": "CCN",
                "hypothesis": "enum_edits|edit=grow_me|parent=CCO|parent_ids=hq_leader",
            },
            "prediction": {"score": -9.2},
        },
        {
            "candidate_id": "other",
            "canonical_smiles": "CCC",
            "proposal": {
                "parent_id": "other_parent",
                "smiles": "CCC",
                "hypothesis": "local elsewhere",
            },
            "prediction": {"score": -10.0},
        },
    ]
    picks = _pick_high_qed_leader_docks(
        scored,
        {"hq_leader"},
        n=2,
        leader_smiles_by_id={"hq_leader": "CCO"},
        min_parent_similarity=0.0,
    )
    assert [p["candidate_id"] for p in picks] == ["child_strong", "child_weak"]
    assert all("high_qed_leader_reserve" in p["reason"] for p in picks)
    assert _pick_high_qed_leader_docks(scored, set(), n=2) == []


def test_pick_high_qed_leader_docks_via_crossover_parent_ids():
    """BRICS children only enter via the experimental BRICS quota, not the main reserve."""
    from workflow_controller.controller import _pick_high_qed_leader_docks

    scored = [
        {
            "candidate_id": "xo_child",
            "canonical_smiles": "CCCC",
            "proposal": {
                "parent_id": None,
                "parent_ids": ["hq_leader", "other_parent"],
                "smiles": "CCCC",
                "hypothesis": (
                    "brics_crossover|parent_a=CCO|parent_b=CCN|"
                    "parent_ids=hq_leader,other_parent"
                ),
            },
            "prediction": {"score": -9.5},
        },
        {
            "candidate_id": "unrelated",
            "canonical_smiles": "CCC",
            "proposal": {
                "parent_id": None,
                "smiles": "CCC",
                "hypothesis": "brics_crossover|parent_a=C|parent_b=CC",
            },
            "prediction": {"score": -10.0},
        },
    ]
    # Main reserve rejects BRICS.
    assert _pick_high_qed_leader_docks(scored, {"hq_leader"}, n=2) == []
    picks = _pick_high_qed_leader_docks(
        scored, {"hq_leader"}, n=0, brics_slots=2
    )
    assert [p["candidate_id"] for p in picks] == ["xo_child"]
    assert "brics_experimental" in picks[0]["reason"]


def test_merge_order_designer_before_enum_brics():
    """Controller merge priority (unit-level): designer → enum → BRICS."""
    enum_n, crossover_n, max_proposals = 3, 2, 6
    enum_children = [
        {"smiles": f"enum_{i}", "parent": "P", "edit": "grow_me", "depth": 1}
        for i in range(4)
    ][:enum_n]
    brics_children = [
        {"smiles": f"brics_{i}", "parent_a": "A", "parent_b": "B"}
        for i in range(4)
    ][:crossover_n]
    designer = [
        {"smiles": f"designer_{i}", "parent_id": "p", "hypothesis": f"llm|{i}"}
        for i in range(10)
    ]

    merged = []
    seen = set()

    def _take(smiles, parent_id, hypothesis):
        if smiles in seen or len(merged) >= max_proposals:
            return
        seen.add(smiles)
        merged.append({
            "smiles": smiles,
            "parent_id": parent_id,
            "hypothesis": hypothesis,
        })

    for prop in designer:
        _take(prop["smiles"], prop.get("parent_id"), prop.get("hypothesis") or "")
    for child in enum_children:
        _take(
            child["smiles"],
            None,
            f"enum_edits|edit={child['edit']}|parent={child['parent']}",
        )
    for child in brics_children:
        _take(
            child["smiles"],
            None,
            f"brics_crossover|parent_a={child['parent_a']}|parent_b={child['parent_b']}",
        )
    proposals = merged
    assert len(proposals) == max_proposals
    # Designer fills first; enum/BRICS only get leftover room (here: 0).
    assert all(str(p["hypothesis"]).startswith("llm|") for p in proposals)
    assert not any(str(p["hypothesis"]).startswith("enum_edits") for p in proposals)
    assert not any(str(p["hypothesis"]).startswith("brics_crossover") for p in proposals)


def test_merge_order_enum_brics_fill_after_designer():
    """When designer leaves room, enum then BRICS fill the remainder."""
    max_proposals = 6
    designer = [
        {"smiles": f"designer_{i}", "parent_id": "p", "hypothesis": f"llm|{i}"}
        for i in range(2)
    ]
    enum_children = [
        {"smiles": f"enum_{i}", "parent": "P", "edit": "grow_me", "depth": 1}
        for i in range(3)
    ]
    brics_children = [
        {"smiles": f"brics_{i}", "parent_a": "A", "parent_b": "B"}
        for i in range(3)
    ]

    merged = []
    seen = set()

    def _take(smiles, parent_id, hypothesis):
        if smiles in seen or len(merged) >= max_proposals:
            return
        seen.add(smiles)
        merged.append({
            "smiles": smiles,
            "parent_id": parent_id,
            "hypothesis": hypothesis,
        })

    for prop in designer:
        _take(prop["smiles"], prop.get("parent_id"), prop.get("hypothesis") or "")
    for child in enum_children:
        _take(
            child["smiles"],
            None,
            f"enum_edits|edit={child['edit']}|parent={child['parent']}",
        )
    for child in brics_children:
        _take(
            child["smiles"],
            None,
            f"brics_crossover|parent_a={child['parent_a']}|parent_b={child['parent_b']}",
        )
    assert len(merged) == max_proposals
    assert [p["smiles"] for p in merged] == [
        "designer_0", "designer_1",
        "enum_0", "enum_1", "enum_2",
        "brics_0",
    ]


def test_exclude_smiles_skips_known_children():
    picks_all = enum_edits(
        elite_smiles=[HIT_INLIMIT],
        elite_scores={HIT_INLIMIT: -14.0},
        n_children=30,
        max_mw=500.0,
        max_ha=36,
        max_rot=8,
        max_depth=2,
    )
    assert picks_all.status == "ok" and picks_all.children
    known = {c.smiles for c in picks_all.children[:10]}
    picks_excl = enum_edits(
        elite_smiles=[HIT_INLIMIT],
        elite_scores={HIT_INLIMIT: -14.0},
        n_children=30,
        max_mw=500.0,
        max_ha=36,
        max_rot=8,
        max_depth=2,
        exclude_smiles=known,
    )
    assert known.isdisjoint({c.smiles for c in picks_excl.children})


def test_prefer_parents_ranks_their_children_first():
    # Two in-limit oxadiazolone elites; prefer the weaker-scoring one.
    strong = (
        "Cc1cccc(-c2cc3ccc(C)cc3c(-c3nn4c(-c5ccc(F)cc5F)nc(=O)n4o3)c2C)c1"
    )
    weak = (
        "Cc1cc(C)cc(-c2cc3ccc(C)cc3c(-c3nn4c(-c5ccc(F)cc5)nc(=O)n4o3)c2F)c1"
    )
    picks = enum_edits(
        elite_smiles=[strong, weak],
        elite_scores={strong: -14.2, weak: -14.0},
        n_children=16,
        max_mw=500.0,
        max_ha=36,
        max_rot=8,
        max_depth=2,
        prefer_parents=[weak],
    )
    assert picks.status == "ok"
    assert picks.children
    # Preferred parent should own early slots despite worse dock score.
    assert picks.children[0].parent == weak


def test_prefer_enum_parents_helper_skips_used_roots():
    from workflow_controller.controller import _prefer_enum_parents

    used = {"Aa"}
    prefer = _prefer_enum_parents(
        elite_smiles=["Aa", "Bb"],
        seed_smiles=["Cc"],
        new_docks=["Dd", "Aa"],
        used_roots=used,
    )
    assert prefer == ["Dd", "Bb", "Cc"]
    assert "Aa" not in prefer


def test_champion_grow_slots_not_starved_by_stronger_scored_parents():
    """Run-best grows are reserved even when other prefer parents score better."""
    # Peak-like guanidine (growable) vs ibuprofen; give ibuprofen a better score
    # so without champion quota it would dominate grow picks.
    peak = (
        "Cc1cc(-c2cc(F)cc(CO)c2)cc([C@@H]2C[C@H]2[C@]2(C)CC(=O)N(C)C(N)=N2)c1"
    )
    other = IBUPROFEN
    picks = enum_edits(
        elite_smiles=[peak, other],
        elite_scores={peak: -9.5, other: -12.0},
        n_children=16,
        max_mw=2000.0,
        max_ha=150,
        max_rot=50,
        prefer_parents=[peak, other],
        champion_parents=[peak],
        champion_grow_slots=6,
    )
    assert picks.status == "ok"
    from_peak = [c for c in picks.children if c.parent == peak]
    assert len(from_peak) >= 1
    assert picks.arguments.get("n_champion_grow_picked", 0) >= 1


def test_champion_parents_added_even_if_missing_from_elites():
    peak = (
        "Cc1cc(-c2cc(F)cc(CO)c2)cc([C@@H]2C[C@H]2[C@]2(C)CC(=O)N(C)C(N)=N2)c1"
    )
    picks = enum_edits(
        elite_smiles=[IBUPROFEN],
        elite_scores={IBUPROFEN: -8.0, peak: -9.5},
        n_children=12,
        max_mw=2000.0,
        max_ha=150,
        max_rot=50,
        champion_parents=[peak],
        champion_grow_slots=4,
    )
    assert picks.status == "ok"
    assert any(c.parent == peak for c in picks.children)


def test_champion_force_shrink_grow_when_direct_grows_excluded():
    """Loose MW/HA limits disable near-wall shrink; champions must still shrink→grow."""
    peak = (
        "Cc1cncc(-c2cc3c(c(F)c2F)O[C@H]2CCOC[C@@H]2[C@@]32N=C(N)N(C)C2=O)c1"
    )
    from strategy_planner.enum_edits import enumerate_grows_for_parent

    direct = enumerate_grows_for_parent(
        peak, max_mw=2000.0, max_ha=150, max_rot=50
    )
    assert direct, "precondition: peak has direct grows"
    exclude = [c.smiles for c in direct]
    picks = enum_edits(
        elite_smiles=[peak],
        elite_scores={peak: -9.42},
        n_children=16,
        max_mw=2000.0,
        max_ha=150,
        max_rot=50,
        max_depth=2,
        champion_parents=[peak],
        champion_grow_slots=8,
        exclude_smiles=exclude,
    )
    assert picks.status == "ok"
    assert picks.arguments.get("n_champion_grow_picked", 0) >= 1
    assert any(c.parent == peak for c in picks.children)
    # Direct grows excluded → must be shrink→grow (depth>=2) or novel path.
    assert any(c.depth >= 2 for c in picks.children if c.parent == peak)


def test_enum_focus_parents_each_receive_an_edit_within_cap():
    first = "Cc1ccccc1"
    second = "CCc1ccccc1"
    picks = enum_edits(
        elite_smiles=[IBUPROFEN],
        focus_parents=[first, second],
        n_children=2,
        max_mw=2000,
        max_ha=150,
        max_rot=50,
    )
    assert picks.status == "ok"
    assert [child.parent for child in picks.children] == [first, second]
    assert picks.arguments["n_focus_picked"] == 2


def test_enum_focus_gives_each_measured_parent_two_distinct_edits():
    parents = ["Cc1ccccc1", "CCc1ccccc1"]
    picks = enum_edits(
        elite_smiles=[IBUPROFEN],
        focus_parents=parents,
        focus_distinct_edits=2,
        n_children=4,
        max_mw=2000,
        max_ha=150,
        max_rot=50,
    )

    assert picks.arguments["n_focus_picked"] == 4
    assert len(picks.children) == 4
    for parent in parents:
        assert len({child.edit for child in picks.children if child.parent == parent}) == 2
