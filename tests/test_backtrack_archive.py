"""In-run diverse backtrack archive for plateau reseed."""

from __future__ import annotations

import json

from strategy_planner.backtrack_archive import (
    ARCHIVE_FILE,
    BacktrackArchive,
    BacktrackMember,
    archive_as_elite_molecules,
    load_backtrack_archive,
    merge_reseed_picks,
    pick_backtrack_seeds,
    update_backtrack_archive,
    write_backtrack_archive,
)
from strategy_planner.niche_slots import update_niche_slots
from strategy_planner.schemas import DockstringSeedPick, EliteMolecule
from workflow_controller.plateau_reseed import build_plateau_reseed_picks, picks_to_artifact

ASPIRIN = "CC(=O)Oc1ccccc1C(=O)O"
CAFFEINE = "Cn1cnc2c1c(=O)n(C)c(=O)n2C"
SULFONAMIDE = "Cc1ccc(cc1)S(=O)(=O)Nc1ccccc1"
IBUPROFEN = "CC(C)Cc1ccc(C(C)C(=O)O)cc1"
Q_3OME = "COc1cccc(Nc2ncnc3ccccc23)c1"
Q_4OME = "COc1ccc(Nc2ncnc3ccccc23)cc1"
LIDOCAINE = "CCN(CC)CC(=O)Nc1c(C)cccc1C"


def test_admit_by_threshold_and_reject_weak():
    archive = update_backtrack_archive(
        None,
        [
            {"candidate_id": "a", "smiles": ASPIRIN, "score": -11.5},
            {"candidate_id": "b", "smiles": CAFFEINE, "score": -10.0},
        ],
        round_id=1,
        score_threshold=-11.0,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=10,
    )
    smiles = {m.smiles for m in archive.members}
    assert any("C(=O)O" in s or s == ASPIRIN or "Oc1ccccc1" in s for s in smiles) or len(archive.members) == 1
    assert all(m.score <= -11.0 for m in archive.members)
    assert len(archive.members) == 1


def test_diversity_and_scaffold_cap():
    # Near-analogs of quinazoline should not both enter with tight similarity.
    archive = update_backtrack_archive(
        None,
        [
            {"candidate_id": "q1", "smiles": Q_3OME, "score": -12.0},
            {"candidate_id": "q2", "smiles": Q_4OME, "score": -11.8},
            {"candidate_id": "ibu", "smiles": IBUPROFEN, "score": -11.2},
        ],
        round_id=2,
        score_threshold=-11.0,
        max_similarity=0.55,
        max_per_scaffold=1,
        max_size=10,
    )
    assert len(archive.members) >= 2
    assert len(archive.members) <= 3
    # At most one quinazoline-like when max_per_scaffold=1 and they share scaffold.
    scaffolds = [m.scaffold for m in archive.members if m.scaffold]
    assert len(scaffolds) == len(set(scaffolds)) or len(archive.members) == len(set(scaffolds))


def test_pareto_better_near_neighbor_replaces_worse():
    """A better dock that is too similar should displace the worse near-neighbor."""
    prev = update_backtrack_archive(
        None,
        [
            {"candidate_id": "q1", "smiles": Q_3OME, "score": -12.0},
            {"candidate_id": "ibu", "smiles": IBUPROFEN, "score": -11.2},
        ],
        round_id=1,
        score_threshold=-11.0,
        max_similarity=0.55,
        max_per_scaffold=5,
        max_size=10,
    )
    assert any(m.candidate_id == "q1" for m in prev.members)
    nxt = update_backtrack_archive(
        prev,
        [{"candidate_id": "q2", "smiles": Q_4OME, "score": -12.5}],
        round_id=2,
        score_threshold=-11.0,
        max_similarity=0.55,
        max_per_scaffold=5,
        max_size=10,
    )
    ids = {m.candidate_id for m in nxt.members}
    assert "q2" in ids
    assert "q1" not in ids  # worse near-analog replaced
    assert "ibu" in ids


def test_pareto_worse_near_neighbor_rejected():
    """A worse dock that is too similar must not displace a better near-neighbor."""
    prev = update_backtrack_archive(
        None,
        [
            {"candidate_id": "q1", "smiles": Q_3OME, "score": -12.5},
            {"candidate_id": "ibu", "smiles": IBUPROFEN, "score": -11.2},
        ],
        round_id=1,
        score_threshold=-11.0,
        max_similarity=0.55,
        max_per_scaffold=5,
        max_size=10,
    )
    nxt = update_backtrack_archive(
        prev,
        [{"candidate_id": "q2", "smiles": Q_4OME, "score": -12.0}],
        round_id=2,
        score_threshold=-11.0,
        max_similarity=0.55,
        max_per_scaffold=5,
        max_size=10,
    )
    ids = {m.candidate_id for m in nxt.members}
    assert "q1" in ids
    assert "q2" not in ids
    assert "ibu" in ids


