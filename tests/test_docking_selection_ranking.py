"""Docking ranking and the elite archive: direction, ties, niche/scaffold rules, promotions."""
import json
import math
import random

from rdkit import DataStructs
import pytest

from docking_selection.fingerprints import Fingerprinter
from docking_selection.ranking import (
    DockedRecord, EliteConfig, archive_changes, archive_transition, build_elite_archive, rank_records)

FP = Fingerprinter()

# Real drug-like molecules. The A_* series are para-substituted benzanilides: close analogs with
# Morgan Tanimoto around 0.7 (asserted below, so a fingerprint change fails loudly).
A = "COc1ccc(cc1)C(=O)Nc1ccc(Cl)cc1"
A_F = "COc1ccc(cc1)C(=O)Nc1ccc(F)cc1"
A_ME = "COc1ccc(cc1)C(=O)Nc1ccc(C)cc1"
A_BR = "COc1ccc(cc1)C(=O)Nc1ccc(Br)cc1"
SULFONAMIDE = "Cc1ccc(cc1)S(=O)(=O)Nc1ccccc1"
INDOLE_ACID = "OC(=O)CCc1c[nH]c2ccccc12"
CAFFEINE = "Cn1cnc2c1c(=O)n(C)c(=O)n2C"
PHENANTHRENE = "c1ccc2c(c1)ccc1ccccc12"
SULFONYL_LACTAM = "O=C1CCCN1c1ccc(cc1)S(N)(=O)=O"
ACYCLIC_ACID = "CCCCCC(=O)O"
ACYCLIC_AMINE = "CCCCCCN"


def sim(a, b):
    return DataStructs.BulkTanimotoSimilarity(FP.fingerprint(a), [FP.fingerprint(b)])[0]


def rec(cid, smiles, score, round_id=1, *, mode="local", direction="minimize", endpoint="F2_docking_score",
        units="kcal/mol", **extra):
    return DockedRecord(candidate_id=cid, smiles=smiles, score=score, endpoint=endpoint, units=units,
                        direction=direction, round_id=round_id, mode=mode, **extra)


def ids(archive):
    return [m["candidate_id"] for m in archive["members"]]


def test_fixture_similarities_are_as_assumed():
    assert sim(A, A_F) > 0.70 and sim(A, A_ME) > 0.70 and sim(A, A_BR) > 0.70
    for other in (SULFONAMIDE, INDOLE_ACID, CAFFEINE, PHENANTHRENE, SULFONYL_LACTAM):
        assert sim(A, other) < 0.30
    assert FP.scaffold(A, generic=True) == FP.scaffold(A_F, generic=True) != FP.scaffold(SULFONAMIDE, generic=True)


def test_record_validation_rejects_bad_fields():
    good = dict(candidate_id="m1", smiles=A, score=-9.0, endpoint="e", units="u", direction="minimize", round_id=1)
    DockedRecord(**good)
    bad_values = [("score", math.nan), ("score", math.inf), ("score", True), ("score", "x"), ("direction", "up"),
                  ("candidate_id", ""), ("smiles", "  "), ("endpoint", ""), ("units", None), ("round_id", -1),
                  ("round_id", True), ("round_id", 1.0), ("mode", "random"), ("seed_id", 3), ("parent_id", 3),
                  ("predicted_score", math.nan), ("predicted_endpoint", 5), ("predicted_direction", "sideways")]
    for field, value in bad_values:
        with pytest.raises(ValueError):
            DockedRecord(**{**good, field: value})


def test_record_to_dict_is_complete_and_json_safe():
    record = rec("m1", A, -9, 2, mode="diverse", seed_id="S", parent_id="P", predicted_score=-8.5,
                 predicted_endpoint="F2_docking_score", predicted_units="kcal/mol", predicted_direction="minimize")
    data = record.to_dict()
    assert data["score"] == -9.0 and isinstance(data["score"], float)
    assert data["mode"] == "diverse" and data["seed_id"] == "S" and data["predicted_score"] == -8.5
    assert json.loads(json.dumps(data, allow_nan=False)) == data
    assert rec("m2", A, -1.0).to_dict()["predicted_score"] is None


