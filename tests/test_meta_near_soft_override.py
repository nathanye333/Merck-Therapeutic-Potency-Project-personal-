"""Near soft-threshold stop→restart override for f2_qed_pen."""

from meta_harness.propose import maybe_override_near_soft_stop


def test_override_stop_when_soft_not_met():
    parsed = maybe_override_near_soft_stop(
        {"decision": "stop", "rationale": "plateau", "auto_patch": {}},
        champion_config={
            "optimization_metric": {"kind": "f2_qed_pen"},
            "planner": {"soft_threshold": -11.5},
        },
        campaign_score={"best_dock": -10.09},
        mode="rsi_interrupt",
    )
    assert parsed["decision"] == "restart"
    assert parsed.get("stop_override") == "soft_not_met"
    assert parsed["auto_patch"]["planner"]["max_locals_on_leader_scaffold"] == 8
    assert parsed["auto_patch"]["selection"]["mode_allocation"]["local"] == 0.85


def test_override_end_of_campaign_when_soft_not_met():
    parsed = maybe_override_near_soft_stop(
        {"decision": "stop", "rationale": "exhausted", "auto_patch": {}},
        champion_config={
            "optimization_metric": {"kind": "f2_qed_pen"},
            "planner": {"soft_threshold": -11.5},
        },
        campaign_score={"best_dock": -10.09},
        mode="end_of_campaign",
    )
    assert parsed["decision"] == "restart"
    assert parsed.get("stop_override") == "soft_not_met"


def test_legacy_gap_max_0_05_still_near_miss_only():
    parsed = maybe_override_near_soft_stop(
        {"decision": "stop", "rationale": "plateau", "auto_patch": {}},
        champion_config={
            "optimization_metric": {"kind": "f2_qed_pen"},
            "planner": {"soft_threshold": -9.5},
        },
        campaign_score={"best_dock": -8.9},
        mode="rsi_interrupt",
        gap_max=0.05,
    )
    assert parsed["decision"] == "stop"
    assert "stop_override" not in parsed


def test_no_override_when_already_beat_soft():
    parsed = maybe_override_near_soft_stop(
        {"decision": "stop", "rationale": "done", "auto_patch": {}},
        champion_config={
            "optimization_metric": {"kind": "f2_qed_pen"},
            "planner": {"soft_threshold": -9.5},
        },
        campaign_score={"best_dock": -9.6},
        mode="rsi_interrupt",
    )
    assert parsed["decision"] == "stop"
