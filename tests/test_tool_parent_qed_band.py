"""Tool-parent QED band: broaden deliberately instead of fail-open bypass."""

from strategy_planner.tool_executor import _parents_in_qed_band


def test_qed_band_keeps_matching_parents():
    # Caffeine-like / simple aromatics have mid QED; use toluene-ish SMILES.
    parents = ["Cc1ccccc1", "CCO", "c1ccccc1"]
    settings = {"tool_parent_qed_floor": 0.4, "tool_parent_qed_ceil": 0.9}
    kept = _parents_in_qed_band(parents, settings)
    assert kept
    assert "_tool_parent_qed_band_status" not in settings


def test_empty_qed_band_broadens_and_reports():
    parents = ["Cc1ccccc1", "c1ccccc1"]
    # Impossible tight band around 0.99.
    settings = {"tool_parent_qed_floor": 0.99, "tool_parent_qed_ceil": 0.995}
    kept = _parents_in_qed_band(parents, settings)
    status = settings.get("_tool_parent_qed_band_status")
    assert status is not None
    assert status["empty_configured_band"] is True
    assert status["action"] in {"broadened", "drop_ceil", "drop_floor", "unbanded_after_empty"}
    assert kept  # eventually returns parents after deliberate broaden