def test_no_evict_when_leader_improves_but_archive_not_full():
    prev = update_backtrack_archive(
        None,
        [
            {"candidate_id": "a", "smiles": ASPIRIN, "score": -11.2},
            {"candidate_id": "c", "smiles": CAFFEINE, "score": -11.1},
        ],
        round_id=1,
        score_threshold=-11.0,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=10,
    )
    first_ids = {m.candidate_id for m in prev.members}
    # New stronger dock on a different molecule; previous members stay.
    nxt = update_backtrack_archive(
        prev,
        [{"candidate_id": "ibu", "smiles": IBUPROFEN, "score": -12.5}],
        round_id=2,
        score_threshold=-11.0,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=10,
    )
    assert first_ids <= {m.candidate_id for m in nxt.members}
    assert any(m.candidate_id == "ibu" for m in nxt.members)


def test_full_archive_replace_worst():
    members = [
        BacktrackMember(candidate_id="w", smiles=ASPIRIN, score=-11.0, first_seen_round=1, last_seen_round=1),
        BacktrackMember(candidate_id="m", smiles=CAFFEINE, score=-11.5, first_seen_round=1, last_seen_round=1),
    ]
    prev = BacktrackArchive(updated_round=1, members=members)
    nxt = update_backtrack_archive(
        prev,
        [{"candidate_id": "best", "smiles": IBUPROFEN, "score": -12.0}],
        round_id=3,
        score_threshold=-11.0,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=2,
    )
    assert len(nxt.members) == 2
    ids = {m.candidate_id for m in nxt.members}
    assert "best" in ids
    assert "w" not in ids  # worst (-11.0) replaced
    assert "m" in ids


def test_pick_backtrack_seeds_excludes_elites_and_respects_n():
    archive = update_backtrack_archive(
        None,
        [
            {"candidate_id": "a", "smiles": ASPIRIN, "score": -11.5},
            {"candidate_id": "c", "smiles": CAFFEINE, "score": -11.4},
            {"candidate_id": "s", "smiles": SULFONAMIDE, "score": -11.3},
            {"candidate_id": "i", "smiles": IBUPROFEN, "score": -11.2},
        ],
        round_id=1,
        score_threshold=-11.0,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=10,
    )
    picks = pick_backtrack_seeds(
        archive,
        elite_smiles=[ASPIRIN],
        exclude_smiles=[CAFFEINE],
        n=2,
        max_similarity=0.99,
    )
    assert len(picks) == 2
    smiles = {p.smiles for p in picks}
    assert ASPIRIN not in smiles
    assert all(p.source == "in_run_backtrack" for p in picks)
    assert all(p.seed_id in {"s", "i", "c", "a"} for p in picks)


def test_merge_reseed_archive_first():
    backtrack = [
        DockstringSeedPick(
            seed_id="bt1", smiles=ASPIRIN, dock=-11.5, source="in_run_backtrack"
        )
    ]
    dockstring = [
        DockstringSeedPick(
            seed_id="ds1", smiles=IBUPROFEN, dock=-10.0, source="dockstring_pick_dockstring_seeds"
        ),
        DockstringSeedPick(
            seed_id="ds2", smiles=ASPIRIN, dock=-9.0, source="dockstring_pick_dockstring_seeds"
        ),
    ]
    merged = merge_reseed_picks(backtrack, dockstring, n=2)
    assert merged[0].source == "in_run_backtrack"
    assert len(merged) == 2
    assert {p.smiles for p in merged} == {ASPIRIN, IBUPROFEN}


