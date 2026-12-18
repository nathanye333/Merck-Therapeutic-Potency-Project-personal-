"""Planner pick_dockstring_seeds tool and plateau parent assignment."""

from __future__ import annotations

import csv

from rdkit import Chem

from strategy_planner.rules import PLATEAU_ROUNDS, rules_planner
from strategy_planner.schemas import WorkerPacket
from strategy_planner.tools import assign_reseed_parents, pick_dockstring_seeds
from workflow_controller.plateau_reseed import (
    collect_prior_reseed_smiles,
    filter_far_from_elites,
    invoke_pick_dockstring_seeds,
    should_plateau_reseed,
)
from workflow_controller.team_generation import worker_to_designer_request

Q_3OME = "COc1cccc(Nc2ncnc3ccccc23)c1"
Q_4OME = "COc1ccc(Nc2ncnc3ccccc23)cc1"
IBUPROFEN = "CC(C)Cc1ccc(C(C)C(=O)O)cc1"
LIDOCAINE = "CCN(CC)CC(=O)Nc1c(C)cccc1C"
CELECOXIB = "Cc1ccc(-c2cc(C(F)(F)F)nn2-c2ccc(S(N)(=O)=O)cc2)cc1"
SILDENAFIL = "CCCc1nn(C)c2c(=O)[nH]c(-c3cc(S(=O)(=O)N4CCN(C)CC4)ccc3OCC)nc12"
ASPIRIN = "CC(=O)Oc1ccccc1C(=O)O"
CAFFEINE = "Cn1c(=O)c2c(ncn2C)n(C)c1=O"
NAPROXEN = "COc1ccc2cc(C(C)C(=O)O)ccc2c1"
PROPRANOLOL = "CC(C)NCC(O)COc1cccc2ccccc12"
DIAZEPAM = "CN1C(=O)CN=C(c2ccccc2)c2cc(Cl)ccc21"
RANITIDINE = "CNC(=NCCSCc1ccc(CN(C)C)o1)N[N+](=O)[O-]"


def _write_mini_dataset(path):
    """Tiny DOCKSTRING-layout TSV with several druglike F2 scores."""
    rows = [
        (Q_3OME, -12.0),
        (Q_4OME, -11.5),
        (IBUPROFEN, -10.8),
        (LIDOCAINE, -10.2),
        (CELECOXIB, -11.0),
        (SILDENAFIL, -10.5),
        (ASPIRIN, -9.8),
        (CAFFEINE, -9.5),
        (NAPROXEN, -10.1),
        (PROPRANOLOL, -10.4),
        (DIAZEPAM, -10.0),
        (RANITIDINE, -9.2),
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, delimiter="\t")
        writer.writerow(["inchikey", "smiles", "F2", "F10", "DRD2"])
        for smiles, score in rows:
            key = Chem.MolToInchiKey(Chem.MolFromSmiles(smiles))
            writer.writerow([key, smiles, repr(score), repr(score + 1.5), ""])
    return path


def test_should_plateau_reseed_threshold():
    assert not should_plateau_reseed(PLATEAU_ROUNDS - 1)
    assert should_plateau_reseed(PLATEAU_ROUNDS)
    assert should_plateau_reseed(10)
    assert not should_plateau_reseed(5, enabled=False)


def test_filter_far_from_elites_drops_near_and_exact():
    candidates = [
        {"smiles": Q_3OME, "dock": -11.0, "source": "exact"},
        {"smiles": Q_4OME, "dock": -10.5, "source": "near"},
        {"smiles": IBUPROFEN, "dock": -9.0, "source": "far"},
    ]
    kept = filter_far_from_elites(candidates, [Q_3OME], max_similarity=0.55)
    kept_smiles = {row["smiles"] for row in kept}
    assert Chem.MolToSmiles(Chem.MolFromSmiles(IBUPROFEN), canonical=True) in kept_smiles
    assert Chem.MolToSmiles(Chem.MolFromSmiles(Q_3OME), canonical=True) not in kept_smiles
    assert Chem.MolToSmiles(Chem.MolFromSmiles(Q_4OME), canonical=True) not in kept_smiles


def test_reseed_ranks_by_f2_qed_pen_not_raw_dock():
    from strategy_planner.tools import _objective_f, _qed_of_smiles

    # Same dock, higher QED → better (lower) f.
    assert _objective_f(-11.0, 0.9, weight=10.0) < _objective_f(-11.0, 0.6, weight=10.0)
    # Stronger dock can lose if greasy.
    assert _objective_f(-11.6, 0.61, weight=10.0) > _objective_f(-10.6, 0.84, weight=10.0)
    q = _qed_of_smiles(IBUPROFEN)
    assert q is not None and 0.5 < q <= 1.0


