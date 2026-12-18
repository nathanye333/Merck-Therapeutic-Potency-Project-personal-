"""Pareto + RSI-decay tool parent gate prioritizes newer lineages + sticky hits."""

from strategy_planner.tool_executor import (
    _decayed_minimize_score,
    _parents_pareto_rsi_gate,
    _select_tool_parents,
)


def test_decayed_score_worsens_stale_lineages():
    # Minimize: higher is worse. Weight 1 → unchanged; weight 0 → +penalty.
    assert _decayed_minimize_score(-10.0, 1.0, stale_penalty=2.0) == -10.0
    assert _decayed_minimize_score(-10.0, 0.0, stale_penalty=2.0) == -8.0
    assert _decayed_minimize_score(-10.0, 0.5, stale_penalty=2.0) == -9.0


def test_pareto_rsi_prefers_newer_over_stale_equal_qed(monkeypatch):
    monkeypatch.setattr(
        "strategy_planner.tool_executor._murcko_of",
        lambda smi: smi,
    )
    monkeypatch.setattr(
        "strategy_planner.tool_executor._qed_of_smiles",
        lambda smi: 0.80,
    )
    parents = ["NEW", "OLD"]
    scores = {"NEW": -9.5, "OLD": -9.7}  # OLD slightly better raw f
    settings = {
        "tool_parent_gate": "pareto_rsi",
        "lineage_rsi_half_life": 5.0,
        "lineage_rsi_hard_patience": 12,
        "lineage_dock_half_life": 24.0,
        "lineage_dock_hard_cap": 64,
        "tool_parent_stale_penalty": 2.0,
        "tool_parent_pareto_max": 4,
        "tool_parent_qed_floor": 0.5,
    }
    # OLD is stagnant (RSI past half-life); NEW is fresh + under-sampled.
    murcko_stats = {
        "NEW": {"rsi": 0, "n_effort": 2},
        "OLD": {"rsi": 10, "n_effort": 2},
    }
    kept = _parents_pareto_rsi_gate(
        parents,
        settings,
        scores=scores,
        murcko_stats=murcko_stats,
        sticky=[],
    )
    assert "NEW" in kept
    assert kept[0] == "NEW" or "NEW" in kept[:2]


def test_pareto_effort_penalizes_oversprayed_fresh_island(monkeypatch):
    monkeypatch.setattr(
        "strategy_planner.tool_executor._murcko_of",
        lambda smi: smi,
    )
    monkeypatch.setattr(
        "strategy_planner.tool_executor._qed_of_smiles",
        lambda smi: 0.80,
    )
    parents = ["SPRAYED", "SPARSE"]
    scores = {"SPRAYED": -9.8, "SPARSE": -9.5}
    settings = {
        "lineage_rsi_half_life": 5.0,
        "lineage_rsi_hard_patience": 12,
        "lineage_dock_half_life": 24.0,
        "lineage_dock_hard_cap": 64,
        "tool_parent_stale_penalty": 2.0,
        "tool_parent_pareto_max": 4,
        "tool_parent_qed_floor": 0.5,
    }
    # Both RSI=0, but SPRAYED already ate a half-life of docks.
    murcko_stats = {
        "SPRAYED": {"rsi": 0, "n_effort": 24},
        "SPARSE": {"rsi": 0, "n_effort": 2},
    }
    kept = _parents_pareto_rsi_gate(
        parents,
        settings,
        scores=scores,
        murcko_stats=murcko_stats,
        sticky=[],
    )
    assert "SPARSE" in kept
    assert kept[0] == "SPARSE" or kept.index("SPARSE") <= kept.index("SPRAYED")


def test_sticky_near_hits_forced_even_if_off_front(monkeypatch):
    monkeypatch.setattr(
        "strategy_planner.tool_executor._murcko_of",
        lambda smi: smi,
    )
    monkeypatch.setattr(
        "strategy_planner.tool_executor._qed_of_smiles",
        lambda smi: 0.80,
    )
    parents = ["LEADER", "NEAR"]
    scores = {"LEADER": -11.0, "NEAR": -8.0}
    settings = {
        "lineage_rsi_half_life": 5.0,
        "lineage_rsi_hard_patience": 12,
        "tool_parent_stale_penalty": 2.0,
        "tool_parent_pareto_max": 2,
        "tool_parent_qed_floor": 0.5,
    }
    kept = _parents_pareto_rsi_gate(
        parents,
        settings,
        scores=scores,
        murcko_rsi={"LEADER": 0, "NEAR": 0},
        sticky=["NEAR"],
    )
    assert kept[0] == "NEAR"
    assert "LEADER" in kept


def test_select_dispatches_pareto_when_gate_set(monkeypatch):
    monkeypatch.setattr(
        "strategy_planner.tool_executor._murcko_of",
        lambda smi: smi,
    )
    monkeypatch.setattr(
        "strategy_planner.tool_executor._qed_of_smiles",
        lambda smi: 0.7,
    )
    settings = {"tool_parent_gate": "pareto_rsi", "tool_parent_pareto_max": 3}
    kept = _select_tool_parents(
        ["A"],
        settings,
        scores={"A": -9.0},
        murcko_rsi={"A": 0},
        sticky=["A"],
    )
    assert kept == ["A"]
    assert "_tool_parent_pareto_rsi_status" in settings