def test_build_plateau_reseed_picks_archive_first(tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    archive = update_backtrack_archive(
        None,
        [
            {"candidate_id": "a", "smiles": ASPIRIN, "score": -11.5},
            {"candidate_id": "c", "smiles": CAFFEINE, "score": -11.4},
        ],
        round_id=2,
        score_threshold=-11.0,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=10,
    )
    write_backtrack_archive(run_dir / ARCHIVE_FILE, archive)

    # Missing dockstring → archive capped at max_backtrack_slots (no top-up).
    picks = build_plateau_reseed_picks(
        run_dir=run_dir,
        dataset_path=tmp_path / "missing.tsv",
        target="F2",
        elite_smiles=[Q_3OME],
        n_candidates=4,
        max_similarity=0.99,
        backtrack_enabled=True,
        backtrack_prefer=True,
        backtrack_max_fraction=0.5,
    )
    assert picks.all_picks()
    assert all(p.source == "in_run_backtrack" for p in picks.all_picks())
    assert len(picks.all_picks()) <= 2
    assert picks.arguments["max_backtrack_slots"] == 2
    assert picks.arguments["min_dockstring_slots"] == 2


def test_backtrack_max_fraction_caps_archive_slots(tmp_path):
    """Primary archive allocation is capped; dockstring gets a reserved floor."""
    import csv
    from rdkit import Chem

    run_dir = tmp_path / "run"
    run_dir.mkdir()
    rows = [
        ("a", ASPIRIN, -12.0),
        ("c", CAFFEINE, -11.8),
        ("s", SULFONAMIDE, -11.6),
        ("i", IBUPROFEN, -11.4),
    ]
    archive = update_backtrack_archive(
        None,
        [{"candidate_id": cid, "smiles": smi, "score": sc} for cid, smi, sc in rows],
        round_id=1,
        score_threshold=-11.0,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=10,
    )
    write_backtrack_archive(run_dir / ARCHIVE_FILE, archive)

    # Rich dockstring pool far from elites/archive so the floor can be filled.
    ds_mols = [
        (LIDOCAINE, -10.5),
        ("CCN(CC)CCCC(C)Nc1ccnc2cc(Cl)ccc12", -10.4),  # chloroquine-like
        ("CN1C(=O)CN=C(c2ccccc2)c2cc(Cl)ccc21", -10.3),  # diazepam
        ("COc1ccc2cc(C(C)C(=O)O)ccc2c1", -10.2),  # naproxen
    ]
    ds = tmp_path / "dockstring-dataset.tsv"
    with ds.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t")
        writer.writerow(["inchikey", "smiles", "F2", "F10", "DRD2"])
        for smi, sc in ds_mols:
            key = Chem.MolToInchiKey(Chem.MolFromSmiles(smi))
            writer.writerow([key, smi, repr(sc), "", ""])

    picks = build_plateau_reseed_picks(
        run_dir=run_dir,
        dataset_path=ds,
        target="F2",
        elite_smiles=[Q_3OME],
        n_candidates=4,
        max_similarity=0.55,
        backtrack_enabled=True,
        backtrack_prefer=True,
        backtrack_max_fraction=0.5,
    )
    assert picks.arguments["max_backtrack_slots"] == 2
    assert picks.arguments["min_dockstring_slots"] == 2
    n_bt = sum(1 for p in picks.all_picks() if p.source == "in_run_backtrack")
    n_ds = sum(1 for p in picks.all_picks() if p.source != "in_run_backtrack")
    assert n_bt <= 2
    assert n_ds >= 1
    assert "in_run_backtrack" in {p.source for p in picks.all_picks()}


def test_niche_prefers_archive_over_basin():
    pool = [EliteMolecule(seed_id="leader", smiles=Q_3OME, dock=-13.0)]
    archive_parents = [
        EliteMolecule(seed_id="bt_asp", smiles=ASPIRIN, dock=-11.5),
        EliteMolecule(seed_id="bt_caf", smiles=CAFFEINE, dock=-11.2),
    ]
    basin_parents = [
        EliteMolecule(seed_id="basin_01", smiles=LIDOCAINE, dock=-10.0),
    ]
    preferred = archive_parents + basin_parents
    state = update_niche_slots(
        None,
        pool,
        n_slots=2,
        preferred_parents=preferred,
        max_similarity_to_leader=0.99,
        round_index=4,
    )
    assert len(state.slots) >= 1
    # Archive parents listed first should fill seats before basin.
    assert state.slots[0].seed_id.startswith("bt_")


def test_load_write_roundtrip(tmp_path):
    archive = update_backtrack_archive(
        None,
        [{"candidate_id": "a", "smiles": ASPIRIN, "score": -11.5}],
        round_id=1,
        score_threshold=-11.0,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=10,
    )
    path = tmp_path / ARCHIVE_FILE
    write_backtrack_archive(path, archive)
    loaded = load_backtrack_archive(path)
    assert loaded is not None
    assert loaded.members[0].candidate_id == "a"
    elites = archive_as_elite_molecules(loaded)
    assert elites[0].seed_id == "a"
    assert json.loads(path.read_text())["updated_round"] == 1


def test_seed_run_from_global_and_merge_back(tmp_path):
    from strategy_planner.backtrack_archive import (
        merge_run_archive_into_global,
        seed_run_archive_from_global,
    )

    global_path = tmp_path / "global.json"
    write_backtrack_archive(
        global_path,
        update_backtrack_archive(
            None,
            [
                {"candidate_id": "g1", "smiles": ASPIRIN, "score": -11.8},
                {"candidate_id": "g2", "smiles": CAFFEINE, "score": -11.2},
            ],
            round_id=9,
            score_threshold=-11.0,
            max_similarity=0.99,
            max_per_scaffold=5,
            max_size=10,
            member_source="prior_run",
        ),
    )
    run_dir = tmp_path / "run_a"
    run_dir.mkdir()
    seeded = seed_run_archive_from_global(
        run_dir,
        global_path,
        score_threshold=-11.0,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=10,
    )
    assert seeded is not None
    assert len(seeded.members) >= 1
    assert all(m.source == "prior_run" for m in seeded.members)
    assert (run_dir / ARCHIVE_FILE).is_file()

    # Second seed is a no-op when run archive already has members.
    again = seed_run_archive_from_global(run_dir, global_path)
    assert len(again.members) == len(seeded.members)

    grown = update_backtrack_archive(
        seeded,
        [{"candidate_id": "new", "smiles": IBUPROFEN, "score": -12.1}],
        round_id=1,
        score_threshold=-11.0,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=10,
    )
    merge_run_archive_into_global(
        grown,
        global_path,
        score_threshold=-11.0,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=32,
        round_id=1,
    )
    global_after = load_backtrack_archive(global_path)
    assert global_after is not None
    assert any(m.score <= -12.0 for m in global_after.members)


def test_harvest_archives_into_global(tmp_path):
    from strategy_planner.backtrack_archive import harvest_archives_into_global

    a1 = tmp_path / "r1" / ARCHIVE_FILE
    a2 = tmp_path / "r2" / ARCHIVE_FILE
    write_backtrack_archive(
        a1,
        update_backtrack_archive(
            None,
            [{"candidate_id": "a", "smiles": ASPIRIN, "score": -11.5}],
            round_id=1,
            score_threshold=-11.0,
            max_similarity=0.99,
            max_per_scaffold=5,
            max_size=10,
        ),
    )
    write_backtrack_archive(
        a2,
        update_backtrack_archive(
            None,
            [{"candidate_id": "b", "smiles": CAFFEINE, "score": -11.3}],
            round_id=2,
            score_threshold=-11.0,
            max_similarity=0.99,
            max_per_scaffold=5,
            max_size=10,
        ),
    )
    out = tmp_path / "global.json"
    merged = harvest_archives_into_global(
        [a1, a2],
        out,
        score_threshold=-11.0,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=32,
    )
    assert len(merged.members) == 2
    assert out.is_file()


def test_archive_metric_compatibility_rejects_legacy_raw(tmp_path):
    from strategy_planner.backtrack_archive import (
        archive_metric_compatible,
        records_from_analysis_ranking,
        seed_run_archive_from_global,
    )

    legacy = BacktrackArchive(
        updated_round=1,
        config={"score_threshold": -7.5},
        members=[
            BacktrackMember(
                candidate_id="raw1",
                smiles=ASPIRIN,
                score=-15.3,
                source="prior_run",
            )
        ],
    )
    assert not archive_metric_compatible(
        legacy, required_kind="f2_qed_pen", required_weight=10.0
    )

    labeled = update_backtrack_archive(
        None,
        [
            {
                "candidate_id": "f1",
                "smiles": ASPIRIN,
                "score": -10.5,
                "objective_score": -10.5,
                "metric_kind": "f2_qed_pen",
                "metric_weight": 10.0,
            }
        ],
        round_id=1,
        score_threshold=-7.5,
        max_similarity=0.99,
        max_per_scaffold=5,
        max_size=10,
    )
    assert labeled.config.get("metric_kind") == "f2_qed_pen"
    assert archive_metric_compatible(
        labeled, required_kind="f2_qed_pen", required_weight=10.0
    )

    global_path = tmp_path / "legacy_global.json"
    write_backtrack_archive(global_path, legacy)
    run_dir = tmp_path / "run_metric"
    run_dir.mkdir()
    seeded = seed_run_archive_from_global(
        run_dir,
        global_path,
        score_threshold=-7.5,
        required_metric_kind="f2_qed_pen",
        required_metric_weight=10.0,
    )
    assert seeded is None or not seeded.members

    rows = records_from_analysis_ranking(
        {
            "optimization_metric": {
                "kind": "f2_qed_pen",
                "weight": 10.0,
                "direction": "minimize",
            },
            "ranking": [
                {
                    "candidate_id": "c1",
                    "smiles": ASPIRIN,
                    "score": -10.2,
                    "qed": 0.8,
                }
            ],
        }
    )
    assert rows[0]["metric_kind"] == "f2_qed_pen"
    assert rows[0]["objective_score"] == -10.2
    assert rows[0]["qed"] == 0.8