def test_rank_minimize_best_is_most_negative():
    ranked = rank_records([rec("a", A, -9.0), rec("b", A_F, -10.5), rec("c", SULFONAMIDE, -8.0)])
    assert [r["candidate_id"] for r in ranked] == ["b", "a", "c"]
    assert [r["rank"] for r in ranked] == [1, 2, 3]
    assert [r["percentile"] for r in ranked] == [1.0, 0.5, 0.0]


def test_rank_maximize_best_is_largest():
    ranked = rank_records([rec("a", A, 6.0, direction="maximize", units="pIC50"),
                           rec("b", A_F, 8.5, direction="maximize", units="pIC50"),
                           rec("c", SULFONAMIDE, 7.0, direction="maximize", units="pIC50")])
    assert [r["candidate_id"] for r in ranked] == ["b", "c", "a"]
    assert [r["percentile"] for r in ranked] == [1.0, 0.5, 0.0]


def test_rank_ties_break_by_candidate_id_and_share_a_percentile():
    ranked = rank_records([rec("c", A, -8.0), rec("b", A_F, -9.0), rec("a", SULFONAMIDE, -9.0), rec("d", CAFFEINE, -10.0)])
    assert [r["candidate_id"] for r in ranked] == ["d", "a", "b", "c"]
    assert [r["rank"] for r in ranked] == [1, 2, 3, 4]
    # Goodness 10, 9, 9, 8: the tied pair has average position 1.5 of 3 -> 0.5.
    assert [r["percentile"] for r in ranked] == [1.0, 0.5, 0.5, 0.0]


def test_rank_single_empty_and_input_order_independence():
    assert rank_records([]) == []
    assert rank_records([rec("a", A, -9.0)])[0]["percentile"] == 1.0
    records = [rec(f"m{i}", A, -9.0 - (i % 3)) for i in range(9)]
    shuffled = records[:]
    random.Random(7).shuffle(shuffled)
    assert rank_records(records) == rank_records(shuffled)


def test_rank_rejects_mixed_endpoints_duplicates_and_non_records():
    base = rec("a", A, -9.0)
    for other in (rec("b", A_F, -9.0, endpoint="other"), rec("b", A_F, -9.0, units="pIC50"),
                  rec("b", A_F, -9.0, direction="maximize")):
        with pytest.raises(ValueError, match="different docking endpoints"):
            rank_records([base, other])
    with pytest.raises(ValueError, match="Duplicate candidate_id"):
        rank_records([base, rec("a", A_F, -8.0)])
    with pytest.raises(ValueError, match="DockedRecord"):
        rank_records([base, {"candidate_id": "x"}])


def test_elite_config_defaults_validation_and_to_dict():
    assert EliteConfig().to_dict() == {"max_size": 10, "niche_similarity": 0.70, "max_per_scaffold": None,
                                       "score_threshold": None}
    assert EliteConfig(max_size=3, niche_similarity=1, max_per_scaffold=2, score_threshold=-9).to_dict() == {
        "max_size": 3, "niche_similarity": 1.0, "max_per_scaffold": 2, "score_threshold": -9.0}
    for bad in [{"max_size": 0}, {"max_size": True}, {"max_size": 2.0}, {"niche_similarity": 0.0},
                {"niche_similarity": 1.01}, {"niche_similarity": math.nan}, {"niche_similarity": True},
                {"max_per_scaffold": 0}, {"max_per_scaffold": True}, {"max_per_scaffold": 1.5},
                {"score_threshold": math.inf}, {"score_threshold": "x"}]:
        with pytest.raises(ValueError):
            EliteConfig(**bad)


def test_elite_config_says_whether_an_absolute_bar_was_declared():
    # Without a bar the archive is the diverse top-N so far, so "elite" carries little information; a bar of 0.0
    # is still a declared bar (the check is for None, not for falsiness).
    assert EliteConfig().threshold_declared is False and EliteConfig(max_size=3).threshold_declared is False
    assert EliteConfig(score_threshold=-9.0).threshold_declared is True
    assert EliteConfig(score_threshold=0).threshold_declared is True
    assert "threshold_declared" not in EliteConfig().to_dict()  # the archive's stored config is unchanged


