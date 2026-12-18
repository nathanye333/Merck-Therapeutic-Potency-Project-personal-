"""Champion neighborhood depletion → force escape / richer edits."""

from __future__ import annotations

import json

from strategy_planner.champion_sar import (
    champion_llm_novelty_starved,
    direct_grows_exhausted,
)
from strategy_planner.enum_edits import enumerate_grows_for_parent
from strategy_planner.mcts_policy import (
    POLICY_ESCAPE,
    POLICY_RESEED,
    apply_mcts_policy,
)
from strategy_planner.schemas import (
    Budgets,
    EliteMolecule,
    HumanObjective,
    ModeCounts,
    NoveltyPolicy,
    PlannerRequest,
    PlannerResponse,
    RoundSpec,
    WorkerPacket,
)

PEAK = "Cc1cncc(-c2cc3c(c(F)c2F)O[C@H]2CCOC[C@@H]2[C@@]32N=C(N)N(C)C2=O)c1"


def test_direct_grows_exhausted_when_all_excluded():
    grows = enumerate_grows_for_parent(PEAK, max_mw=2000, max_ha=150, max_rot=50)
    assert grows
    assert not direct_grows_exhausted(PEAK, exclude_smiles=None)
    assert direct_grows_exhausted(
        PEAK, exclude_smiles=[c.smiles for c in grows]
    )


def test_champion_llm_novelty_starved(tmp_path):
    from strategy_planner.champion_sar import _mol_id

    champ_id = _mol_id(PEAK)
    rows = [
        {
            "canonical_smiles": "CCO",
            "eligible": False,
            "status": "duplicate",
            "proposal": {"parent_id": champ_id},
        },
        {
            "canonical_smiles": "CCN",
            "eligible": False,
            "status": "duplicate",
            "proposal": {"parent_id": champ_id},
        },
        {
            "canonical_smiles": "CCC",
            "eligible": False,
            "status": "duplicate",
            "proposal": {"parent_id": champ_id},
        },
    ]
    (tmp_path / "candidates.json").write_text(json.dumps(rows), encoding="utf-8")
    assert champion_llm_novelty_starved(tmp_path, PEAK) is True


def test_mcts_forces_escape_when_peak_grows_exhausted(tmp_path):
    grows = enumerate_grows_for_parent(PEAK, max_mw=2000, max_ha=150, max_rot=50)
    prev = tmp_path / "round_002"
    prev.mkdir()
    # Mark all direct grows as already seen.
    cands = [
        {
            "canonical_smiles": g.smiles,
            "eligible": False,
            "status": "duplicate",
            "proposal": {},
        }
        for g in grows
    ]
    (prev / "candidates.json").write_text(json.dumps(cands), encoding="utf-8")
    (prev / "elites.json").write_text(
        json.dumps({"members": [{"smiles": PEAK, "score": -9.42}]}),
        encoding="utf-8",
    )

    elites = [EliteMolecule(seed_id="e1", smiles=PEAK, dock=-9.42)]
    workers = [
        WorkerPacket(
            worker_id=f"w{i}",
            seed_id="e1",
            smiles=PEAK,
            mode="local",
            instruction="x",
            n_propose=2,
            sim_to_parent=(0.4, 0.7),
        )
        for i in range(4)
    ]
    req = PlannerRequest(
        round_id="r3",
        round_index=3,
        budgets=Budgets(
            max_propose=50, max_dock_k=50, max_rounds=100, rounds_remaining=99
        ),
        human_objective=HumanObjective(target="F2", soft_threshold=-12.5),
        elite_pool=elites,
        n_workers=4,
        n_per_worker=2,
        mcts_enabled=True,
    )
    resp = PlannerResponse(
        round_id="r3",
        stop=False,
        workers=workers,
        round_spec=RoundSpec(
            n_propose=8,
            mix=ModeCounts(local=4, diverse=0, explore=0),
            dock_k=8,
            novelty=NoveltyPolicy(),
        ),
        meta={
            "strategy_decision": {
                "tool_budgets": [
                    {"name": "enum_edits", "n": 20, "enabled": True, "args": {}},
                    {
                        "name": "scaffold_hop_retrieve",
                        "n": 4,
                        "enabled": True,
                        "args": {},
                    },
                    {"name": "rxn_explore", "n": 4, "enabled": True, "args": {}},
                    {"name": "selfies_mutate", "n": 4, "enabled": True, "args": {}},
                ]
            }
        },
    )
    out = apply_mcts_policy(
        req,
        resp,
        enabled=True,
        run_dir=tmp_path,
        settings={
            "mcts_enabled": True,
            "mcts_macro_enabled": True,
            "mcts_escape_rsi": 3,
            "mcts_reseed_rsi": 6,
            "champion_deplete_force_escape": True,
            "champion_deplete_escape_rsi": 2,
            "rounds_since_improvement": 5,
            "rounds_since_parent_improvement": 5,
            "run_best": -9.42,
            "soft_threshold": -12.5,
        },
    )
    mcts = (out.meta or {}).get("mcts") or {}
    assert mcts.get("policy") in {POLICY_ESCAPE, POLICY_RESEED}
    champ = mcts.get("champion_sar") or {}
    assert champ.get("depleted") is True
    assert champ.get("forced_escape") is True