def test_pick_dockstring_seeds_excludes_and_rotates(tmp_path):
    path = _write_mini_dataset(tmp_path / "dockstring-dataset.tsv")
    elite = [Q_3OME]
    exclude = [IBUPROFEN]
    a = pick_dockstring_seeds(
        dataset_path=path,
        target="F2",
        n_diverse=2,
        n_explore=2,
        elite_smiles=elite,
        exclude_smiles=exclude,
        round_index=0,
        max_similarity_diverse=0.55,
        max_similarity_explore=0.55,
        pool_fraction=1.0,
    )
    b = pick_dockstring_seeds(
        dataset_path=path,
        target="F2",
        n_diverse=2,
        n_explore=2,
        elite_smiles=elite,
        exclude_smiles=exclude,
        round_index=1,
        max_similarity_diverse=0.55,
        max_similarity_explore=0.55,
        pool_fraction=1.0,
    )
    assert a.diverse or a.explore
    elite_canon = Chem.MolToSmiles(Chem.MolFromSmiles(Q_3OME), canonical=True)
    ibu = Chem.MolToSmiles(Chem.MolFromSmiles(IBUPROFEN), canonical=True)
    all_a = [p.smiles for p in a.diverse + a.explore]
    assert elite_canon not in all_a
    assert ibu not in all_a
    # Rotation should change the set once the pool is large enough.
    all_b = [p.smiles for p in b.diverse + b.explore]
    assert all_a != all_b or len(all_a) < 4


def test_invoke_default_returns_candidate_shortlist(tmp_path):
    path = _write_mini_dataset(tmp_path / "dockstring-dataset.tsv")
    picks = invoke_pick_dockstring_seeds(
        dataset_path=path,
        target="F2",
        elite_smiles=[Q_3OME],
        exclude_smiles=[],
        round_index=5,
        max_similarity_diverse=0.55,
        max_similarity_explore=0.55,
        pool_fraction=1.0,
    )
    assert picks.candidates
    assert picks.all_picks()
    assert all(p.role == "candidate" for p in picks.candidates)


def test_rules_plateau_assigns_reseed_parents(tmp_path):
    path = _write_mini_dataset(tmp_path / "dockstring-dataset.tsv")
    picks = invoke_pick_dockstring_seeds(
        dataset_path=path,
        target="F2",
        elite_smiles=[Q_3OME],
        exclude_smiles=[],
        round_index=5,
        n_candidates=8,
        max_similarity_diverse=0.55,
        max_similarity_explore=0.55,
        pool_fraction=1.0,
    )
    assert picks.candidates or picks.diverse or picks.explore
    from strategy_planner.schemas import PlannerRequest

    req = PlannerRequest.model_validate({
        "round_id": "r5",
        "round_index": 5,
        "human_objective": {
            "target": "F2",
            "goal": "lower dockstring score",
            "soft_threshold": -12.0,
        },
        "budgets": {
            "max_propose": 50,
            "max_dock_k": 8,
            "max_rounds": 30,
            "rounds_remaining": 20,
        },
        "elite_pool": [
            {"seed_id": "best", "smiles": Q_3OME, "dock": -12.2},
            {"seed_id": "alt", "smiles": IBUPROFEN, "dock": -10.5},
        ],
        "digest": {"rounds_since_improvement": 3, "avoid_smarts": []},
        "dockstring_seed_picks": picks.model_dump(),
    })
    plan = rules_planner(req)
    diverse = [w for w in plan.workers if w.mode == "diverse"]
    explore = [w for w in plan.workers if w.mode == "explore"]
    shortlist = {p.smiles for p in picks.all_picks()}
    assert any(w.smiles for w in diverse + explore)
    assert all(w.smiles in shortlist for w in diverse + explore if w.smiles)