DISTINCT = [(A, -10.0), (SULFONAMIDE, -9.5), (INDOLE_ACID, -9.0), (CAFFEINE, -8.5), (PHENANTHRENE, -8.0),
            (SULFONYL_LACTAM, -7.5)]


def distinct_records(round_id=1):
    return [rec(f"m{i}", smiles, score, round_id) for i, (smiles, score) in enumerate(DISTINCT)]


def test_archive_without_niche_rule_is_plain_top_n():
    archive = build_elite_archive(distinct_records(), EliteConfig(max_size=3, niche_similarity=1.0), FP)
    assert ids(archive) == ["m0", "m1", "m2"]
    assert [m["rank"] for m in archive["members"]] == [1, 2, 3]
    assert [m["admitted_round"] for m in archive["members"]] == [1, 1, 1]
    assert archive["members"][0]["smiles"] == A and archive["members"][0]["score"] == -10.0
    assert archive["rejected"] == [] and archive["n_not_considered"] == 3
    assert archive["up_to_round"] is None and archive["config"]["max_size"] == 3


def test_archive_niche_one_equals_plain_top_n_even_with_near_duplicates():
    records = [rec("m0", A, -10.0), rec("m1", A, -9.9), rec("m2", A_F, -9.8), rec("m3", SULFONAMIDE, -9.0)]
    archive = build_elite_archive(records, EliteConfig(max_size=3, niche_similarity=1.0), FP)
    assert ids(archive) == ["m0", "m1", "m2"]  # identical molecules are not dominated when the rule is off


def test_archive_niche_rule_skips_close_analogs_of_a_better_elite():
    records = [rec("a", A, -10.0), rec("a_f", A_F, -9.9), rec("a_me", A_ME, -9.8), rec("e", SULFONAMIDE, -9.0)]
    archive = build_elite_archive(records, EliteConfig(max_size=3), FP)
    assert ids(archive) == ["a", "e"]
    assert archive["rejected"] == [
        {"candidate_id": "a_f", "reason": f"dominated_by:a@{sim(A, A_F):.2f}"},
        {"candidate_id": "a_me", "reason": f"dominated_by:a@{sim(A, A_ME):.2f}"}]
    assert archive["rejected"][0]["reason"] == "dominated_by:a@0.71"
    assert archive["n_not_considered"] == 0


def test_archive_niche_boundary_equal_similarity_is_not_dominated():
    boundary = sim(A, A_F)
    records = [rec("a", A, -10.0), rec("a_f", A_F, -9.0)]
    at_boundary = build_elite_archive(records, EliteConfig(niche_similarity=boundary), FP)
    assert ids(at_boundary) == ["a", "a_f"]
    just_below = build_elite_archive(records, EliteConfig(niche_similarity=boundary - 1e-9), FP)
    assert ids(just_below) == ["a"]


def test_archive_dominator_is_the_most_similar_admitted_elite():
    records = [rec("far", SULFONAMIDE, -10.0), rec("near", A, -9.5), rec("kid", A_F, -9.0)]
    archive = build_elite_archive(records, EliteConfig(), FP)
    assert ids(archive) == ["far", "near"]
    assert archive["rejected"][0]["reason"].startswith("dominated_by:near@")


def test_archive_dominator_ties_go_to_the_better_elite():
    tie = sim(A_F, A_ME)
    assert sim(A_BR, A_ME) == tie and sim(A_F, A_BR) < 0.72 < tie  # the kid is equally close to both elites
    records = [rec("first", A_F, -10.0), rec("second", A_BR, -9.9), rec("kid", A_ME, -9.0)]
    archive = build_elite_archive(records, EliteConfig(niche_similarity=0.72), FP)
    assert ids(archive) == ["first", "second"]
    assert archive["rejected"] == [{"candidate_id": "kid", "reason": f"dominated_by:first@{tie:.2f}"}]


