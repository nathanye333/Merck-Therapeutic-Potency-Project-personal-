"""Producer/consumer, migration, and actual prompt-boundary regressions (offline)."""
import json

import pytest

from docking_selection.fingerprints import improvement
from experiment_memory.edit_trends import compute_edit_trends, outcomes_from_analysis_ranking
from scripts.rebuild_edit_trends import rebuild


@pytest.mark.parametrize("child,parent,direction,eps,expected", [
    (-12., -11., "minimize", 0., True),
    (-10., -11., "minimize", 0., False),
    (-11., -11., "minimize", 0., False),
    (-11.5, -11., "minimize", .5, False),
    (-12., -11., "minimize", .5, True),
    (12., 11., "maximize", 0., True),
    (10., 11., "maximize", 0., False),
])
def test_actual_producer_to_memory_contract(child, parent, direction, eps, expected):
    rows = outcomes_from_analysis_ranking({"ranking": [{
        "candidate_id": "c", "mode": "local", "score": child,
        "parent_improvement": improvement(child, parent, direction),
    }]}, round_id=1, eps=eps)
    assert rows[0]["improved"] is expected


def test_asymmetric_aggregate_and_exclusive_cutoff():
    rows = outcomes_from_analysis_ranking({"ranking": [
        {"candidate_id": str(i), "mode": "local", "score": score,
         "parent_improvement": improvement(score, -11., "minimize")}
        for i, score in enumerate([-12., -11.5, -10.])
    ]}, round_id=1)
    rows += [{**rows[0], "round_id": 2}]
    trend = compute_edit_trends(rows, before_round=2)
    assert trend["n_outcomes"] == 3
    assert trend["slices"]["local_new_murcko"]["win_rate"] == pytest.approx(2/3)


def test_rebuild_preserves_original_and_recomputes_cutoffs(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    path = source / "edit_outcomes.jsonl"
    raw = ''.join(json.dumps({"round_id": rid, "candidate_id": str(rid),
        "parent_improvement": delta, "improved": delta < 0, "slice": "local"}) + '\n'
        for rid, delta in [(1, -1.), (2, 1.)])
    path.write_text(raw)
    destination = tmp_path / "corrected"
    audit = rebuild(source, destination)
    assert audit["n_changed"] == 2
    assert path.read_text() == raw
    prior = json.loads((destination / "round_001/edit_trends.json").read_text())
    assert prior["rounds_included"] == [1]
    assert prior["slices"]["local"]["win_rate"] == 0
    final = json.loads((destination / "edit_trends.json").read_text())
    assert final["slices"]["local"]["win_rate"] == .5
    with pytest.raises(ValueError, match="destination"):
        rebuild(source, destination)
    # Rebuilding the corrected export is idempotent in content (no duplicate append).
    second = tmp_path / "second"
    assert rebuild(destination, second)["n_changed"] == 0
    assert (second / "edit_outcomes.jsonl").read_bytes() == (destination / "edit_outcomes.jsonl").read_bytes()


def test_rebuild_rejects_duplicate_records(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    line = json.dumps({"round_id": 1, "candidate_id": "c", "parent_improvement": 1.}) + '\n'
    (source / "edit_outcomes.jsonl").write_text(line * 2)
    with pytest.raises(ValueError, match="duplicate"):
        rebuild(source, tmp_path / "output")
    assert not (tmp_path / "output").exists()