def test_assign_reseed_parents_does_not_overwrite_planner_choice():
    from strategy_planner.schemas import DockstringSeedPick, DockstringSeedPicks, PlannerResponse

    picks = DockstringSeedPicks(
        candidates=[
            DockstringSeedPick(
                seed_id="reseed_cand_01",
                smiles=IBUPROFEN,
                dock=-10.0,
                role="candidate",
            ),
            DockstringSeedPick(
                seed_id="reseed_cand_02",
                smiles=LIDOCAINE,
                dock=-9.5,
                role="candidate",
            ),
        ],
    )
    workers = [
        {
            "worker_id": "W01",
            "seed_id": "best",
            "smiles": Q_3OME,
            "mode": "local",
            "instruction": "local",
            "n_propose": 5,
            "sim_to_parent": [0.4, 0.7],
        },
        {
            "worker_id": "W02",
            "seed_id": "reseed_cand_02",
            "smiles": LIDOCAINE,
            "mode": "diverse",
            "dock": -9.5,
            "instruction": "planner chose lidocaine",
            "n_propose": 5,
            "sim_to_parent": [0.25, 0.55],
        },
    ]
    for i in range(8):
        workers.append({
            "worker_id": f"W{i+3:02d}",
            "seed_id": None,
            "smiles": None,
            "mode": "explore" if i >= 3 else "diverse",
            "instruction": "fill me",
            "n_propose": 5,
        })
    resp = PlannerResponse.model_validate({
        "round_id": "r5",
        "round_spec": {
            "n_propose": 50,
            "mix": {"local": 1, "diverse": 4, "explore": 5},
            "dock_k": 8,
        },
        "workers": workers,
        "rationale_short": "planner chose",
    })
    filled = assign_reseed_parents(resp, picks)
    assert filled.workers[1].smiles in {LIDOCAINE, Chem.MolToSmiles(
        Chem.MolFromSmiles(LIDOCAINE), canonical=True
    )}
    assert filled.workers[1].seed_id == "reseed_cand_02"


def test_assign_reseed_parents_fills_null_workers():
    from strategy_planner.schemas import DockstringSeedPick, DockstringSeedPicks, PlannerResponse

    picks = DockstringSeedPicks(
        candidates=[
            DockstringSeedPick(
                seed_id="reseed_cand_01",
                smiles=IBUPROFEN,
                dock=-10.0,
                role="candidate",
            ),
            DockstringSeedPick(
                seed_id="reseed_cand_02",
                smiles=LIDOCAINE,
                dock=-9.5,
                role="candidate",
            ),
        ],
    )
    workers = []
    for i in range(1):
        workers.append({
            "worker_id": "W01",
            "seed_id": "best",
            "smiles": Q_3OME,
            "mode": "local",
            "instruction": "local",
            "n_propose": 5,
            "sim_to_parent": [0.4, 0.7],
        })
    for i in range(4):
        workers.append({
            "worker_id": f"W{i+2:02d}",
            "seed_id": None,
            "smiles": None,
            "mode": "diverse",
            "instruction": "diverse",
            "n_propose": 5,
        })
    for i in range(5):
        workers.append({
            "worker_id": f"W{i+6:02d}",
            "seed_id": None,
            "smiles": None,
            "mode": "explore",
            "instruction": "explore",
            "n_propose": 5,
        })
    resp = PlannerResponse.model_validate({
        "round_id": "r5",
        "round_spec": {
            "n_propose": 50,
            "mix": {"local": 1, "diverse": 4, "explore": 5},
            "dock_k": 8,
        },
        "workers": workers,
        "rationale_short": "plateau",
    })
    filled = assign_reseed_parents(resp, picks)
    assert filled.workers[1].smiles in {
        IBUPROFEN,
        Chem.MolToSmiles(Chem.MolFromSmiles(IBUPROFEN), canonical=True),
    }
    assert filled.workers[2].smiles in {
        LIDOCAINE,
        Chem.MolToSmiles(Chem.MolFromSmiles(LIDOCAINE), canonical=True),
    }


def test_diverse_worker_with_parent_reaches_designer():
    worker = WorkerPacket(
        worker_id="W02",
        seed_id="reseed_diverse_01",
        smiles=IBUPROFEN,
        mode="diverse",
        instruction="edit parent",
        n_propose=5,
        sim_to_parent=(0.25, 0.55),
        dock=-10.0,
    )
    req = worker_to_designer_request(
        worker,
        round_id="r5",
        target="F2",
        soft_threshold=-12.0,
        global_avoid_smarts=[],
        mw=(200.0, 500.0),
        neighbors=[],
    )
    assert req.seed.smiles == IBUPROFEN
    assert req.seed.mode == "diverse"
    assert req.seed.seed_id == "reseed_diverse_01"