def test_archive_score_threshold_minimize_is_inclusive():
    records = [rec("a", A, -10.0), rec("b", SULFONAMIDE, -9.0), rec("c", INDOLE_ACID, -8.5)]
    archive = build_elite_archive(records, EliteConfig(score_threshold=-9.0), FP)
    assert ids(archive) == ["a", "b"]
    assert archive["rejected"] == [{"candidate_id": "c", "reason": "below_threshold"}]
    assert ids(build_elite_archive(records, EliteConfig(score_threshold=-10.5), FP)) == []


def test_archive_score_threshold_maximize():
    records = [rec(c, s, v, direction="maximize", units="pIC50")
               for c, s, v in (("a", A, 8.0), ("b", SULFONAMIDE, 7.0), ("c", INDOLE_ACID, 6.9))]
    archive = build_elite_archive(records, EliteConfig(score_threshold=7.0), FP)
    assert ids(archive) == ["a", "b"]
    assert archive["rejected"] == [{"candidate_id": "c", "reason": "below_threshold"}]


def test_archive_scaffold_cap_limits_a_series_and_exempts_acyclic():
    generic = FP.scaffold(A, generic=True)
    records = [rec("a", A, -10.0), rec("a_f", A_F, -9.9), rec("e", SULFONAMIDE, -9.8), rec("a_me", A_ME, -9.7)]
    capped = build_elite_archive(records, EliteConfig(niche_similarity=1.0, max_per_scaffold=1), FP)
    assert ids(capped) == ["a", "e"]
    assert capped["rejected"] == [{"candidate_id": "a_f", "reason": f"scaffold_cap:{generic}"},
                                  {"candidate_id": "a_me", "reason": f"scaffold_cap:{generic}"}]
    two = build_elite_archive(records, EliteConfig(niche_similarity=1.0, max_per_scaffold=2), FP)
    assert ids(two) == ["a", "a_f", "e"]
    acyclic = [rec("x", ACYCLIC_ACID, -9.0), rec("y", ACYCLIC_AMINE, -8.0)]
    assert ids(build_elite_archive(acyclic, EliteConfig(niche_similarity=1.0, max_per_scaffold=1), FP)) == ["x", "y"]


def test_archive_replay_stops_when_full_and_counts_the_rest():
    records = [rec("a", A, -10.0), rec("a_f", A_F, -9.9), rec("e", SULFONAMIDE, -9.8), rec("c", CAFFEINE, -9.7),
               rec("p", PHENANTHRENE, -9.6), rec("i", INDOLE_ACID, -9.5), rec("l", SULFONYL_LACTAM, -9.4)]
    archive = build_elite_archive(records, EliteConfig(max_size=3), FP)
    assert ids(archive) == ["a", "e", "c"]
    # Only the record examined before the archive filled is listed; the other three are just counted.
    assert [r["candidate_id"] for r in archive["rejected"]] == ["a_f"]
    assert archive["n_not_considered"] == 3


def test_archive_up_to_round_ignores_later_rounds():
    records = [rec("a", A, -9.0, 1), rec("b", SULFONAMIDE, -9.5, 2), rec("c", INDOLE_ACID, -10.0, 3)]
    assert ids(build_elite_archive(records, EliteConfig(), FP, up_to_round=1)) == ["a"]
    assert ids(build_elite_archive(records, EliteConfig(), FP, up_to_round=2)) == ["b", "a"]
    assert ids(build_elite_archive(records, EliteConfig(), FP, up_to_round=3)) == ["c", "b", "a"]
    assert ids(build_elite_archive(records, EliteConfig(), FP)) == ["c", "b", "a"]
    empty = build_elite_archive(records, EliteConfig(), FP, up_to_round=0)
    assert empty["members"] == [] and empty["n_not_considered"] == 0 and empty["up_to_round"] == 0
    members = build_elite_archive(records, EliteConfig(), FP, up_to_round=2)["members"]
    assert [(m["candidate_id"], m["admitted_round"]) for m in members] == [("b", 2), ("a", 1)]


