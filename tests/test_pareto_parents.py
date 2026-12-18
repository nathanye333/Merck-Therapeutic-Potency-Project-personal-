"""Pareto near-hit parent pool (raw F2 × QED × scaffold)."""

from strategy_planner.pareto_parents import (
    merge_pareto_into_elites,
    select_pareto_parents,
)
from strategy_planner.schemas import EliteMolecule


def test_pareto_keeps_raw_f2_near_hit_beside_scalar_leader():
    # Scalar leader: milder raw F2, higher QED → better f.
    # Near-hit: deeper raw F2, slightly lower QED → worse f, still useful SAR parent.
    leader = EliteMolecule(
        seed_id="leader",
        smiles="Cc1ccccc1",  # QED will be computed
        dock=-10.35,
        short_label="elite",
    )
    ranking = [
        {
            "candidate_id": "near_hit",
            "smiles": "Cc1cc(F)ccc1",
            "score": -10.30,
            "raw_docking_score": -12.7,
            "qed": 0.76,
        },
        {
            "candidate_id": "leader",
            "smiles": leader.smiles,
            "score": -10.35,
            "raw_docking_score": -11.5,
            "qed": 0.815,
        },
    ]
    pareto = select_pareto_parents(
        [leader],
        ranking=ranking,
        max_parents=4,
        weight=10.0,
    )
    ids = {p.seed_id for p in pareto}
    assert "near_hit" in ids
    assert "leader" in ids


def test_merge_pareto_prepends_missing_only():
    elites = [
        EliteMolecule(seed_id="a", smiles="CCO", dock=-10.0),
    ]
    pareto = [
        EliteMolecule(seed_id="a", smiles="CCO", dock=-10.0),
        EliteMolecule(seed_id="b", smiles="CCN", dock=-9.5),
    ]
    merged = merge_pareto_into_elites(elites, pareto, max_extra=2)
    assert [e.seed_id for e in merged] == ["b", "a"]
