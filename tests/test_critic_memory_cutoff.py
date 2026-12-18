
import json

from experiment_memory.trend_critic_packet import (
    build_trend_critic_packet,
)


def test_critic_excludes_future_edit_outcomes(tmp_path):
    outcomes = [
        {
            "round_id": rid,
            "slice": "local_same_murcko_high_sim",
            "parent_improvement": delta,
            "improved": delta < 0,
            "explore_hit": False,
        }
        for rid, delta in [(1, -0.5), (3, -0.2), (5, -1.0)]
    ]

    (tmp_path / "edit_outcomes.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in outcomes),
        encoding="utf-8",
    )

    # This cache was produced after Round 5.
    (tmp_path / "edit_trends.json").write_text(
        json.dumps({
            "before_round": 6,
            "rounds_included": [1, 3, 5],
            "n_outcomes": 3,
            "slices": {},
        }),
        encoding="utf-8",
    )

    # Replay the Critic immediately after Round 3.
    packet = build_trend_critic_packet(tmp_path, round_id=3)
    trends = packet["edit_trends"]

    assert trends["before_round"] == 4
    assert trends["rounds_included"] == [1, 3]
    assert trends["n_outcomes"] == 2


def test_critic_excludes_future_closed_interventions(tmp_path):
    interventions = [
        {
            "status": "closed",
            "opened_round": 1,
            "closed_round": 2,
            "source": "planner",
            "outcome": "improved",
        },
        {
            "status": "closed",
            "opened_round": 2,
            "closed_round": 5,
            "source": "planner",
            "outcome": "worse",
        },
    ]

    (tmp_path / "intervention_outcomes.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in interventions),
        encoding="utf-8",
    )

    packet = build_trend_critic_packet(tmp_path, round_id=3)
    visible_interventions = packet["intervention_outcomes"]

    assert len(visible_interventions) == 1
    assert visible_interventions[0]["closed_round"] == 2
    assert visible_interventions[0]["outcome"] == "improved"