def test_archive_is_independent_of_input_order_and_repeatable():
    records = distinct_records() + [rec("dup", A_F, -9.7, 2), rec("tie", INDOLE_ACID, -9.0, 2)]
    expected = build_elite_archive(records, EliteConfig(max_size=4), FP)
    for seed in range(5):
        shuffled = records[:]
        random.Random(seed).shuffle(shuffled)
        assert build_elite_archive(shuffled, EliteConfig(max_size=4), FP) == expected
    assert expected == build_elite_archive(records, EliteConfig(max_size=4), FP)


def test_archive_maximize_direction():
    records = [rec("a", A, 5.0, direction="maximize", units="pIC50"),
               rec("b", SULFONAMIDE, 9.0, direction="maximize", units="pIC50"),
               rec("c", INDOLE_ACID, 7.0, direction="maximize", units="pIC50")]
    assert ids(build_elite_archive(records, EliteConfig(max_size=2), FP)) == ["b", "c"]


def test_archive_validation_errors():
    records = distinct_records()
    with pytest.raises(ValueError):
        build_elite_archive(records, {"max_size": 3}, FP)
    for bad in (True, 1.5, "1"):
        with pytest.raises(ValueError):
            build_elite_archive(records, EliteConfig(), FP, up_to_round=bad)
    mixed = records + [rec("z", A_F, 7.0, direction="maximize", units="pIC50")]
    with pytest.raises(ValueError, match="different docking endpoints"):
        build_elite_archive(mixed, EliteConfig(), FP)
    with pytest.raises(ValueError):
        build_elite_archive([rec("u", "not_a_smiles_at_all", -9.0)], EliteConfig(), FP)


def test_archive_output_is_json_safe():
    archive = build_elite_archive(distinct_records(), EliteConfig(max_size=3), FP)
    assert json.loads(json.dumps(archive, allow_nan=False)) == archive


def test_changes_first_round_promotes_everything_and_demotes_nothing():
    changes = archive_changes(distinct_records()[:3], EliteConfig(max_size=5), FP, 1)
    assert changes["before"] == [] and changes["after"] == ["m0", "m1", "m2"]
    assert [p["candidate_id"] for p in changes["promoted"]] == ["m0", "m1", "m2"]
    assert [p["rank_after"] for p in changes["promoted"]] == [1, 2, 3]
    assert changes["demoted"] == [] and changes["unchanged"] == []
    assert all(p["replaced"] == [] for p in changes["promoted"])


def test_changes_diverse_molecule_displaces_worst_elite_when_archive_is_full():
    records = [rec("a", A, -10.0, 1), rec("e", SULFONAMIDE, -9.0, 1), rec("c", CAFFEINE, -8.0, 1),
               rec("d", INDOLE_ACID, -9.5, 2, mode="diverse", seed_id="S2")]
    changes = archive_changes(records, EliteConfig(max_size=3), FP, 2)
    assert changes["before"] == ["a", "e", "c"] and changes["after"] == ["a", "d", "e"]
    assert changes["promoted"] == [{
        "candidate_id": "d", "smiles": INDOLE_ACID, "score": -9.5, "mode": "diverse", "seed_id": "S2",
        "parent_id": None, "rank_after": 2, "replaced": ["c"], "cross_mode": True, "origin": "diverse",
        "admitted_round": 2, "resurrected": False}]
    assert changes["demoted"] == [{"candidate_id": "c", "reason": "archive_full"}]
    # "e" moved from rank 2 to rank 3 but is still a member, so it is unchanged.
    assert changes["unchanged"] == ["a", "e"]


def test_changes_better_close_analog_displaces_its_parent_from_the_niche():
    records = [rec("a", A, -10.0, 1), rec("e", SULFONAMIDE, -9.0, 1),
               rec("a_f", A_F, -10.5, 2, mode="local", parent_id="a", seed_id="a")]
    changes = archive_changes(records, EliteConfig(max_size=5), FP, 2)
    assert changes["after"] == ["a_f", "e"]
    assert changes["demoted"] == [{"candidate_id": "a", "reason": "displaced"}]
    (promoted,) = changes["promoted"]
    assert promoted["candidate_id"] == "a_f" and promoted["replaced"] == ["a"]
    assert promoted["cross_mode"] is False and promoted["origin"] == "local" and promoted["parent_id"] == "a"
    assert changes["unchanged"] == ["e"]