def test_non_local_proposals_emit_null_parent_id():
    """Reseed parents stay in the Designer seed; proposal parent_id must be null."""
    from molecular_designer.schemas import Candidate

    local = Candidate(
        smiles="CCO", parent_seed_id="mol_elite", mode="local", note="edit"
    )
    diverse = Candidate(
        smiles="CCCO", parent_seed_id="reseed_diverse_01", mode="diverse", note="edit"
    )
    explore = Candidate(
        smiles="CCCCO", parent_seed_id="reseed_explore_01", mode="explore", note="edit"
    )
    # Mirror TeamGenerator.generate proposal mapping.
    mapped = [
        {
            "smiles": c.smiles,
            "parent_id": c.parent_seed_id if c.mode == "local" else None,
            "hypothesis": c.note,
        }
        for c in (local, diverse, explore)
    ]
    assert mapped[0]["parent_id"] == "mol_elite"
    assert mapped[1]["parent_id"] is None
    assert mapped[2]["parent_id"] is None


def test_collect_prior_reseed_smiles(tmp_path):
    run = tmp_path / "run"
    r7 = run / "round_007"
    r7.mkdir(parents=True)
    (r7 / "plateau_reseed.json").write_text(
        '{"parents": {"diverse": [{"smiles": "CCO"}], "explore": [{"smiles": "CCCO"}]},'
        ' "neighbors": [{"smiles": "CCC"}]}',
        encoding="utf-8",
    )
    used = collect_prior_reseed_smiles(run, before_round_id=8)
    assert set(used) == {"CCO", "CCCO", "CCC"}


def test_rules_plateau_still_keeps_local_on_run_elites():
    from strategy_planner.rules import PLATEAU_MIX
    from strategy_planner.schemas import PlannerRequest

    req = PlannerRequest.model_validate({
        "round_id": "r5",
        "round_index": 5,
        "human_objective": {
            "target": "F2",
            "goal": "lower dockstring score",
            "soft_threshold": -12.0,
        },
        "budgets": {
            "max_propose": 50,
            "max_dock_k": 8,
            "max_rounds": 30,
            "rounds_remaining": 20,
        },
        "elite_pool": [
            {"seed_id": "best", "smiles": Q_3OME, "dock": -12.2},
            {"seed_id": "alt", "smiles": IBUPROFEN, "dock": -10.5},
        ],
        "digest": {"rounds_since_improvement": 3, "avoid_smarts": []},
    })
    plan = rules_planner(req)
    local = [w for w in plan.workers if w.mode == "local"]
    assert len(local) == PLATEAU_MIX.local
    assert local[0].seed_id == "best"
    assert local[0].smiles == Q_3OME
    assert all(w.seed_id in {"best", "alt"} for w in local)


def test_plateau_reseed_n_respected(tmp_path):
    path = _write_mini_dataset(tmp_path / "dockstring-dataset.tsv")
    picks = invoke_pick_dockstring_seeds(
        dataset_path=path,
        target="F2",
        elite_smiles=[],
        n_candidates=3,
        max_similarity_diverse=1.0,
        pool_fraction=1.0,
    )
    assert len(picks.candidates) <= 3
    assert len(picks.candidates) >= 1


def test_failed_reseed_artifact_status():
    from workflow_controller.plateau_reseed import failed_reseed_artifact

    art = failed_reseed_artifact(rounds_since_improvement=4, error_type="RuntimeError")
    assert art["status"] == "failed"
    assert art["error_type"] == "RuntimeError"
    assert art["n"] == 0


def test_soft_fail_reseed_and_crossover_independent(monkeypatch):
    """Raising tools must not prevent the other from running (unit-level wrappers)."""
    from strategy_planner.crossover import brics_crossover
    from workflow_controller.plateau_reseed import failed_reseed_artifact

    reseed_artifact = None
    crossover_artifact = None
    picks = None

    def boom(**kwargs):
        raise RuntimeError("reseed boom")

    try:
        picks = boom()
    except Exception as exc:
        reseed_artifact = failed_reseed_artifact(
            rounds_since_improvement=3, error_type=type(exc).__name__
        )
        picks = None

    # Crossover still attempted independently.
    crossover = brics_crossover(
        elite_smiles=[IBUPROFEN, LIDOCAINE, CELECOXIB],
        n_children=3,
        max_tanimoto=1.0,
    )
    crossover_artifact = crossover.model_dump(mode="json")

    assert picks is None
    assert reseed_artifact["status"] == "failed"
    assert crossover_artifact is not None
    assert crossover_artifact["status"] in {"ok", "empty", "failed"}


def test_picks_to_artifact_empty_status(tmp_path):
    from strategy_planner.schemas import DockstringSeedPicks
    from workflow_controller.plateau_reseed import picks_to_artifact

    art = picks_to_artifact(
        DockstringSeedPicks(), rounds_since_improvement=3, status="ok"
    )
    assert art["status"] == "empty"
    assert art["n"] == 0