def test_changes_scaffold_cap_demotion_is_dominated_and_credited_to_the_series_entry():
    records = [rec("a", A, -10.0, 1), rec("e", SULFONAMIDE, -9.0, 1), rec("a_f", A_F, -10.5, 2)]
    changes = archive_changes(records, EliteConfig(niche_similarity=1.0, max_per_scaffold=1), FP, 2)
    assert changes["after"] == ["a_f", "e"]
    assert changes["demoted"] == [{"candidate_id": "a", "reason": "dominated"}]
    assert changes["promoted"][0]["replaced"] == ["a"]


def test_changes_record_that_does_not_qualify_changes_nothing():
    records = [rec("a", A, -10.0, 1), rec("e", SULFONAMIDE, -9.0, 1), rec("w", INDOLE_ACID, -5.0, 2),
               rec("a_f", A_F, -9.9, 2)]  # one worse than the cutoff, one dominated by an elite
    changes = archive_changes(records, EliteConfig(max_size=2), FP, 2)
    assert changes["promoted"] == [] and changes["demoted"] == []
    assert changes["unchanged"] == ["a", "e"] == changes["before"] == changes["after"]


def test_changes_two_promotions_each_credited_with_one_size_limit_demotion():
    records = [rec("a", A, -10.0, 1), rec("b", SULFONAMIDE, -9.0, 1), rec("c", CAFFEINE, -8.0, 1),
               rec("p1", INDOLE_ACID, -11.0, 2, mode="explore"), rec("p2", PHENANTHRENE, -9.5, 2, mode="diverse")]
    changes = archive_changes(records, EliteConfig(max_size=3), FP, 2)
    assert changes["after"] == ["p1", "a", "p2"]
    assert [p["candidate_id"] for p in changes["promoted"]] == ["p1", "p2"]
    assert changes["demoted"] == [{"candidate_id": "b", "reason": "archive_full"},
                                  {"candidate_id": "c", "reason": "archive_full"}]
    credited = {p["candidate_id"]: p["replaced"] for p in changes["promoted"]}
    # Worst demoted ("c") is paired with the worst promoted entry ("p2"); "b" then goes to "p1".
    assert credited == {"p1": ["b"], "p2": ["c"]}
    assert all(p["cross_mode"] for p in changes["promoted"])
    assert {p["candidate_id"]: p["origin"] for p in changes["promoted"]} == {"p1": "explore", "p2": "diverse"}


def test_changes_unknown_origin_is_not_a_cross_mode_promotion():
    records = [rec("a", A, -10.0, 1), rec("u", INDOLE_ACID, -11.0, 2, mode="unknown")]
    (promoted,) = archive_changes(records, EliteConfig(), FP, 2)["promoted"]
    assert promoted["candidate_id"] == "u" and promoted["origin"] == "unknown" and promoted["cross_mode"] is False


def test_changes_are_deterministic_json_safe_and_validate_round():
    records = distinct_records(1) + [rec("n1", A_F, -10.6, 2), rec("n2", INDOLE_ACID, -11.0, 2, mode="explore")]
    first = archive_changes(records, EliteConfig(max_size=4), FP, 2)
    shuffled = records[:]
    random.Random(3).shuffle(shuffled)
    assert archive_changes(shuffled, EliteConfig(max_size=4), FP, 2) == first
    assert json.loads(json.dumps(first, allow_nan=False)) == first
    for bad in (True, 1.0, None):
        with pytest.raises(ValueError):
            archive_changes(records, EliteConfig(), FP, bad)


def test_transition_matches_changes_and_returns_both_archives():
    records = distinct_records(1) + [rec("n1", A_F, -10.6, 2)]
    changes, before, after = archive_transition(records, EliteConfig(max_size=4), FP, 2)
    assert changes == archive_changes(records, EliteConfig(max_size=4), FP, 2)
    assert before == build_elite_archive(records, EliteConfig(max_size=4), FP, up_to_round=1)
    assert after == build_elite_archive(records, EliteConfig(max_size=4), FP, up_to_round=2)


def test_changes_two_promotions_in_one_series_credit_only_the_best_one():
    generic = FP.scaffold(A, generic=True)
    assert all(FP.scaffold(s, generic=True) == generic for s in (A_F, A_ME, A_BR))
    records = [rec("a1", A, -10.0, 1), rec("e", SULFONAMIDE, -9.5, 1), rec("a2", A_ME, -9.0, 1),
               rec("p1", A_F, -10.6, 2), rec("p2", A_BR, -10.3, 2)]
    changes = archive_changes(records, EliteConfig(niche_similarity=1.0, max_per_scaffold=2), FP, 2)
    assert changes["before"] == ["a1", "e", "a2"] and changes["after"] == ["p1", "p2", "e"]
    assert [p["candidate_id"] for p in changes["promoted"]] == ["p1", "p2"]
    assert changes["demoted"] == [{"candidate_id": "a1", "reason": "dominated"},
                                  {"candidate_id": "a2", "reason": "dominated"}]
    credited = {p["candidate_id"]: p["replaced"] for p in changes["promoted"]}
    # Both capped-out members belong to the series of both promotions; the best promotion gets the credit,
    # once each, in the order the members held in the before-archive.
    assert credited == {"p1": ["a1", "a2"], "p2": []}
    assert changes["unchanged"] == ["e"]


def test_changes_one_promotion_displacing_two_niche_mates_lists_them_in_before_order():
    boundary = 0.72
    assert sim(A_F, A_BR) < boundary < sim(A_F, A_ME) and sim(A_BR, A_ME) > boundary
    records = [rec("far", SULFONAMIDE, -9.0, 1), rec("y", A_BR, -9.9, 1), rec("x", A_F, -10.0, 1),
               rec("p", A_ME, -11.0, 2)]
    changes = archive_changes(records, EliteConfig(niche_similarity=boundary), FP, 2)
    assert changes["before"] == ["x", "y", "far"]  # both analogs coexist in the archive before p arrives
    assert changes["after"] == ["p", "far"]
    assert changes["demoted"] == [{"candidate_id": "x", "reason": "displaced"},
                                  {"candidate_id": "y", "reason": "displaced"}]
    (promoted,) = changes["promoted"]
    assert promoted["candidate_id"] == "p" and promoted["replaced"] == ["x", "y"]
    assert changes["unchanged"] == ["far"]


def test_a_record_from_an_earlier_round_can_reenter_and_is_marked_resurrected():
    # X (round 1) was dominated by its better niche-mate Y. In round 2, Z beats Y and takes Y's niche,
    # but Z is too different from X to dominate it, so X re-enters the archive without being new this round.
    x, y, z = "Clc1ccccc1CCN", "Clc1ccccc1CCCN", "Fc1ccccc1CCCN"
    assert sim(x, y) > 0.5 and sim(z, y) > 0.5 and sim(z, x) < 0.5, "fixture similarities changed"
    records = [rec("x", x, -8.0, 1, mode="diverse"), rec("y", y, -9.0, 1), rec("z", z, -9.5, 2, mode="explore")]
    config = EliteConfig(max_size=5, niche_similarity=0.5)
    changes = archive_changes(records, config, FP, 2)
    assert changes["before"] == ["y"] and changes["after"] == ["z", "x"]
    by_id = {p["candidate_id"]: p for p in changes["promoted"]}
    assert (by_id["z"]["resurrected"], by_id["z"]["admitted_round"]) == (False, 2)
    assert (by_id["x"]["resurrected"], by_id["x"]["admitted_round"]) == (True, 1)
    assert by_id["x"]["cross_mode"] is True  # it is a diverse molecule, but it was found in round 1
    assert changes["demoted"] == [{"candidate_id": "y", "reason": "displaced"}]
    assert by_id["z"]["replaced"] == ["y"]
