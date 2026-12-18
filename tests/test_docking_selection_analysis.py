"""Per-round analysis and the metrics it is built from, on hand-built run data."""
import csv
import io
import json
import math
import random

from rdkit import DataStructs
import numpy as np
import pytest

from docking_selection import metrics
from docking_selection.analysis import (
    AnalysisConfig, SuccessCriteria, analyze_round, dataset_threshold, elites_view, load_known_scores,
    render_ranking_csv, round_output_dir, summarize_analysis, write_analysis_files)
from docking_selection.bridge import RunData
from docking_selection.fingerprints import Fingerprinter
from docking_selection.ranking import DockedRecord, EliteConfig
from docking_selection.reference_set import ReferenceSet

FP = Fingerprinter()

# Real molecules. A/A_F/A_ME are close benzanilide analogs (Tanimoto about 0.71-0.74); the rest are unrelated.
A = "COc1ccc(cc1)C(=O)Nc1ccc(Cl)cc1"
A_F = "COc1ccc(cc1)C(=O)Nc1ccc(F)cc1"
A_ME = "COc1ccc(cc1)C(=O)Nc1ccc(C)cc1"
SEED_SMILES = "COc1ccc(cc1)C(=O)Nc1ccccc1"
SULFONAMIDE = "Cc1ccc(cc1)S(=O)(=O)Nc1ccccc1"
INDOLE_ACID = "OC(=O)CCc1c[nH]c2ccccc12"
CAFFEINE = "Cn1cnc2c1c(=O)n(C)c(=O)n2C"
PHENANTHRENE = "c1ccc2c(c1)ccc1ccccc12"
SULFONYL_LACTAM = "O=C1CCCN1c1ccc(cc1)S(N)(=O)=O"
ASPIRIN = "CC(=O)Oc1ccccc1C(=O)O"
SALICYLIC = "O=C(O)c1ccccc1O"


def canon(smiles):
    return FP.canonical(smiles)


def sim(a, b):
    return DataStructs.BulkTanimotoSimilarity(FP.fingerprint(a), [FP.fingerprint(b)])[0]


def build_run(entries, *, seeds=(("seedS", SEED_SMILES),), direction="minimize", endpoint="F2_docking_score",
              units="kcal/mol", pred_endpoint=None, pred_units=None, pred_direction=None, statuses=None,
              empty_rounds=(), is_synthetic=False, reports=None, extra_rows=None, summaries=None, configs=None):
    """Compact run builder. Each entry: id, smiles, round, mode, parent, pred, dock (float | 'failed' | None)."""
    pred_endpoint, pred_units = pred_endpoint or endpoint, pred_units or units
    pred_direction = pred_direction or direction
    statuses, reports, extra_rows = statuses or {}, reports or {}, extra_rows or {}
    summaries, configs = summaries or {}, configs or {}
    molecules = {sid: {"candidate_id": sid, "canonical_smiles": canon(s), "role": "seed"} for sid, s in seeds}
    rows, responses, selection, attempts, records = {}, {}, {}, [], []
    for number, entry in enumerate(entries, 1):
        rid, cid, smiles = entry["round"], entry["id"], canon(entry["smiles"])
        mode, parent = entry.get("mode", "local"), entry.get("parent")
        seed = entry.get("seed") or parent or "seedS"
        pred, dock = entry.get("pred"), entry.get("dock")
        attempt = None
        if dock is not None:
            measurement = None if dock == "failed" else {"score": dock, "endpoint": endpoint, "units": units,
                                                         "direction": direction}
            attempt = {"candidate_id": cid, "canonical_smiles": smiles, "round_id": rid,
                       "status": "failed" if dock == "failed" else "completed", "measurement": measurement,
                       "artifacts": {}}
            attempts.append(attempt)
            selection.setdefault(rid, []).append({"candidate_id": cid, "reason": "r"})
            if dock != "failed":
                records.append(DockedRecord(
                    candidate_id=cid, smiles=smiles, score=dock, endpoint=endpoint, units=units, direction=direction,
                    round_id=rid, mode=mode, seed_id=seed, parent_id=parent, predicted_score=pred,
                    predicted_endpoint=None if pred is None else pred_endpoint,
                    predicted_units=None if pred is None else pred_units,
                    predicted_direction=None if pred is None else pred_direction))
        rows.setdefault(rid, []).append({
            "proposal_id": f"proposal_{number:04d}", "proposal": {"smiles": entry["smiles"], "parent_id": parent,
                                                                 "hypothesis": "h"},
            "candidate_id": cid, "canonical_smiles": smiles, "eligible": True, "status": "eligible", "reasons": [],
            "properties": {},
            "prediction": None if pred is None else {"score": pred, "endpoint": pred_endpoint, "units": pred_units,
                                                     "direction": pred_direction},
            "prediction_status": "completed" if pred is not None else "not_requested",
            "selected": dock is not None, "selection_reason": "r" if dock is not None else None, "docking": attempt})
        responses.setdefault(rid, []).append({"round_id": rid, "seed_id": seed, "mode": mode, "candidates": [
            {"smiles": smiles, "parent_seed_id": seed, "mode": mode, "note": ""}]})
        molecules[cid] = {"candidate_id": cid, "canonical_smiles": smiles}
    for rid, more in extra_rows.items():
        rows.setdefault(rid, []).extend(more)
    numbers = sorted({*rows, *empty_rounds})
    rounds = {rid: {"status": statuses.get(rid, "completed"), "config": {"run_id": "run_x", **configs.get(rid, {})},
                    "rows": rows.get(rid, []),
                    "generation": {"proposals": [], "designer_responses": responses.get(rid, [])},
                    "selection": selection.get(rid, []), "selection_report": reports.get(rid),
                    "summary": summaries.get(rid)} for rid in numbers}
    return RunData(run_id="run_x", target="F2", is_synthetic=is_synthetic, rounds=rounds, molecules=molecules,
                   attempts=attempts, records=sorted(records, key=lambda r: (r.round_id, r.candidate_id)))


SCENARIO = [
    {"id": "a1", "smiles": A, "round": 1, "mode": "local", "parent": "seedS", "pred": -8.5, "dock": -9.0},
    {"id": "a2", "smiles": SULFONAMIDE, "round": 1, "mode": "diverse", "pred": -9.0, "dock": -9.6},
    {"id": "a3", "smiles": CAFFEINE, "round": 1, "mode": "explore", "pred": -8.0, "dock": "failed"},
    {"id": "a4", "smiles": PHENANTHRENE, "round": 1, "mode": "local", "parent": "seedS", "pred": -7.0, "dock": None},
    {"id": "b1", "smiles": A_F, "round": 2, "mode": "local", "parent": "a1", "pred": -9.4, "dock": -9.8},
    {"id": "b2", "smiles": INDOLE_ACID, "round": 2, "mode": "explore", "pred": -8.8, "dock": -9.1},
    {"id": "c1", "smiles": A_ME, "round": 3, "mode": "local", "parent": "b1", "pred": -9.2, "dock": -9.5},
    {"id": "d1", "smiles": SULFONYL_LACTAM, "round": 4, "mode": "local", "parent": "c1", "pred": -9.0, "dock": -9.7},
]
ELITE4 = AnalysisConfig(elite=EliteConfig(max_size=4))


class StubHit:
    def __init__(self, score, match="exact"):
        self.score, self.match = score, match


class StubDataset:
    """Minimal stand-in for DockstringDataset: lookup / top_fraction / threshold_for_top_fraction / signature."""

    def __init__(self, hits, signature=None):
        self.hits = {canon(s): h for s, h in hits.items()}
        self.lookups = []
        self._signature = signature or {"backend": "stub", "target": "F2", "units": "kcal/mol", "direction": "minimize"}

    def threshold_for_top_fraction(self, fraction):
        return -9.0 - fraction

    def lookup(self, smiles):
        self.lookups.append(smiles)
        return self.hits.get(canon(smiles))

    def top_fraction(self, score):
        return 0.001 if score <= -9.5 else 0.05

    def signature(self):
        return dict(self._signature)


def funnel_rows():
    def row(cid, status, eligible, smiles="C", **extra):
        return {"candidate_id": cid, "canonical_smiles": smiles if cid else None, "status": status,
                "eligible": eligible, **extra}
    ok = {"status": "completed", "measurement": {"score": -9.0}}
    return [
        row("a", "eligible", True, "CC", prediction={"score": 1}, selected=True, docking=ok),
        row("b", "eligible", True, "CCC", prediction={"score": 1}, selected=True, docking=ok),
        row("c", "eligible", True, "CCCC", prediction={"score": 1}, selected=True,
            docking={"status": "failed", "measurement": None}),
        row("d", "eligible", True, "CCCCC", prediction={"score": 1}, selected=False, docking=None),
        row("e", "eligible", True, "CCCCCC", prediction=None, selected=False, docking=None),
        row("f", "eligible", True, "CO", prediction={"score": 1}, selected=True,
            docking={"status": "running", "measurement": None}),
        # The controller's export copies a molecule's selection and attempt onto its duplicate rows too.
        row("a", "duplicate", False, "CC", prediction={"score": 1}, selected=True, docking=ok),
        row("g", "filtered", False, "CCO"),
        row(None, "invalid", False),
        {"proposal": "garbage", "candidate_id": None, "canonical_smiles": None, "status": "invalid", "eligible": False},
    ]


def test_funnel_counts_and_rates_with_stated_denominators():
    funnel = metrics.funnel_metrics(funnel_rows())
    assert funnel == {
        "proposed": 10, "valid": 8, "unique_valid": 7, "duplicates": 1, "filtered": 1, "invalid": 2,
        "eligible": 6, "predicted": 5, "selected": 4, "docked": 4, "docked_ok": 2, "docked_failed": 1,
        "validity_rate": 0.8, "uniqueness_rate": 7 / 8, "eligible_rate": 0.6,
        "selection_rate_of_predicted": 4 / 5, "docking_success_rate": 0.5}


def test_per_mode_counts_do_not_double_count_duplicate_rows_that_carry_the_attempt():
    run = build_run(SCENARIO)
    first = run.rounds[2]["rows"][0]
    duplicate = {**first, "proposal_id": "proposal_0099", "status": "duplicate", "eligible": False}
    assert duplicate["selected"] is True and duplicate["docking"] is not None
    rounds = {**run.rounds, 2: {**run.rounds[2], "rows": [*run.rounds[2]["rows"], duplicate]}}
    doubled = RunData(run.run_id, run.target, run.is_synthetic, rounds, run.molecules, run.attempts, run.records)
    result = analyze_round(doubled, 2, ELITE4)
    local = result["per_mode"]["local"]
    assert (local["n_proposed"], local["n_selected"], local["n_docked"], local["n_docked_ok"]) == (2, 1, 1, 1)
    assert (result["funnel"]["proposed"], result["funnel"]["selected"], result["funnel"]["docked"]) == (3, 2, 2)


def test_funnel_zero_denominators_give_none_not_nan():
    funnel = metrics.funnel_metrics([])
    assert funnel["proposed"] == 0
    for key in ("validity_rate", "uniqueness_rate", "eligible_rate", "selection_rate_of_predicted",
                "docking_success_rate"):
        assert funnel[key] is None
    only_invalid = metrics.funnel_metrics([{"candidate_id": None, "canonical_smiles": None, "status": "invalid",
                                            "eligible": False}])
    assert only_invalid["validity_rate"] == 0.0 and only_invalid["uniqueness_rate"] is None
    assert only_invalid["selection_rate_of_predicted"] is None and only_invalid["docking_success_rate"] is None
    json.dumps(funnel, allow_nan=False)
    with pytest.raises(ValueError):
        metrics.funnel_metrics(["row"])


def test_funnel_interrupted_attempts_hold_a_slot_and_count_as_failed():
    def row(cid, smiles, status, measurement=None):
        return {"candidate_id": cid, "canonical_smiles": smiles, "status": "eligible", "eligible": True,
                "prediction": {"score": 1}, "selected": True, "docking": {"status": status, "measurement": measurement}}
    rows = [row("a", "CC", "completed", {"score": -9.0}), row("b", "CCC", "failed"), row("c", "CCCC", "interrupted"),
            row("d", "CCCCC", "running")]
    funnel = metrics.funnel_metrics(rows)
    # All four took a docking slot; only the failed and the interrupted one are known failures, and a
    # still-running attempt is neither a success nor a failure yet.
    assert (funnel["docked"], funnel["docked_ok"], funnel["docked_failed"]) == (4, 1, 2)
    assert funnel["docking_success_rate"] == 0.25
    only_interrupted = metrics.funnel_metrics([row("c", "CCCC", "interrupted")])
    assert (only_interrupted["docked"], only_interrupted["docked_ok"], only_interrupted["docked_failed"]) == (1, 0, 1)
    assert only_interrupted["docking_success_rate"] == 0.0


def test_novelty_metrics_exact_and_graded():
    reference = ReferenceSet([ASPIRIN, SALICYLIC])
    result = metrics.novelty_metrics([ASPIRIN, "OC(=O)c1ccccc1OC(C)=O", CAFFEINE, "not_a_smiles"], reference)
    caffeine_novelty = 1.0 - max(sim(CAFFEINE, ASPIRIN), sim(CAFFEINE, SALICYLIC))
    assert result["available"] is True and result["reference_size"] == 2
    assert result["n"] == 2 and result["n_unparseable"] == 1  # the two aspirin spellings collapse
    assert result["n_novel_exact"] == 1 and result["fraction_novel_exact"] == 0.5
    assert result["mean_novelty"] == pytest.approx(caffeine_novelty / 2, abs=1e-6)
    assert result["min_novelty"] == 0.0
    assert "fraction_novel_below_similarity" not in result


def test_novelty_similarity_threshold_is_strict_and_validated():
    reference = ReferenceSet([ASPIRIN])
    result = metrics.novelty_metrics([ASPIRIN, SALICYLIC, CAFFEINE], reference, similarity_threshold=0.5)
    # aspirin is 1.0 (not below), salicylic 0.448 and caffeine are below 0.5.
    assert sim(SALICYLIC, ASPIRIN) < 0.5
    assert result["fraction_novel_below_similarity"] == pytest.approx(2 / 3)
    assert metrics.novelty_metrics([ASPIRIN], reference, similarity_threshold=1.0)[
        "fraction_novel_below_similarity"] == 0.0
    for bad in (0.0, 1.5, math.nan, True):
        with pytest.raises(ValueError):
            metrics.novelty_metrics([ASPIRIN], reference, similarity_threshold=bad)


def test_novelty_unavailable_without_a_usable_reference():
    result = metrics.novelty_metrics([ASPIRIN, ASPIRIN, CAFFEINE], None)
    assert result["available"] is False and result["reason"] == "no_reference"
    assert result["n"] == 2 and result["mean_novelty"] is None and result["fraction_novel_exact"] is None
    empty = metrics.novelty_metrics([ASPIRIN], ReferenceSet())
    assert empty["available"] is False and empty["reason"] == "empty_reference" and empty["reference_size"] == 0
    nothing = metrics.novelty_metrics([], ReferenceSet([ASPIRIN]))
    assert nothing["n"] == 0 and nothing["fraction_novel_exact"] is None and nothing["mean_novelty"] is None
    json.dumps([result, empty, nothing], allow_nan=False)


def test_diversity_metrics_hand_computed():
    population = [ASPIRIN, SALICYLIC, CAFFEINE, "CCO", "CCN", "not_a_smiles", "OC(=O)c1ccccc1OC(C)=O"]
    result = metrics.diversity_metrics(population, FP)
    unique = [ASPIRIN, SALICYLIC, CAFFEINE, "CCO", "CCN"]
    assert result["n"] == 5 and result["n_unparseable"] == 1 and result["n_acyclic"] == 2
    assert result["n_scaffolds"] == 2 and result["n_generic_scaffolds"] == 2  # benzene and the xanthine core
    # Buckets of 2 (benzene), 1 (caffeine core), 2 (acyclic): H = -(2*0.4*log2(0.4) + 0.2*log2(0.2)).
    assert result["scaffold_entropy"] == pytest.approx(1.521928, abs=1e-6)
    fps = [FP.fingerprint(s) for s in unique]
    pairs = [(i, j) for i in range(5) for j in range(i)]
    distances = [1.0 - DataStructs.TanimotoSimilarity(fps[i], fps[j]) for i, j in pairs]
    assert result["internal_diversity"] == pytest.approx(sum(distances) / 10, abs=1e-6)
    pair_sims = [DataStructs.TanimotoSimilarity(fps[i], fps[j]) for i, j in pairs]
    assert result["mean_pairwise_tanimoto"] == pytest.approx(sum(pair_sims) / 10, abs=1e-6)
    assert result["mean_pairwise_tanimoto"] == pytest.approx(1.0 - result["internal_diversity"], abs=1e-6)
    assert result["min_pairwise_tanimoto"] == pytest.approx(min(pair_sims), abs=1e-6)
    assert result["max_pairwise_tanimoto"] == pytest.approx(max(pair_sims), abs=1e-6)
    nearest = [max(DataStructs.TanimotoSimilarity(fps[i], fps[j]) for j in range(5) if j != i) for i in range(5)]
    assert result["mean_nearest_neighbor_similarity"] == pytest.approx(sum(nearest) / 5, abs=1e-6)


def test_diversity_metrics_small_sets():
    one = metrics.diversity_metrics([ASPIRIN], FP)
    assert one["n"] == 1 and one["internal_diversity"] is None and one["mean_nearest_neighbor_similarity"] is None
    assert one["mean_pairwise_tanimoto"] is None and one["min_pairwise_tanimoto"] is None
    assert one["scaffold_entropy"] == 0.0 and math.copysign(1.0, one["scaffold_entropy"]) == 1.0
    none = metrics.diversity_metrics([], FP)
    assert none["n"] == 0 and none["scaffold_entropy"] is None and none["n_scaffolds"] == 0
    same_scaffold = metrics.diversity_metrics([ASPIRIN, SALICYLIC], FP)
    assert same_scaffold["scaffold_entropy"] == 0.0 and same_scaffold["n_scaffolds"] == 1
    twin = metrics.diversity_metrics([ASPIRIN, "OC(=O)c1ccccc1OC(C)=O"], FP)
    assert twin["n"] == 1 and twin["internal_diversity"] is None
    order_a = metrics.diversity_metrics([ASPIRIN, CAFFEINE, SALICYLIC], FP)
    order_b = metrics.diversity_metrics([SALICYLIC, ASPIRIN, CAFFEINE], FP)
    assert order_a == order_b


def test_agreement_perfect_ranking_with_constant_offset():
    pairs = [(-9.0, -10.0, "minimize", "minimize", True), (-8.0, -9.0, "minimize", "minimize", True),
             (-7.0, -8.0, "minimize", "minimize", True), (-6.0, -7.0, "minimize", "minimize", True)]
    result = metrics.surrogate_agreement(pairs)
    assert result["n"] == 4 and result["spearman"] == 1.0 and result["pearson"] == 1.0
    assert result["mae"] == 1.0 and result["bias"] == 1.0 and result["rmse"] == 1.0
    assert result["scale_comparable"] is True and result["worst_disagreements_basis"] == "absolute_error"


def test_agreement_spearman_with_ties_is_hand_computed():
    # Predicted ranks (average ties) 1, 2.5, 2.5, 4 against docked 1, 2, 3, 4:
    # Spearman = sum(dx*dy) / sqrt(sum(dx^2) * sum(dy^2)) = 4.5 / sqrt(4.5 * 5.0).
    # Scores are negated goodness values: predicted goodness 1, 2, 2, 3 and docked goodness 1, 2, 3, 4.
    pairs = [(-p, -d, "minimize", "minimize", True) for p, d in [(1.0, 1.0), (2.0, 2.0), (2.0, 3.0), (3.0, 4.0)]]
    result = metrics.surrogate_agreement(pairs)
    assert result["spearman"] == pytest.approx(4.5 / math.sqrt(22.5), abs=1e-6)
    assert result["pearson"] == pytest.approx(np.corrcoef([1, 2, 2, 3], [1, 2, 3, 4])[0, 1], abs=1e-6)


def test_agreement_opposite_directions_count_as_agreement_and_disable_scale_stats():
    # A higher predicted pIC50 should go with a more negative docking score.
    agree = [(5.0, -6.0, "maximize", "minimize", False), (6.0, -7.0, "maximize", "minimize", False),
             (7.0, -8.0, "maximize", "minimize", False), (8.0, -9.0, "maximize", "minimize", False)]
    result = metrics.surrogate_agreement(agree)
    assert result["spearman"] == 1.0 and result["pearson"] == 1.0
    assert result["mae"] is None and result["bias"] is None and result["rmse"] is None
    assert result["scale_comparable"] is False and result["worst_disagreements_basis"] == "rank_difference"
    disagree = [(5.0, -9.0, "maximize", "minimize", False), (6.0, -8.0, "maximize", "minimize", False),
                (7.0, -7.0, "maximize", "minimize", False), (8.0, -6.0, "maximize", "minimize", False)]
    assert metrics.surrogate_agreement(disagree)["spearman"] == -1.0


def test_agreement_without_comparable_scales_ranks_disagreements_by_rank_difference():
    pairs = [{"candidate_id": cid, "predicted": p, "docked": d, "direction_pred": "maximize",
              "direction_dock": "minimize", "same_units": False}
             for cid, p, d in (("a", 5.0, -9.0), ("b", 6.0, -8.0), ("c", 7.0, -7.0), ("d", 8.0, -6.0))]
    result = metrics.surrogate_agreement(pairs)
    # Predicted goodness ranks 0, 1/3, 2/3, 1 against docked goodness ranks 1, 2/3, 1/3, 0: gaps 1, 1/3, 1/3, 1.
    assert result["worst_disagreements_basis"] == "rank_difference" and result["spearman"] == -1.0
    assert [(w["candidate_id"], w["rank_difference"], w["error"]) for w in result["worst_disagreements"]] == [
        ("a", 1.0, None), ("d", 1.0, None), ("b", 0.333333, None), ("c", 0.333333, None)]
    two = metrics.surrogate_agreement(pairs[:2])
    assert two["worst_disagreements"] == [] and two["worst_disagreements_basis"] is None  # too few pairs to rank


def test_agreement_same_direction_but_different_units_is_not_scale_comparable():
    # Both minimize, so the molecule predicted lowest is also docked lowest: ranks agree, scales do not.
    pairs = [(1.0, -9.0, "minimize", "minimize", False), (2.0, -8.0, "minimize", "minimize", False),
             (3.0, -7.0, "minimize", "minimize", False)]
    result = metrics.surrogate_agreement(pairs)
    assert result["mae"] is None and result["bias"] is None and result["spearman"] == 1.0
    reversed_docking = [(1.0, -7.0, "minimize", "minimize", False), (2.0, -8.0, "minimize", "minimize", False),
                        (3.0, -9.0, "minimize", "minimize", False)]
    assert metrics.surrogate_agreement(reversed_docking)["spearman"] == -1.0


def test_agreement_same_units_but_opposite_directions_is_not_scale_comparable():
    pairs = [(5.0, -5.0, "maximize", "minimize", True), (6.0, -6.0, "maximize", "minimize", True),
             (7.0, -7.5, "maximize", "minimize", True)]
    result = metrics.surrogate_agreement(pairs)
    assert result["mae"] is None and result["bias"] is None and result["rmse"] is None
    assert result["scale_comparable"] is False and result["spearman"] == 1.0


def test_agreement_too_few_pairs_and_constant_data_give_none():
    assert metrics.surrogate_agreement([]) == {
        "n": 0, "spearman": None, "spearman_reliable": False, "pearson": None, "mae": None, "bias": None,
        "rmse": None, "scale_comparable": False, "worst_disagreements_basis": None, "worst_disagreements": []}
    two = metrics.surrogate_agreement([(-9.0, -10.0, "minimize", "minimize", True),
                                       (-8.0, -9.5, "minimize", "minimize", True)])
    assert two["spearman"] is None and two["pearson"] is None
    assert two["mae"] == 1.25 and two["bias"] == 1.25 and two["rmse"] == pytest.approx(math.sqrt((1 + 2.25) / 2), abs=1e-6)
    constant = metrics.surrogate_agreement([(-9.0, -9.0 - i, "minimize", "minimize", True) for i in range(3)])
    assert constant["spearman"] is None and constant["pearson"] is None and constant["mae"] is not None
    json.dumps([two, constant], allow_nan=False)


def test_agreement_bias_sign_and_worst_disagreements_order():
    pairs = [{"candidate_id": f"m{i}", "predicted": p, "docked": d, "direction_pred": "minimize",
              "direction_dock": "minimize", "same_units": True}
             for i, (p, d) in enumerate([(-9.0, -9.5), (-9.0, -7.0), (-8.0, -8.1), (-6.0, -9.0), (-9.9, -9.9),
                                         (-7.0, -7.4), (-5.0, -5.2)])]
    result = metrics.surrogate_agreement(pairs)
    errors = [0.5, -2.0, 0.1, 3.0, 0.0, 0.4, 0.2]
    assert result["bias"] == pytest.approx(sum(errors) / 7, abs=1e-6)
    assert result["mae"] == pytest.approx(sum(abs(e) for e in errors) / 7, abs=1e-6)
    worst = result["worst_disagreements"]
    assert [w["candidate_id"] for w in worst] == ["m3", "m1", "m0", "m5", "m6"]
    assert worst[0] == {"candidate_id": "m3", "predicted": -6.0, "docked": -9.0, "error": 3.0,
                        "rank_difference": worst[0]["rank_difference"]}
    assert worst[1]["error"] == -2.0


def test_agreement_validation():
    good = (-9.0, -9.0, "minimize", "minimize", True)
    for bad in [(math.nan, -9.0, "minimize", "minimize", True), (-9.0, math.inf, "minimize", "minimize", True),
                (-9.0, -9.0, "down", "minimize", True), (-9.0, -9.0, "minimize", "minimize", 1),
                (-9.0, -9.0, "minimize"), "pair", {"predicted": -9.0}]:
        with pytest.raises(ValueError):
            metrics.surrogate_agreement([good, bad])


def test_parent_improvement_metrics_hand_computed():
    items = [{"candidate_id": "a", "mode": "local", "delta": 0.8, "baseline_source": "docked_in_run"},
             {"candidate_id": "b", "mode": "local", "delta": -0.3, "baseline_source": "docked_in_run"},
             {"candidate_id": "c", "mode": "explore", "delta": None, "baseline_source": None},
             {"candidate_id": "d", "mode": "local", "delta": 0.5, "baseline_source": "dockstring_dataset"}]
    result = metrics.parent_improvement_metrics(items)
    assert result == {
        "n_docked": 4, "n_with_baseline": 3, "n_improved": 2, "fraction_improved_of_baselined": 2 / 3,
        "mean": round((0.8 - 0.3 + 0.5) / 3, 6), "median": 0.5, "best": 0.8, "best_candidate_id": "a",
        "sources_mixed": True,
        "by_baseline_source": {
            "docked_in_run": {"n": 2, "n_improved": 1, "fraction_improved": 0.5, "mean": 0.25, "median": 0.25,
                              "best": 0.8, "best_candidate_id": "a"},
            "dockstring_dataset": {"n": 1, "n_improved": 1, "fraction_improved": 1.0, "mean": 0.5, "median": 0.5,
                                   "best": 0.5, "best_candidate_id": "d"},
            "none": {"n": 1}}}
    empty = metrics.parent_improvement_metrics([])
    assert empty["n_docked"] == 0 and empty["mean"] is None and empty["best"] is None
    assert empty["fraction_improved_of_baselined"] is None
    unbaselined = metrics.parent_improvement_metrics([items[2]])
    assert unbaselined["n_docked"] == 1 and unbaselined["n_with_baseline"] == 0 and unbaselined["median"] is None
    zero = metrics.parent_improvement_metrics([{"candidate_id": "z", "delta": 0.0, "baseline_source": "docked_in_run"}])
    assert zero["n_improved"] == 0 and zero["fraction_improved_of_baselined"] == 0.0  # equal is not improved
    with pytest.raises(ValueError):
        metrics.parent_improvement_metrics([{"candidate_id": "x", "delta": 1.0, "baseline_source": "guess"}])
    with pytest.raises(ValueError):
        metrics.parent_improvement_metrics([{"candidate_id": "x", "delta": math.nan, "baseline_source": None}])


def test_success_metrics_threshold_is_direction_aware_and_inclusive():
    entries = [{"candidate_id": "a", "score": -9.5, "parent_improvement": None, "novel": None},
               {"candidate_id": "b", "score": -9.4, "parent_improvement": None, "novel": None}]
    result = metrics.success_metrics(entries, direction="minimize", n_proposed=10, score_threshold=-9.5)
    assert result["defined"] is True and result["n_success"] == 1 and result["successful_candidate_ids"] == ["a"]
    assert result["denominator_docked"] == 2 and result["denominator_proposed"] == 10
    assert result["success_rate_of_docked"] == 0.5 and result["success_rate_of_proposed"] == 0.1
    high = [{"candidate_id": "a", "score": 7.0, "parent_improvement": None, "novel": None},
            {"candidate_id": "b", "score": 6.9, "parent_improvement": None, "novel": None}]
    flipped = metrics.success_metrics(high, direction="maximize", n_proposed=2, score_threshold=7.0)
    assert flipped["successful_candidate_ids"] == ["a"]


def test_success_metrics_undefined_without_an_endpoint_criterion():
    entries = [{"candidate_id": "a", "score": -12.0, "parent_improvement": 1.0, "novel": True}]
    result = metrics.success_metrics(entries, direction="minimize", n_proposed=3)
    assert result["defined"] is False and result["reason"] == "no endpoint criterion declared"
    assert result["n_success"] is None and result["success_rate_of_docked"] is None
    assert result["success_rate_of_proposed"] is None and result["successful_candidate_ids"] == []
    assert result["denominator_docked"] == 1 and result["denominator_proposed"] == 3
    novelty_only = metrics.success_metrics(entries, direction="minimize", n_proposed=3, require_novel=True,
                                           reference_available=True)
    assert novelty_only["defined"] is False  # novelty alone is not an endpoint criterion


def test_success_metrics_parent_improvement_novelty_and_empty_denominators():
    entries = [{"candidate_id": "a", "score": -9.0, "parent_improvement": 0.5, "novel": True},
               {"candidate_id": "b", "score": -9.0, "parent_improvement": 0.0, "novel": True},
               {"candidate_id": "c", "score": -9.0, "parent_improvement": None, "novel": True},
               {"candidate_id": "d", "score": -9.0, "parent_improvement": 0.9, "novel": False}]
    result = metrics.success_metrics(entries, direction="minimize", n_proposed=4, require_parent_improvement=True,
                                     reference_available=True)
    assert result["successful_candidate_ids"] == ["a"]  # b is not strictly better, c has no baseline, d is known
    skipped = metrics.success_metrics(entries, direction="minimize", n_proposed=4, require_parent_improvement=True,
                                      reference_available=False)
    assert skipped["successful_candidate_ids"] == ["a", "d"]
    assert skipped["criteria"]["novelty_applied"] is False
    margin = metrics.success_metrics(entries, direction="minimize", n_proposed=4, require_parent_improvement=True,
                                     min_parent_improvement=0.5, require_novel=False)
    assert margin["successful_candidate_ids"] == ["d"]
    none_docked = metrics.success_metrics([], direction=None, n_proposed=0, score_threshold=-9.0)
    assert none_docked["defined"] is True and none_docked["n_success"] == 0
    assert none_docked["success_rate_of_docked"] is None and none_docked["success_rate_of_proposed"] is None
    with pytest.raises(ValueError):
        metrics.success_metrics(entries, direction="minimize", n_proposed=-1, score_threshold=-9.0)
    with pytest.raises(ValueError):
        metrics.success_metrics(entries, direction=None, n_proposed=4, score_threshold=-9.0)


def card_entry(cid, mode, *, selected=True, docked=True, ok=True, score=None, delta=None, source=None):
    return {"candidate_id": cid, "mode": mode, "selected": selected, "docked": docked, "docked_ok": ok,
            "score": score, "parent_improvement": delta, "baseline_source": source}


def test_mode_scorecard_hand_computed():
    entries = [card_entry("l1", "local", score=-9.0, delta=0.4, source="docked_in_run"),
               card_entry("l2", "local", score=-9.6, delta=-0.2, source="dockstring_dataset"),
               card_entry("l3", "local", selected=False, docked=False, ok=False),
               card_entry("l4", "local", ok=False),
               card_entry("d1", "diverse", score=-9.2), card_entry("x1", "explore", selected=True, docked=False, ok=False)]
    card = metrics.mode_scorecard(entries, direction="minimize", promoted_ids={"l2", "d1"},
                                  successful_ids={"l2"})
    assert list(card) == ["local", "diverse", "explore"]
    assert card["local"] == {"n_proposed": 4, "n_selected": 3, "n_docked": 3, "n_docked_ok": 2, "best_score": -9.6,
                             "median_score": -9.3, "mean_parent_improvement": 0.1, "n_with_baseline": 2,
                             "baseline_source_mix": {"docked_in_run": 1, "dockstring_dataset": 1, "none": 0},
                             "n_promoted_elite": 1, "success_rate_of_docked": 0.5}
    assert card["diverse"]["n_with_baseline"] == 0 and card["diverse"]["baseline_source_mix"] == {
        "docked_in_run": 0, "dockstring_dataset": 0, "none": 1}
    assert card["diverse"]["best_score"] == -9.2 and card["diverse"]["mean_parent_improvement"] is None
    assert card["diverse"]["n_promoted_elite"] == 1 and card["diverse"]["success_rate_of_docked"] == 0.0
    assert card["explore"]["n_docked"] == 0 and card["explore"]["best_score"] is None
    assert card["explore"]["success_rate_of_docked"] is None
    undefined = metrics.mode_scorecard(entries, direction="minimize", successful_ids=None)
    assert all(v["success_rate_of_docked"] is None for v in undefined.values())
    maximize = metrics.mode_scorecard([card_entry("p", "local", score=7.0), card_entry("q", "local", score=8.0)],
                                      direction="maximize")
    assert maximize["local"]["best_score"] == 8.0
    with_unknown = metrics.mode_scorecard([card_entry("u", "unknown", score=-1.0)], direction="minimize")
    assert list(with_unknown) == ["local", "diverse", "explore", "unknown"]
    with pytest.raises(ValueError):
        metrics.mode_scorecard([card_entry("u", "weird", score=-1.0)], direction="minimize")
    with pytest.raises(ValueError):
        metrics.mode_scorecard([card_entry("u", "local", score=-1.0)], direction=None)


def test_scaffold_scorecard_orders_by_best_score_and_skips_acyclic():
    def entry(cid, scaffold, score, mode="local"):
        return {"candidate_id": cid, "smiles": f"smiles_{cid}", "score": score, "mode": mode, "generic_scaffold": scaffold}
    entries = [entry("a", "S1", -9.0), entry("b", "S1", -9.8, "diverse"), entry("c", "S2", -9.8),
               entry("d", "S3", -7.0), entry("e", "", -12.0)]
    card = metrics.scaffold_scorecard(entries, direction="minimize", top_n=3)
    assert [row["scaffold"] for row in card] == ["S1", "S2", "S3"]  # S1 ties S2 at -9.8 and sorts first by name
    assert card[0] == {"scaffold": "S1", "n_docked": 2, "best_score": -9.8, "best_candidate_id": "b",
                       "best_smiles": "smiles_b", "mean_score": -9.4, "n_with_baseline": 0,
                       "mean_parent_improvement": None, "modes": ["diverse", "local"]}
    assert len(metrics.scaffold_scorecard(entries, direction="minimize", top_n=2)) == 2
    assert [r["scaffold"] for r in metrics.scaffold_scorecard(entries, direction="maximize")] == ["S3", "S1", "S2"]
    assert metrics.scaffold_scorecard([], direction=None) == []
    with pytest.raises(ValueError):
        metrics.scaffold_scorecard(entries, direction="minimize", top_n=-1)


def test_round_one_hand_computed():
    run = build_run(SCENARIO)
    result = analyze_round(run, 1, ELITE4)
    assert result["schema_version"] == 1 and result["run_id"] == "run_x" and result["round_id"] == 1
    assert result["target"] == "F2"
    assert result["endpoint"] == {"endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize"}
    funnel = result["funnel"]
    assert (funnel["proposed"], funnel["eligible"], funnel["predicted"], funnel["selected"]) == (4, 4, 4, 3)
    assert (funnel["docked"], funnel["docked_ok"], funnel["docked_failed"]) == (3, 2, 1)
    # Three attempts for two scored dockings; success is undefined here, so there is no cost per success.
    assert funnel["docking_success_rate"] == 2 / 3 and funnel["docks_per_completed_docking"] == 1.5
    assert funnel["docks_per_success"] is None and funnel["docking_attempts"] == 3
    assert [e["candidate_id"] for e in result["ranking"]] == ["a2", "a1"]
    best, second = result["ranking"]
    assert best["rank"] == 1 and best["score"] == -9.6 and best["mode"] == "diverse" and best["parent_id"] is None
    assert best["predicted_score"] == -9.0 and best["baseline_score"] is None and best["baseline_source"] is None
    assert best["parent_improvement"] is None and best["elite"] is True and best["novel"] is None
    assert best["run_percentile"] == 1.0 and second["run_percentile"] == 0.0
    assert second["parent_id"] == "seedS" and second["seed_id"] == "seedS" and second["dataset_top_fraction"] is None
    improvement = result["improvement"]
    assert improvement["best_before_round"] is None and improvement["best_this_round"] == {
        "candidate_id": "a2", "score": -9.6}
    assert improvement["delta_vs_best"] is None and improvement["improved"] is True
    assert improvement["last_improvement_round"] == 1 and improvement["rounds_since_improvement"] == 0
    assert "rounds_since_parent_improvement" in improvement
    assert "improved_vs_parent" in improvement
    parent_rsi = improvement["rounds_since_parent_improvement"]
    assert parent_rsi is None or parent_rsi >= 0
    assert improvement["best_new_f"] == {"candidate_id": "a2", "score": -9.6}
    assert improvement["best_known_f"] == {"candidate_id": "a2", "score": -9.6}
    assert improvement["best_by_round"] == [{
        "round": 1, "best_score": -9.6, "best_candidate_id": "a2",
        "best_new_score": -9.6, "run_best_score": -9.6, "best_known_score": -9.6,
    }]


def test_round_one_elites_modes_and_agreement():
    result = analyze_round(build_run(SCENARIO), 1, ELITE4)
    elites = result["elites"]
    assert elites["size"] == 2 and elites["max_size"] == 4
    assert [m["candidate_id"] for m in elites["members"]] == ["a2", "a1"]
    assert [p["candidate_id"] for p in elites["promoted"]] == ["a2", "a1"] and elites["demoted"] == []
    assert elites["cross_mode_promotions"] == 1  # the diverse molecule a2
    assert elites["diversity"]["n"] == 2
    assert elites["diversity"]["internal_diversity"] == pytest.approx(1 - sim(SULFONAMIDE, A), abs=1e-6)
    card = result["per_mode"]
    assert card["local"] == {"n_proposed": 2, "n_selected": 1, "n_docked": 1, "n_docked_ok": 1, "best_score": -9.0,
                             "median_score": -9.0, "mean_parent_improvement": None, "n_with_baseline": 0,
                             "baseline_source_mix": {"docked_in_run": 0, "dockstring_dataset": 0, "none": 1},
                             "n_promoted_elite": 1, "success_rate_of_docked": None}
    assert card["diverse"]["n_docked_ok"] == 1 and card["diverse"]["best_score"] == -9.6
    assert (card["explore"]["n_selected"], card["explore"]["n_docked"], card["explore"]["n_docked_ok"]) == (1, 1, 0)
    assert card["explore"]["best_score"] is None
    agreement = result["surrogate_agreement"]
    assert agreement["n"] == 2 and agreement["spearman"] is None
    assert agreement["bias"] == pytest.approx(0.55, abs=1e-6) and agreement["mae"] == pytest.approx(0.55, abs=1e-6)
    assert agreement["rmse"] == pytest.approx(math.sqrt(0.305), abs=1e-6)
    assert [w["candidate_id"] for w in agreement["worst_disagreements"]] == ["a2", "a1"]
    assert agreement["run_to_date"]["n"] == 2
    assert result["diversity"]["docked_this_round"]["n"] == 2
    assert result["diversity"]["predicted_population"]["n"] == 4  # the four predicted molecules, docked or not
    assert result["selection"] is None
    json.dumps(result, allow_nan=False)


def bare_row(smiles, status, *, eligible, prediction=None):
    return {"proposal_id": f"proposal_{status}", "proposal": {"smiles": smiles, "parent_id": None, "hypothesis": "h"},
            "candidate_id": f"id_{status}", "canonical_smiles": canon(smiles), "eligible": eligible, "status": status,
            "reasons": [], "properties": {}, "prediction": prediction,
            "prediction_status": "completed" if prediction else "not_requested", "selected": False,
            "selection_reason": None, "docking": None}


def test_predicted_population_is_only_eligible_molecules_with_a_prediction():
    extra = {1: [bare_row(ASPIRIN, "filtered", eligible=False),  # valid but filtered out: never predicted
                 bare_row(SALICYLIC, "eligible", eligible=True)]}  # eligible, but its prediction failed
    result = analyze_round(build_run(SCENARIO, extra_rows=extra), 1, ELITE4)
    assert result["funnel"]["proposed"] == 6 and result["funnel"]["valid"] == 6
    assert result["funnel"]["eligible"] == 5 and result["funnel"]["predicted"] == 4
    assert result["diversity"]["predicted_population"]["n"] == 4
    assert result["diversity"]["docked_this_round"]["n"] == 2


def test_round_two_parent_improvement_and_displacement():
    result = analyze_round(build_run(SCENARIO), 2, ELITE4)
    assert [e["candidate_id"] for e in result["ranking"]] == ["b1", "b2"]
    b1, b2 = result["ranking"]
    assert b1["baseline_score"] == -9.0 and b1["baseline_source"] == "docked_in_run"
    assert b1["parent_improvement"] == 0.8  # -9.8 against its docked parent a1 at -9.0
    assert b2["baseline_score"] is None and b2["parent_improvement"] is None
    assert b1["run_percentile"] == 1.0 and b2["run_percentile"] == pytest.approx(1 / 3)
    improvement = result["improvement"]
    assert improvement["best_before_round"] == {"candidate_id": "a2", "score": -9.6}
    assert improvement["delta_vs_best"] == 0.2 and improvement["improved"] is True
    assert improvement["last_improvement_round"] == 2 and improvement["rounds_since_improvement"] == 0
    assert [(r["round"], r["best_score"], r["run_best_score"], r["best_new_score"])
            for r in improvement["best_by_round"]] == [
        (1, -9.6, -9.6, -9.6), (2, -9.8, -9.8, -9.8)]
    parent = result["parent_improvement"]
    assert parent["n_docked"] == 2 and parent["n_with_baseline"] == 1 and parent["n_improved"] == 1
    assert parent["mean"] == 0.8 and parent["best_candidate_id"] == "b1"
    assert parent["by_baseline_source"]["docked_in_run"]["n"] == 1 and parent["by_baseline_source"]["none"] == {"n": 1}
    assert parent["by_baseline_source"]["dockstring_dataset"]["n"] == 0 and parent["sources_mixed"] is False
    elites = result["elites"]
    assert [m["candidate_id"] for m in elites["members"]] == ["b1", "a2", "b2"]
    assert [p["candidate_id"] for p in elites["promoted"]] == ["b1", "b2"]
    # a1 sits in b1's niche (Tanimoto 0.71 > 0.70) and b1 is better: displaced, credited to b1.
    assert elites["demoted"] == [{"candidate_id": "a1", "reason": "displaced"}]
    assert elites["promoted"][0]["replaced"] == ["a1"] and elites["cross_mode_promotions"] == 1
    assert result["per_mode"]["local"]["mean_parent_improvement"] == 0.8
    assert result["per_mode"]["explore"]["n_promoted_elite"] == 1 and result["per_mode"]["diverse"]["n_docked"] == 0
    assert result["funnel"]["docks_per_completed_docking"] == 1.0 and result["funnel"]["docks_per_success"] is None
    run_pairs = result["surrogate_agreement"]["run_to_date"]
    assert run_pairs["n"] == 4 and run_pairs["spearman"] == 1.0
    assert run_pairs["bias"] == pytest.approx(0.45, abs=1e-6) and run_pairs["rmse"] == pytest.approx(math.sqrt(0.215), abs=1e-6)
    assert run_pairs["pearson"] == pytest.approx(np.corrcoef([-8.5, -9.0, -9.4, -8.8], [-9.0, -9.6, -9.8, -9.1])[0, 1],
                                                 abs=1e-6)


def test_stalled_rounds_count_since_the_last_improvement():
    run = build_run(SCENARIO)
    third = analyze_round(run, 3, ELITE4)["improvement"]
    assert third["improved"] is False and third["delta_vs_best"] == -0.3
    assert third["last_improvement_round"] == 2 and third["rounds_since_improvement"] == 1
    fourth = analyze_round(run, 4, ELITE4)
    assert fourth["improvement"]["improved"] is False and fourth["improvement"]["delta_vs_best"] == -0.1
    assert fourth["improvement"]["rounds_since_improvement"] == 2
    assert [(r["round"], r["run_best_score"]) for r in fourth["improvement"]["best_by_round"]] == [
        (1, -9.6), (2, -9.8), (3, -9.8), (4, -9.8)]
    # d1 beats its own parent c1 (-9.5) even though it did not beat the run-best.
    assert fourth["ranking"][0]["parent_improvement"] == 0.2
    # d1 is dissimilar to the elites and better than a2, so it is promoted without displacing anyone.
    assert [p["candidate_id"] for p in fourth["elites"]["promoted"]] == ["d1"]
    assert fourth["elites"]["demoted"] == [] and fourth["elites"]["cross_mode_promotions"] == 0


def test_round_three_candidate_dominated_by_an_elite_is_not_promoted():
    third = analyze_round(build_run(SCENARIO), 3, ELITE4)
    assert third["elites"]["promoted"] == [] and third["ranking"][0]["elite"] is False
    assert third["ranking"][0]["parent_improvement"] == -0.3


def test_improvement_epsilon_is_strict_and_immune_to_float_noise():
    run = build_run(SCENARIO)
    at_margin = analyze_round(run, 2, AnalysisConfig(elite=EliteConfig(max_size=4), improvement_epsilon=0.2))
    # -9.8 - (-9.6) is 0.2000000000000011 in floating point; it must still count as exactly 0.2.
    assert at_margin["improvement"]["delta_vs_best"] == 0.2 and at_margin["improvement"]["improved"] is False
    assert at_margin["improvement"]["last_improvement_round"] == 1
    assert at_margin["improvement"]["rounds_since_improvement"] == 1
    below = analyze_round(run, 2, AnalysisConfig(elite=EliteConfig(max_size=4), improvement_epsilon=0.19))
    assert below["improvement"]["improved"] is True and below["improvement"]["last_improvement_round"] == 2


def test_analysis_is_as_of_the_requested_round():
    full = build_run(SCENARIO)
    only_first = build_run([e for e in SCENARIO if e["round"] == 1])
    assert analyze_round(full, 1, ELITE4) == analyze_round(only_first, 1, ELITE4)
    through_two = build_run([e for e in SCENARIO if e["round"] <= 2])
    assert analyze_round(full, 2, ELITE4) == analyze_round(through_two, 2, ELITE4)


def test_analysis_is_deterministic_and_independent_of_record_order():
    run = build_run(SCENARIO)
    shuffled_records = run.records[:]
    random.Random(11).shuffle(shuffled_records)
    shuffled = RunData(run.run_id, run.target, run.is_synthetic, run.rounds, run.molecules, run.attempts, shuffled_records)
    expected = analyze_round(run, 4, ELITE4)
    assert analyze_round(shuffled, 4, ELITE4) == expected
    assert json.dumps(expected, sort_keys=True) == json.dumps(analyze_round(run, 4, ELITE4), sort_keys=True)


def test_dataset_baseline_used_only_for_exact_hits_and_after_docked_parents():
    run = build_run(SCENARIO)
    dataset = StubDataset({SEED_SMILES: StubHit(-8.5, "exact"), A: StubHit(-5.0, "exact")})
    first = analyze_round(run, 1, ELITE4, dataset=dataset)
    a1 = next(e for e in first["ranking"] if e["candidate_id"] == "a1")
    assert a1["baseline_score"] == -8.5 and a1["baseline_source"] == "dockstring_dataset"
    assert a1["parent_improvement"] == 0.5
    assert first["parent_improvement"]["by_baseline_source"]["dockstring_dataset"]["n"] == 1
    assert a1["dataset_top_fraction"] == 0.05 and first["ranking"][0]["dataset_top_fraction"] == 0.001
    assert first["dockstring"]["dataset"]["backend"] == "stub"
    assert first["dockstring"]["baseline_note"] and any("different seed" in n for n in first["notes"])
    assert any("1 parent baseline(s) come from the DOCKSTRING dataset" in n for n in first["notes"])
    second = analyze_round(run, 2, ELITE4, dataset=dataset)
    b1 = next(e for e in second["ranking"] if e["candidate_id"] == "b1")
    # a1 was docked in this run, so its run score (-9.0) wins over the dataset's -5.0 for the same molecule.
    assert b1["baseline_score"] == -9.0 and b1["baseline_source"] == "docked_in_run"


def test_connectivity_only_dataset_hit_is_ignored():
    dataset = StubDataset({SEED_SMILES: StubHit(-8.5, "connectivity")})
    result = analyze_round(build_run(SCENARIO), 1, ELITE4, dataset=dataset)
    a1 = next(e for e in result["ranking"] if e["candidate_id"] == "a1")
    assert a1["baseline_score"] is None and a1["baseline_source"] is None and a1["parent_improvement"] is None
    assert result["parent_improvement"]["n_with_baseline"] == 0


def test_unknown_parent_and_missing_parent_molecule_have_no_baseline():
    entries = [{"id": "o1", "smiles": A, "round": 1, "mode": "local", "parent": "ghost", "pred": -8.0, "dock": -9.0},
               {"id": "o2", "smiles": SULFONAMIDE, "round": 1, "mode": "diverse", "pred": -8.0, "dock": -9.2}]
    dataset = StubDataset({SEED_SMILES: StubHit(-8.5, "exact")})
    result = analyze_round(build_run(entries), 1, ELITE4, dataset=dataset)
    assert all(e["baseline_source"] is None for e in result["ranking"])
    # The parent "ghost" has no molecule record, so it is never looked up; the only lookup is the seed's own,
    # made for the seed baseline.
    assert dataset.lookups == [canon(SEED_SMILES)]


def test_dataset_lookup_is_cached_per_parent():
    entries = [{"id": f"k{i}", "smiles": s, "round": 1, "mode": "local", "parent": "seedS", "pred": -8.0, "dock": -9.0 - i}
               for i, s in enumerate((A, SULFONAMIDE, INDOLE_ACID))]
    dataset = StubDataset({SEED_SMILES: StubHit(-8.5)})
    result = analyze_round(build_run(entries), 1, ELITE4, dataset=dataset)
    assert len(dataset.lookups) == 1  # three children share one parent: one lookup
    assert [e["candidate_id"] for e in result["ranking"]] == ["k2", "k1", "k0"]
    assert [e["parent_improvement"] for e in result["ranking"]] == [2.5, 1.5, 0.5]
    assert any("3 parent baseline(s) come from the DOCKSTRING dataset" in n for n in result["notes"])


def test_incompatible_dataset_is_skipped_with_a_note():
    entries = [{"id": "x1", "smiles": A, "round": 1, "mode": "local", "parent": "seedS", "pred": 6.5, "dock": 7.0},
               {"id": "x2", "smiles": SULFONAMIDE, "round": 1, "mode": "diverse", "pred": 6.0, "dock": 7.5}]
    run = build_run(entries, direction="maximize", units="pIC50", endpoint="pIC50_model")
    dataset = StubDataset({SEED_SMILES: StubHit(-8.5)})
    result = analyze_round(run, 1, ELITE4, dataset=dataset)
    assert dataset.lookups == []
    assert all(e["baseline_source"] is None and e["dataset_top_fraction"] is None for e in result["ranking"])
    assert any("was not used" in n for n in result["notes"])
    wrong_target = StubDataset({SEED_SMILES: StubHit(-8.5)}, {"target": "DRD2", "units": "kcal/mol", "direction": "minimize"})
    skipped = analyze_round(build_run(SCENARIO), 1, ELITE4, dataset=wrong_target)
    assert wrong_target.lookups == [] and any("was not used" in n for n in skipped["notes"])


def test_success_with_a_score_threshold_and_denominators():
    config = AnalysisConfig(elite=EliteConfig(max_size=4), success=SuccessCriteria(score_threshold=-9.5))
    result = analyze_round(build_run(SCENARIO), 2, config)
    success = result["success"]
    assert success["defined"] is True and success["criteria"]["score_threshold"] == -9.5
    assert success["n_success"] == 1 and success["successful_candidate_ids"] == ["b1"]
    assert success["denominator_docked"] == 2 and success["denominator_proposed"] == 2
    assert success["success_rate_of_docked"] == 0.5 and success["success_rate_of_proposed"] == 0.5
    assert result["per_mode"]["local"]["success_rate_of_docked"] == 1.0
    assert result["per_mode"]["explore"]["success_rate_of_docked"] == 0.0
    assert result["per_mode"]["diverse"]["success_rate_of_docked"] is None
    first = analyze_round(build_run(SCENARIO), 1, config)["success"]
    assert first["n_success"] == 1 and first["denominator_docked"] == 2 and first["denominator_proposed"] == 4
    assert first["success_rate_of_proposed"] == 0.25  # four proposals, one qualifying molecule


def test_success_is_undefined_without_criteria_and_says_so():
    result = analyze_round(build_run(SCENARIO), 2, ELITE4)
    assert result["success"]["defined"] is False and result["success"]["reason"] == "no endpoint criterion declared"
    assert result["success"]["success_rate_of_docked"] is None and result["success"]["n_success"] is None
    assert any("Success is undefined" in n for n in result["notes"])
    assert all(v["success_rate_of_docked"] is None for v in result["per_mode"].values())


def test_success_with_parent_improvement_and_strict_margin():
    only_parent = AnalysisConfig(elite=EliteConfig(max_size=4), success=SuccessCriteria(require_parent_improvement=True))
    result = analyze_round(build_run(SCENARIO), 2, only_parent)["success"]
    assert result["successful_candidate_ids"] == ["b1"]  # b2 has no parent baseline, so it cannot succeed
    margin = AnalysisConfig(elite=EliteConfig(max_size=4),
                            success=SuccessCriteria(require_parent_improvement=True, min_parent_improvement=0.8))
    assert analyze_round(build_run(SCENARIO), 2, margin)["success"]["successful_candidate_ids"] == []
    both = AnalysisConfig(elite=EliteConfig(max_size=4),
                          success=SuccessCriteria(score_threshold=-9.9, require_parent_improvement=True))
    assert analyze_round(build_run(SCENARIO), 2, both)["success"]["n_success"] == 0


def test_success_requires_novelty_only_when_a_reference_is_supplied():
    config = AnalysisConfig(elite=EliteConfig(max_size=4), success=SuccessCriteria(score_threshold=-9.0))
    run = build_run(SCENARIO)
    without = analyze_round(run, 2, config)
    assert without["success"]["successful_candidate_ids"] == ["b1", "b2"] and without["success"]["criteria"][
        "novelty_applied"] is False
    assert all(e["novel"] is None for e in without["ranking"])
    assert any("No reference set supplied" in n and "skipped" in n for n in without["notes"])
    reference = ReferenceSet([A_F])  # b1 is a known molecule
    with_reference = analyze_round(run, 2, config, reference=reference)
    assert [e["novel"] for e in with_reference["ranking"]] == [False, True]
    assert with_reference["success"]["successful_candidate_ids"] == ["b2"]
    assert with_reference["novelty"]["docked_this_round"]["n_novel_exact"] == 1
    assert with_reference["novelty"]["docked_this_round"]["fraction_novel_exact"] == 0.5
    relaxed = AnalysisConfig(elite=EliteConfig(max_size=4),
                             success=SuccessCriteria(score_threshold=-9.0, require_novel=False))
    assert analyze_round(run, 2, relaxed, reference=reference)["success"]["successful_candidate_ids"] == ["b1", "b2"]
    assert not any("No reference" in n for n in with_reference["notes"])


def test_novelty_threshold_option_reaches_the_novelty_block():
    config = AnalysisConfig(elite=EliteConfig(max_size=4), novelty_similarity_threshold=0.9)
    result = analyze_round(build_run(SCENARIO), 2, config, reference=ReferenceSet([A_F]))
    assert result["novelty"]["docked_this_round"]["fraction_novel_below_similarity"] == 0.5
    assert result["novelty"]["predicted_population"]["n"] == 2


def test_maximize_endpoint_flows_through_ranking_improvement_and_elites():
    entries = [{"id": "x1", "smiles": A, "round": 1, "mode": "local", "parent": "seedS", "pred": 6.0, "dock": 6.0},
               {"id": "x2", "smiles": SULFONAMIDE, "round": 1, "mode": "diverse", "pred": 7.2, "dock": 7.0},
               {"id": "y1", "smiles": CAFFEINE, "round": 2, "mode": "local", "parent": "x2", "pred": 7.0, "dock": 7.5},
               {"id": "y2", "smiles": INDOLE_ACID, "round": 2, "mode": "explore", "pred": 5.0, "dock": 6.5}]
    run = build_run(entries, direction="maximize", units="pIC50", endpoint="pIC50_model")
    result = analyze_round(run, 2, ELITE4)
    assert result["endpoint"]["direction"] == "maximize"
    assert [e["candidate_id"] for e in result["ranking"]] == ["y1", "y2"]
    assert result["ranking"][0]["parent_improvement"] == 0.5  # 7.5 against its docked parent at 7.0
    assert result["improvement"]["delta_vs_best"] == 0.5 and result["improvement"]["improved"] is True
    assert [m["candidate_id"] for m in result["elites"]["members"]] == ["y1", "x2", "y2", "x1"]
    assert result["per_mode"]["local"]["best_score"] == 7.5
    agreement = result["surrogate_agreement"]  # round 2: errors (predicted - docked) are 7.0-7.5 and 5.0-6.5
    assert agreement["bias"] == -1.0 and agreement["mae"] == 1.0
    worse = analyze_round(run, 1, ELITE4)
    assert [e["candidate_id"] for e in worse["ranking"]] == ["x2", "x1"]
    config = AnalysisConfig(elite=EliteConfig(max_size=4), success=SuccessCriteria(score_threshold=7.0))
    assert analyze_round(run, 2, config)["success"]["successful_candidate_ids"] == ["y1"]


def test_surrogate_disagreement_across_endpoints_is_ranks_only():
    entries = [{"id": f"p{i}", "smiles": s, "round": 1, "mode": "explore", "pred": 5.0 + i, "dock": -6.0 - i}
               for i, s in enumerate((A, SULFONAMIDE, CAFFEINE, INDOLE_ACID))]
    run = build_run(entries, pred_endpoint="predicted_potency", pred_units="pIC50", pred_direction="maximize")
    agreement = analyze_round(run, 1, ELITE4)["surrogate_agreement"]
    assert agreement["scale_comparable"] is False and agreement["mae"] is None and agreement["bias"] is None
    assert agreement["spearman"] == 1.0  # higher predicted pIC50 goes with a more negative docking score


def test_round_without_any_successful_docking():
    entries = [{"id": "f1", "smiles": A, "round": 1, "mode": "local", "parent": "seedS", "pred": -8.0, "dock": "failed"},
               {"id": "f2", "smiles": SULFONAMIDE, "round": 1, "mode": "diverse", "pred": -8.0, "dock": None}]
    result = analyze_round(build_run(entries), 1, AnalysisConfig(success=SuccessCriteria(score_threshold=-9.0)))
    assert result["endpoint"] is None and result["ranking"] == []
    improvement = result["improvement"]
    assert improvement["improved"] is None and improvement["best_this_round"] is None
    assert improvement["last_improvement_round"] is None and improvement["rounds_since_improvement"] is None
    assert improvement["best_by_round"] == []
    assert result["funnel"]["docked_ok"] == 0 and result["funnel"]["docks_per_success"] is None
    assert result["funnel"]["docks_per_completed_docking"] is None
    assert result["funnel"]["docked_failed"] == 1
    assert result["success"]["defined"] is True and result["success"]["n_success"] == 0
    assert result["success"]["success_rate_of_docked"] is None
    assert result["elites"]["members"] == [] and result["elites"]["diversity"]["n"] == 0
    assert any("No molecule was docked successfully" in n for n in result["notes"])
    assert any("1 docking attempt(s) failed" in n for n in result["notes"])
    assert result["per_mode"]["local"]["best_score"] is None
    json.dumps(result, allow_nan=False)


def test_empty_round_after_an_improving_round_is_not_an_improvement():
    run = build_run([e for e in SCENARIO if e["round"] <= 2], empty_rounds=(3,))
    result = analyze_round(run, 3, ELITE4)
    assert result["ranking"] == [] and result["funnel"]["proposed"] == 0
    assert result["improvement"]["improved"] is False and result["improvement"]["delta_vs_best"] is None
    assert result["improvement"]["last_improvement_round"] == 2 and result["improvement"]["rounds_since_improvement"] == 1
    assert result["endpoint"] is not None  # known from earlier rounds


def test_docked_molecule_without_a_screening_row_is_counted_from_the_ledger():
    run = build_run(SCENARIO)
    orphan_round = dict(run.rounds[2], rows=[])
    rounds = {**run.rounds, 2: orphan_round}
    stripped = RunData(run.run_id, run.target, run.is_synthetic, rounds, run.molecules, run.attempts, run.records)
    result = analyze_round(stripped, 2, ELITE4)
    assert [e["candidate_id"] for e in result["ranking"]] == ["b1", "b2"]
    assert result["per_mode"]["local"]["n_docked_ok"] == 1 and result["per_mode"]["explore"]["n_docked_ok"] == 1
    assert any("no screening row" in n for n in result["notes"])


def test_notes_for_synthetic_runs_unfinished_rounds_and_proxies():
    run = build_run(SCENARIO[:2], is_synthetic=True, statuses={1: "interrupted"})
    notes = analyze_round(run, 1, ELITE4)["notes"]
    assert notes[0].startswith("Scores are computational proxies")
    assert any("synthetic demo components" in n for n in notes)
    assert any("Round status is 'interrupted'" in n for n in notes)
    clean = analyze_round(build_run(SCENARIO[:2]), 1, ELITE4)["notes"]
    assert not any("synthetic" in n or "Round status" in n for n in clean)


@pytest.mark.parametrize("status", ["completed", "completed_with_errors", "budget_exhausted", "no_candidates"])
def test_every_finished_round_status_is_not_flagged_as_partial(status):
    notes = analyze_round(build_run(SCENARIO[:2], statuses={1: status}), 1, ELITE4)["notes"]
    assert not any("Round status" in n or "partial" in n for n in notes)


@pytest.mark.parametrize("status", ["running", "failed", "interrupted"])
def test_unfinished_round_statuses_are_flagged_as_partial(status):
    notes = analyze_round(build_run(SCENARIO[:2], statuses={1: status}), 1, ELITE4)["notes"]
    assert f"Round status is '{status}': results may be partial." in notes


def test_selection_report_is_passed_through():
    report = {"schema_version": 1, "backend": "portfolio_selector_v1", "selected": ["a1", "a2"]}
    assert analyze_round(build_run(SCENARIO, reports={1: report}), 1, ELITE4)["selection"] == report


def test_unknown_round_mixed_endpoints_and_bad_config_raise():
    run = build_run(SCENARIO)
    for bad in (0, 9, True, "1", None):
        with pytest.raises(ValueError, match="Round not found"):
            analyze_round(run, bad, ELITE4)
    with pytest.raises(ValueError):
        analyze_round(run, 1, {"elite": 1})
    mixed = RunData(run.run_id, run.target, run.is_synthetic, run.rounds, run.molecules, run.attempts, run.records + [
        DockedRecord("zz", A, 7.0, "other_endpoint", "pIC50", "maximize", 1)])
    with pytest.raises(ValueError, match="different docking endpoints"):
        analyze_round(mixed, 1, ELITE4)
    # A later round's different endpoint is not part of what was known at round 1.
    later = RunData(run.run_id, run.target, run.is_synthetic, run.rounds, run.molecules, run.attempts, run.records + [
        DockedRecord("zz", A, 7.0, "other_endpoint", "pIC50", "maximize", 9)])
    assert analyze_round(later, 1, ELITE4)["round_id"] == 1


def test_parent_rsi_clock_ignores_weak_island_parent_wins():
    """Near-champion filter: beating a weak parent must not reset MCTS parent RSI."""
    from types import SimpleNamespace

    from docking_selection.analysis import _parent_improvement_clock

    # Round 1: child -7.2 beats parent -7.0, but run_best is -8.5 → far from champion.
    # Round 2: child -8.4 beats parent -8.3 → within 1.0 of -8.5 → resets clock.
    history = [
        SimpleNamespace(parent_id="p_weak", score=-7.2, round_id=1, direction="minimize"),
        SimpleNamespace(parent_id="p_near", score=-8.4, round_id=2, direction="minimize"),
    ]
    baselines = {"p_weak": (-7.0, "docked_in_run"), "p_near": (-8.3, "docked_in_run")}

    def baseline_of(mid):
        return baselines[mid]

    r1 = _parent_improvement_clock(
        history[:1], 1, "minimize", 0.0, baseline_of, run_best=-8.5, near_margin=1.0
    )
    assert r1["improved_vs_parent"] is True
    assert r1["improved_vs_parent_near_best"] is False
    assert r1["rounds_since_parent_improvement"] == 1  # weak win ignored
    assert r1["rounds_since_any_parent_improvement"] == 0

    r2 = _parent_improvement_clock(
        history, 2, "minimize", 0.0, baseline_of, run_best=-8.5, near_margin=1.0
    )
    assert r2["improved_vs_parent_near_best"] is True
    assert r2["rounds_since_parent_improvement"] == 0
    assert r2["last_parent_improvement_round"] == 2


def test_config_validation():
    assert AnalysisConfig().to_dict()["elite"]["max_size"] == 10
    assert AnalysisConfig().success.require_novel is True
    assert AnalysisConfig().parent_rsi_near_margin == 1.0
    for bad in [{"improvement_epsilon": -0.1}, {"improvement_epsilon": math.nan},
                {"parent_rsi_near_margin": -0.1}, {"top_scaffolds": 0},
                {"top_scaffolds": True}, {"elite": "x"}, {"success": None}, {"novelty_similarity_threshold": 0.0},
                {"novelty_similarity_threshold": 1.1}]:
        with pytest.raises(ValueError):
            AnalysisConfig(**bad)
    for bad in [{"score_threshold": math.inf}, {"require_parent_improvement": 1}, {"require_novel": "yes"},
                {"min_parent_improvement": -0.1}, {"min_parent_improvement": math.nan}]:
        with pytest.raises(ValueError):
            SuccessCriteria(**bad)
    assert SuccessCriteria(score_threshold=-9.4).to_dict() == {
        "score_threshold": -9.4, "require_parent_improvement": False, "min_parent_improvement": 0.0, "require_novel": True,
        "baseline_sources": ["docked_in_run", "dockstring_dataset"]}


def test_top_scaffolds_limits_the_scaffold_scorecard():
    result = analyze_round(build_run(SCENARIO), 1, AnalysisConfig(top_scaffolds=1))
    assert len(result["per_scaffold"]) == 1
    full = analyze_round(build_run(SCENARIO), 1)
    assert [s["best_candidate_id"] for s in full["per_scaffold"]] == ["a2", "a1"]
    assert full["per_scaffold"][0]["modes"] == ["diverse"] and full["per_scaffold"][0]["best_smiles"] == canon(SULFONAMIDE)


def test_ranking_csv_columns_none_and_booleans():
    result = analyze_round(build_run(SCENARIO), 2, ELITE4)
    text = render_ranking_csv(result)
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == ["rank", "candidate_id", "smiles", "score", "mode", "seed_id", "parent_id", "predicted_score",
                       "baseline_score", "baseline_source", "parent_improvement", "elite", "novel", "run_percentile",
                       "dataset_top_fraction", "parent_smiles", "parent_similarity", "nearest_seed_id",
                       "nearest_seed_similarity", "hypothesis"]
    assert len(rows) == 3
    b1 = dict(zip(rows[0], rows[1]))
    assert b1["candidate_id"] == "b1" and b1["score"] == "-9.8" and b1["baseline_source"] == "docked_in_run"
    assert b1["parent_improvement"] == "0.8" and b1["elite"] == "true" and b1["novel"] == ""
    b2 = dict(zip(rows[0], rows[2]))
    assert b2["parent_id"] == "" and b2["baseline_score"] == "" and b2["dataset_top_fraction"] == ""
    assert "\r" not in text and text.endswith("\n")
    empty = analyze_round(build_run(SCENARIO[:3]), 1)
    assert len(list(csv.reader(io.StringIO(render_ranking_csv(empty))))) == 3
    no_dock = analyze_round(build_run([{**SCENARIO[0], "dock": "failed"}]), 1)
    assert render_ranking_csv(no_dock) == ",".join(rows[0]) + "\n"


def test_elites_view_is_the_planner_slice():
    result = analyze_round(build_run(SCENARIO), 2, ELITE4)
    view = elites_view(result)
    assert list(view) == ["round_id", "endpoint", "members", "promoted", "last_improvement_round",
                          "rounds_since_improvement", "last_parent_improvement_round",
                          "rounds_since_parent_improvement", "elite_config", "diversity", "per_mode",
                          "summary"]
    assert view["diversity"] == result["elites"]["diversity"]
    assert "mean_pairwise_tanimoto" in view["diversity"]
    assert view["round_id"] == 2 and view["endpoint"] == result["endpoint"]
    assert [list(m) for m in view["members"]] == [["candidate_id", "smiles", "score", "mode", "seed_id", "parent_id",
                                                   "rank"]] * 3
    assert [m["candidate_id"] for m in view["members"]] == ["b1", "a2", "b2"]
    assert view["promoted"] == result["elites"]["promoted"]
    assert view["last_improvement_round"] == 2 and view["rounds_since_improvement"] == 0


def test_write_analysis_files_is_atomic_and_byte_identical_on_rerun(tmp_path):
    result = analyze_round(build_run(SCENARIO), 2, ELITE4)
    out = tmp_path / "round_002"
    paths = write_analysis_files(result, out)
    assert [p.name for p in paths] == ["docking_analysis.json", "docking_ranking.csv", "elites.json"]
    first = {p.name: p.read_bytes() for p in paths}
    assert sorted(p.name for p in out.iterdir()) == sorted(first)  # no temporary files left behind
    assert json.loads(first["docking_analysis.json"]) == result
    assert first["docking_analysis.json"].endswith(b"\n") and b"\r\n" not in first["docking_ranking.csv"]
    keys = list(json.loads(first["docking_analysis.json"]))
    assert keys == sorted(keys)
    assert json.loads(first["elites.json"]) == elites_view(result)
    write_analysis_files(analyze_round(build_run(SCENARIO), 2, ELITE4), out)
    assert {p.name: p.read_bytes() for p in out.iterdir()} == first


def test_round_output_dir_accepts_a_directory_or_the_sqlite_path(tmp_path):
    assert round_output_dir(tmp_path, 7) == tmp_path / "round_007"
    ledger = tmp_path / "state.sqlite"
    ledger.write_bytes(b"")
    assert round_output_dir(ledger, 12) == tmp_path / "round_012"


def test_summary_text_mentions_the_key_facts():
    config = AnalysisConfig(elite=EliteConfig(max_size=4), success=SuccessCriteria(score_threshold=-9.5))
    text = summarize_analysis(analyze_round(build_run(SCENARIO), 2, config))
    assert "Run run_x | round 2 | target F2" in text
    assert "F2_docking_score (kcal/mol, minimize)" in text
    assert "proposed 2" in text and "docked 2 (ok 2, failed 0)" in text
    assert "Best this round: -9.800 (b1)" in text and "improved: yes" in text
    assert "Rounds since improvement: 0" in text and "Elites: 3/4" in text and "promoted: 2 (1 cross-mode)" in text
    assert "Success: 1/2 docked (50.0%)" in text
    empty = summarize_analysis(analyze_round(build_run([{**SCENARIO[0], "dock": "failed"}]), 1))
    assert "none (no successful docking yet)" in empty and "improved: n/a" in empty and "undefined" in empty


def test_cross_mode_promotions_count_only_what_this_round_discovered():
    # Round 2 re-admits a round-1 diverse molecule (its better niche-mate was displaced) while also admitting
    # its own explore molecule. Both are archive changes; only the second is a discovery of round 2.
    x, y, z = "Clc1ccccc1CCN", "Clc1ccccc1CCCN", "Fc1ccccc1CCCN"
    assert sim(x, y) > 0.5 and sim(z, y) > 0.5 and sim(z, x) < 0.5, "fixture similarities changed"
    run = build_run([
        {"id": "x", "smiles": x, "round": 1, "mode": "diverse", "pred": -7.8, "dock": -8.0},
        {"id": "y", "smiles": y, "round": 1, "mode": "local", "parent": "seedS", "pred": -8.8, "dock": -9.0},
        {"id": "z", "smiles": z, "round": 2, "mode": "explore", "pred": -9.3, "dock": -9.5}])
    elites = analyze_round(run, 2, AnalysisConfig(elite=EliteConfig(max_size=5, niche_similarity=0.5)))["elites"]
    assert {p["candidate_id"]: p["resurrected"] for p in elites["promoted"]} == {"z": False, "x": True}
    assert elites["cross_mode_promotions"] == 1



# --- cost: attempts per declared success, and every success denominator -----------------------------------------

def test_docks_per_success_divides_attempts_by_declared_successes_not_by_scored_dockings():
    config = AnalysisConfig(elite=EliteConfig(max_size=4), success=SuccessCriteria(score_threshold=-9.5))
    result = analyze_round(build_run(SCENARIO), 1, config)
    funnel, success = result["funnel"], result["success"]
    # Round 1 spent three docking slots (a3's failed); two molecules were scored and one (a2, -9.6) succeeded.
    assert funnel["docking_attempts"] == 3 and funnel["docks_per_completed_docking"] == 1.5
    assert funnel["docks_per_success"] == 3.0  # attempts per success; the old formula said 1.5 (= 1 / 0.667)
    assert success["success_rate_of_slots"] == pytest.approx(1 / 3)
    assert success["denominators"] == {"docked_ok": 2, "attempts": 3, "proposed": 4}
    assert success["success_rate_of_docked"] == 0.5 and success["success_rate_of_proposed"] == 0.25


def test_cost_per_success_is_none_without_a_success_or_a_criterion():
    entries = AnalysisConfig(elite=EliteConfig(max_size=4), success=SuccessCriteria(score_threshold=-12.0))
    nobody = analyze_round(build_run(SCENARIO), 1, entries)
    assert nobody["success"]["n_success"] == 0 and nobody["funnel"]["docks_per_success"] is None
    assert nobody["success"]["success_rate_of_slots"] == 0.0  # three slots spent, none paid off
    undefined = analyze_round(build_run(SCENARIO), 1, ELITE4)
    assert undefined["funnel"]["docks_per_success"] is None and undefined["success"]["success_rate_of_slots"] is None
    assert undefined["success"]["denominators"] == {"docked_ok": 2, "attempts": 3, "proposed": 4}


def test_success_metrics_slot_rate_and_denominators():
    entries = [{"candidate_id": "a", "score": -9.6, "parent_improvement": None, "novel": None},
               {"candidate_id": "b", "score": -9.0, "parent_improvement": None, "novel": None}]
    result = metrics.success_metrics(entries, direction="minimize", n_proposed=10, score_threshold=-9.5, n_attempts=4)
    assert result["success_rate_of_slots"] == 0.25
    assert result["denominators"] == {"docked_ok": 2, "attempts": 4, "proposed": 10}
    unknown = metrics.success_metrics(entries, direction="minimize", n_proposed=10, score_threshold=-9.5)
    assert unknown["success_rate_of_slots"] is None and unknown["denominators"]["attempts"] is None
    zero = metrics.success_metrics(entries, direction="minimize", n_proposed=10, score_threshold=-9.5, n_attempts=0)
    assert zero["success_rate_of_slots"] is None
    for bad in (-1, 1.5, True):
        with pytest.raises(ValueError):
            metrics.success_metrics(entries, direction="minimize", n_proposed=10, score_threshold=-9.5, n_attempts=bad)


# --- elite semantics --------------------------------------------------------------------------------------------

def test_elites_without_a_threshold_say_they_are_only_the_diverse_top_n():
    result = analyze_round(build_run(SCENARIO), 1, ELITE4)
    assert result["elites"]["threshold_declared"] is False
    note = next(n for n in result["notes"] if "No elite score threshold" in n)
    assert "top-4" in note and "cross_mode" in note and "threshold-qualified" in note
    declared = AnalysisConfig(elite=EliteConfig(max_size=4, score_threshold=-9.5))
    bar = analyze_round(build_run(SCENARIO), 1, declared)
    assert bar["elites"]["threshold_declared"] is True and not any("No elite score threshold" in n for n in bar["notes"])
    assert [m["candidate_id"] for m in bar["elites"]["members"]] == ["a2"]
    assert bar["analysis_config"]["elite"]["threshold_declared"] is True
    assert EliteConfig().threshold_declared is False and EliteConfig(score_threshold=0.0).threshold_declared is True


def test_elites_view_states_how_elite_is_defined_and_summarizes_progress():
    result = analyze_round(build_run(SCENARIO), 2, ELITE4)
    view = elites_view(result)
    assert view["elite_config"] == {"score_threshold": None, "threshold_declared": False, "niche_similarity": 0.7,
                                    "max_size": 4, "max_per_scaffold": None}
    assert view["per_mode"] == {"local": {"n_docked_ok": 1, "best_score": -9.8, "n_promoted_elite": 1},
                                "diverse": {"n_docked_ok": 0, "best_score": None, "n_promoted_elite": 0},
                                "explore": {"n_docked_ok": 1, "best_score": -9.1, "n_promoted_elite": 1}}
    assert view["summary"] == (
        "best_known -9.8 kcal/mol (minimize); last improvement round 2; "
        "0 rounds since improvement; 0 rounds since parent improvement; 3/4 elites"
    )
    stalled = elites_view(analyze_round(build_run(SCENARIO), 3, ELITE4))
    assert stalled["summary"] == (
        "best_known -9.8 kcal/mol (minimize); last improvement round 2; "
        "1 round since improvement; 1 round since parent improvement; 3/4 elites"
    )
    bar = AnalysisConfig(elite=EliteConfig(max_size=4, niche_similarity=0.5, max_per_scaffold=2, score_threshold=-9.5))
    configured = elites_view(analyze_round(build_run(SCENARIO), 2, bar))["elite_config"]
    assert configured == {"score_threshold": -9.5, "threshold_declared": True, "niche_similarity": 0.5, "max_size": 4,
                          "max_per_scaffold": 2}
    nothing = elites_view(analyze_round(build_run([{**SCENARIO[0], "dock": "failed"}]), 1))
    assert nothing["summary"] == "no successful docking yet; no improvement yet; 0/10 elites"
    json.dumps(nothing, allow_nan=False)


# --- seeds' known scores ---------------------------------------------------------------------------------------

def test_a_child_worse_than_its_known_seed_does_not_read_as_an_improvement_on_the_seed():
    dataset = StubDataset({SEED_SMILES: StubHit(-9.9, "exact")})  # the seed beats everything round 1 found
    result = analyze_round(build_run(SCENARIO), 1, ELITE4, dataset=dataset)
    block = result["improvement"]
    assert block["improved"] is True  # nothing had been docked before round 1
    assert block["seed_baseline"] == {"candidate_id": "seedS", "score": -9.9, "source": "dockstring_dataset"}
    assert block["delta_vs_seed_baseline"] == -0.3 and block["improved_vs_seed_baseline"] is False
    # Strategy best_so_far / best_known_f include the seed champion; best_new_f is docks only.
    assert block["best_so_far"] == {"candidate_id": "seedS", "score": -9.9}
    assert block["best_known_f"] == {"candidate_id": "seedS", "score": -9.9}
    assert block["best_new_f"] == {"candidate_id": "a2", "score": -9.6}
    # Seeds stay out of the elite archive; docked best_by_round still records a2 as the round winner.
    assert [b["best_candidate_id"] for b in block["best_by_round"]] == ["a2"]
    assert block["best_by_round"][0]["run_best_score"] == -9.9
    assert block["best_by_round"][0]["best_new_score"] == -9.6
    assert "seedS" not in {m["candidate_id"] for m in result["elites"]["members"]}
    assert any("best known seed score is -9.9" in n and "best_known_f" in n for n in result["notes"])
    assert any("only because nothing had been docked before" in n and "best_known_f" in n
               for n in result["notes"])
    # Strategy RSI uses the seed champion: newly docked -9.6 does not beat -9.9.
    assert block["rounds_since_improvement"] == 1
    assert block["rounds_since_new_best"] == 0
    assert block["last_improvement_round"] == 0
    better = analyze_round(build_run(SCENARIO), 1, ELITE4, dataset=StubDataset({SEED_SMILES: StubHit(-8.0)}))
    assert better["improvement"]["delta_vs_seed_baseline"] == 1.6
    assert better["improvement"]["improved_vs_seed_baseline"] is True


def test_seed_baseline_is_absent_without_known_scores_and_the_first_improvement_note_stays_honest():
    first = analyze_round(build_run(SCENARIO), 1, ELITE4)
    block = first["improvement"]
    assert block["seed_baseline"] is None and block["delta_vs_seed_baseline"] is None
    assert block["improved_vs_seed_baseline"] is None
    assert not any("best known seed score" in n for n in first["notes"])
    assert any(n.endswith("so there was nothing to beat.") for n in first["notes"])
    second = analyze_round(build_run(SCENARIO), 2, ELITE4)
    assert not any("nothing had been docked before" in n for n in second["notes"])  # a real comparison exists
    empty = analyze_round(build_run([{**SCENARIO[0], "dock": "failed"}]), 1,
                          dataset=StubDataset({SEED_SMILES: StubHit(-8.0)}))
    assert empty["improvement"]["seed_baseline"]["score"] == -8.0 and empty["improvement"]["delta_vs_seed_baseline"] is None
    assert empty["improvement"]["improved_vs_seed_baseline"] is None


def test_the_best_seed_baseline_wins_and_ties_go_to_the_lower_id():
    seeds = (("seedB", SEED_SMILES), ("seedA", SULFONAMIDE), ("seedC", CAFFEINE))
    dataset = StubDataset({SEED_SMILES: StubHit(-8.0), SULFONAMIDE: StubHit(-9.0), CAFFEINE: StubHit(-9.0)})
    result = analyze_round(build_run(SCENARIO, seeds=seeds), 1, ELITE4, dataset=dataset)
    # Two seeds share the best score; the lower candidate ID is reported, and all three are recorded.
    assert result["improvement"]["seed_baseline"] == {"candidate_id": "seedA", "score": -9.0, "source": "dockstring_dataset"}
    assert [b["candidate_id"] for b in result["analysis_config"]["seed_baselines"]] == ["seedA", "seedB", "seedC"]


def test_known_scores_resolve_before_the_dataset_and_are_canonicalized():
    known = {"c1ccccc1NC(=O)c1ccc(OC)cc1": -8.0}  # the seed, spelled differently from the ledger's canonical form
    dataset = StubDataset({SEED_SMILES: StubHit(-5.0)})
    result = analyze_round(build_run(SCENARIO), 1, ELITE4, dataset=dataset, known_scores=known)
    a1 = next(e for e in result["ranking"] if e["candidate_id"] == "a1")
    assert a1["baseline_score"] == -8.0 and a1["baseline_source"] == "dockstring_dataset"
    assert a1["parent_improvement"] == 1.0
    assert dataset.lookups == []  # the known score answered, so the dataset was not consulted
    assert result["improvement"]["seed_baseline"] == {"candidate_id": "seedS", "score": -8.0,
                                                      "source": "dockstring_dataset"}
    assert result["dockstring"]["known_scores_used"] is True and any("different seed" in n for n in result["notes"])
    only_known = analyze_round(build_run(SCENARIO), 1, ELITE4, known_scores=known)
    assert only_known["dockstring"]["dataset_used"] is False and only_known["dockstring"]["baseline_note"]
    assert only_known["parent_improvement"]["by_baseline_source"]["dockstring_dataset"]["n"] == 1
    # An in-run docking of the parent still wins over any known score for the same molecule.
    in_run = analyze_round(build_run(SCENARIO), 2, ELITE4, known_scores={canon(A): -4.0})
    b1 = next(e for e in in_run["ranking"] if e["candidate_id"] == "b1")
    assert b1["baseline_score"] == -9.0 and b1["baseline_source"] == "docked_in_run"


def test_known_scores_need_the_dataset_scale_and_are_skipped_with_a_note_otherwise():
    entries = [{"id": "x1", "smiles": A, "round": 1, "mode": "local", "parent": "seedS", "pred": 6.5, "dock": 7.0}]
    run = build_run(entries, direction="maximize", units="pIC50", endpoint="pIC50_model")
    result = analyze_round(run, 1, ELITE4, known_scores={canon(SEED_SMILES): -8.5})
    assert result["ranking"][0]["baseline_source"] is None and result["improvement"]["seed_baseline"] is None
    assert any("seed scores were not used" in n and "pIC50" in n for n in result["notes"])
    assert result["dockstring"]["known_scores_used"] is False
    assert result["analysis_config"]["known_scores"]["used"] is False


def test_known_scores_are_validated():
    run = build_run(SCENARIO)
    for bad in ({"not a smiles": -1.0}, {canon(A): math.nan}, {canon(A): math.inf}, {canon(A): "x"}, {canon(A): True},
                {1: -1.0}, [(canon(A), -1.0)]):
        with pytest.raises(ValueError):
            analyze_round(run, 1, ELITE4, known_scores=bad)
    assert analyze_round(run, 1, ELITE4, known_scores={})["analysis_config"]["known_scores"] is None


def test_seeds_added_by_a_later_round_do_not_change_an_earlier_analysis():
    paracetamol = "CC(=O)Nc1ccc(O)cc1"
    run = build_run(SCENARIO, seeds=(("seedS", SEED_SMILES), ("seedL", paracetamol)),
                    configs={1: {"seeds": [SEED_SMILES]}, 3: {"seeds": [SEED_SMILES, paracetamol]}})
    dataset = StubDataset({SEED_SMILES: StubHit(-8.0), paracetamol: StubHit(-9.9)})
    early = analyze_round(run, 2, ELITE4, dataset=dataset)
    assert early["improvement"]["seed_baseline"]["candidate_id"] == "seedS"
    assert early["similarity"]["n_seeds"] == 1 and {e["nearest_seed_id"] for e in early["ranking"]} == {"seedS"}
    later = analyze_round(run, 3, ELITE4, dataset=dataset)
    assert later["improvement"]["seed_baseline"]["candidate_id"] == "seedL" and later["similarity"]["n_seeds"] == 2
    only_early_seed = build_run(SCENARIO, seeds=(("seedS", SEED_SMILES),),
                                configs={1: {"seeds": [SEED_SMILES]}})
    assert analyze_round(only_early_seed, 2, ELITE4, dataset=dataset) == early  # the analysis as it was known then


# --- similarity -------------------------------------------------------------------------------------------------

def test_ranking_rows_carry_parent_and_seed_similarity_and_the_hypothesis():
    result = analyze_round(build_run(SCENARIO), 2, ELITE4)
    b1, b2 = result["ranking"]
    assert b1["parent_smiles"] == canon(A) and b1["hypothesis"] == "h"
    assert b1["parent_similarity"] == pytest.approx(sim(A_F, A), abs=1e-6)
    assert b1["nearest_seed_id"] == "seedS"
    assert b1["nearest_seed_similarity"] == pytest.approx(sim(A_F, SEED_SMILES), abs=1e-6)
    assert b2["parent_id"] is None and b2["parent_smiles"] is None and b2["parent_similarity"] is None
    assert b2["nearest_seed_similarity"] == pytest.approx(sim(INDOLE_ACID, SEED_SMILES), abs=1e-6)
    block = result["similarity"]
    assert block["n_docked_ok"] == 2 and block["n_seeds"] == 1 and block["fingerprint"] == FP.signature()
    parent = block["parent_similarity"]
    assert parent["overall"] == {"n": 1, "mean": b1["parent_similarity"], "min": b1["parent_similarity"],
                                 "max": b1["parent_similarity"]}
    assert parent["by_mode"]["local"]["n"] == 1 and parent["by_mode"]["explore"] == {
        "n": 0, "mean": None, "min": None, "max": None}
    seed = block["nearest_seed_similarity"]
    low, high = sorted((b1["nearest_seed_similarity"], b2["nearest_seed_similarity"]))
    assert seed["overall"]["n"] == 2 and seed["overall"]["min"] == low and seed["overall"]["max"] == high
    assert seed["overall"]["mean"] == pytest.approx((low + high) / 2, abs=1e-6)
    assert seed["by_mode"]["explore"]["n"] == 1 and seed["by_mode"]["diverse"]["n"] == 0
    json.dumps(result, allow_nan=False)


def test_nearest_seed_is_the_most_similar_seed_with_ties_going_to_the_first():
    seeds = (("seedS", SEED_SMILES), ("seedT", INDOLE_ACID), ("seedU", INDOLE_ACID))
    entries = [{"id": "n1", "smiles": "OC(=O)CCc1c[nH]c2cc(C)ccc12", "round": 1, "mode": "explore", "pred": -8.0,
                "dock": -9.0}]
    result = analyze_round(build_run(entries, seeds=seeds), 1, ELITE4)
    (row,) = result["ranking"]
    assert row["nearest_seed_id"] == "seedT"  # seedT and seedU are the same molecule; the first ID wins
    assert row["nearest_seed_similarity"] == pytest.approx(sim(entries[0]["smiles"], INDOLE_ACID), abs=1e-6)


def test_similarity_is_empty_not_fabricated_without_seeds_or_parents():
    entries = [{"id": "n1", "smiles": A, "round": 1, "mode": "explore", "pred": -8.0, "dock": -9.0}]
    result = analyze_round(build_run(entries, seeds=()), 1, ELITE4)
    (row,) = result["ranking"]
    assert row["nearest_seed_id"] is None and row["nearest_seed_similarity"] is None
    assert row["parent_similarity"] is None and row["parent_smiles"] is None
    empty = {"n": 0, "mean": None, "min": None, "max": None}
    assert result["similarity"]["n_seeds"] == 0
    assert result["similarity"]["nearest_seed_similarity"]["overall"] == empty
    assert result["similarity"]["parent_similarity"]["overall"] == empty


def test_hypothesis_is_truncated_and_only_a_string_is_kept():
    run = build_run(SCENARIO)
    first, second = run.rounds[1]["rows"][0], run.rounds[1]["rows"][1]
    first["proposal"]["hypothesis"] = "x" * 600
    second["proposal"]["hypothesis"] = ["not", "text"]
    by_id = {e["candidate_id"]: e for e in analyze_round(run, 1, ELITE4)["ranking"]}
    assert by_id["a1"]["hypothesis"] == "x" * 500 and by_id["a2"]["hypothesis"] is None
    run.rounds[1]["rows"][1]["proposal"] = "garbage"
    assert {e["candidate_id"]: e["hypothesis"] for e in analyze_round(run, 1, ELITE4)["ranking"]}["a2"] is None


def test_similarity_metrics_hand_computed_and_validated():
    entries = [{"mode": "local", "parent_similarity": 0.8, "nearest_seed_similarity": 0.8},
               {"mode": "local", "parent_similarity": 0.6, "nearest_seed_similarity": None},
               {"mode": "explore", "parent_similarity": None, "nearest_seed_similarity": 0.2}]
    result = metrics.similarity_metrics(entries)
    assert result["n_docked_ok"] == 3
    assert result["parent_similarity"]["overall"] == {"n": 2, "mean": 0.7, "min": 0.6, "max": 0.8}
    assert result["parent_similarity"]["by_mode"]["local"] == {"n": 2, "mean": 0.7, "min": 0.6, "max": 0.8}
    assert result["nearest_seed_similarity"]["by_mode"]["explore"] == {"n": 1, "mean": 0.2, "min": 0.2, "max": 0.2}
    assert list(result["parent_similarity"]["by_mode"]) == ["local", "diverse", "explore"]
    assert "unknown" in metrics.similarity_metrics([{"mode": "unknown", "parent_similarity": None,
                                                     "nearest_seed_similarity": None}])["parent_similarity"]["by_mode"]
    for bad in ({"mode": "local", "parent_similarity": 1.5}, {"mode": "local", "parent_similarity": math.nan},
                {"mode": "weird", "parent_similarity": 0.5}):
        with pytest.raises(ValueError):
            metrics.similarity_metrics([bad])


# --- parent improvement is not one pool ------------------------------------------------------------------------

MIXED = [
    {"id": "a1", "smiles": A, "round": 1, "mode": "local", "parent": "seedS", "pred": -8.5, "dock": -9.0},
    {"id": "m1", "smiles": A_F, "round": 2, "mode": "local", "parent": "a1", "pred": -9.4, "dock": -9.8},
    {"id": "m2", "smiles": SULFONAMIDE, "round": 2, "mode": "local", "parent": "seedS", "pred": -8.0, "dock": -8.2},
    {"id": "m3", "smiles": INDOLE_ACID, "round": 2, "mode": "explore", "pred": -8.0, "dock": -9.1},
]
SEED_AT_MINUS_8 = {SEED_SMILES: StubHit(-8.0, "exact")}


def test_parent_improvement_is_reported_separately_per_baseline_source():
    result = analyze_round(build_run(MIXED), 2, ELITE4, dataset=StubDataset(SEED_AT_MINUS_8))
    parent = result["parent_improvement"]
    by_source = parent["by_baseline_source"]
    # m1 beat its in-run parent by 0.8 (a1 at -9.0); m2 beat a dataset baseline by only 0.2; m3 has no parent.
    assert by_source["docked_in_run"] == {"n": 1, "n_improved": 1, "fraction_improved": 1.0, "mean": 0.8,
                                          "median": 0.8, "best": 0.8, "best_candidate_id": "m1"}
    assert by_source["dockstring_dataset"] == {"n": 1, "n_improved": 1, "fraction_improved": 1.0, "mean": 0.2,
                                               "median": 0.2, "best": 0.2, "best_candidate_id": "m2"}
    assert by_source["none"] == {"n": 1} and parent["sources_mixed"] is True
    assert parent["n_with_baseline"] == 2 and parent["mean"] == 0.5  # the pooled number still exists
    local = result["per_mode"]["local"]
    assert local["n_with_baseline"] == 2 and local["baseline_source_mix"] == {
        "docked_in_run": 1, "dockstring_dataset": 1, "none": 0}
    explore = result["per_mode"]["explore"]
    assert explore["n_with_baseline"] == 0 and explore["baseline_source_mix"]["none"] == 1
    by_best = {row["best_candidate_id"]: row for row in result["per_scaffold"]}
    assert (by_best["m1"]["n_with_baseline"], by_best["m1"]["mean_parent_improvement"]) == (1, 0.8)
    assert (by_best["m2"]["n_with_baseline"], by_best["m2"]["mean_parent_improvement"]) == (1, 0.2)
    assert (by_best["m3"]["n_with_baseline"], by_best["m3"]["mean_parent_improvement"]) == (0, None)


def test_parent_improvement_metrics_only_one_source_is_not_mixed():
    items = [{"candidate_id": "a", "mode": "local", "delta": -0.2, "baseline_source": "dockstring_dataset"}]
    result = metrics.parent_improvement_metrics(items)
    assert result["sources_mixed"] is False
    assert result["by_baseline_source"]["dockstring_dataset"]["fraction_improved"] == 0.0
    assert result["by_baseline_source"]["docked_in_run"] == {
        "n": 0, "n_improved": 0, "fraction_improved": None, "mean": None, "median": None, "best": None,
        "best_candidate_id": None}


def test_success_can_insist_on_in_run_baselines_only():
    run = build_run(MIXED)
    dataset = StubDataset(SEED_AT_MINUS_8)

    def successes(sources, round_id=2):
        config = AnalysisConfig(elite=EliteConfig(max_size=4), success=SuccessCriteria(
            require_parent_improvement=True, baseline_sources=sources))
        return analyze_round(run, round_id, config, dataset=dataset)["success"]
    both = successes(("docked_in_run", "dockstring_dataset"))
    assert both["successful_candidate_ids"] == ["m1", "m2"] and both["n_without_usable_baseline"] == 1
    in_run = successes(("docked_in_run",))
    assert in_run["successful_candidate_ids"] == ["m1"] and in_run["n_without_usable_baseline"] == 2
    assert in_run["criteria"]["baseline_sources"] == ["docked_in_run"]
    assert successes(("dockstring_dataset",))["successful_candidate_ids"] == ["m2"]
    partial = analyze_round(run, 2, AnalysisConfig(success=SuccessCriteria(
        require_parent_improvement=True, baseline_sources=("docked_in_run",))), dataset=dataset)
    assert any("2 of 3 docked molecule(s) have no usable parent baseline" in n for n in partial["notes"])
    # The deltas themselves are still reported for every baseline that exists.
    assert {e["candidate_id"]: e["parent_improvement"] for e in partial["ranking"]} == {"m1": 0.8, "m2": 0.2, "m3": None}


def test_success_is_undefined_when_parent_improvement_is_required_but_nobody_has_a_baseline():
    config = AnalysisConfig(elite=EliteConfig(max_size=4), success=SuccessCriteria(require_parent_improvement=True))
    result = analyze_round(build_run(SCENARIO), 1, config)  # round 1's parent is the undocked seed
    success = result["success"]
    assert success["defined"] is False and "usable parent baseline" in success["reason"]
    assert success["n_success"] is None and success["successful_candidate_ids"] == []
    assert success["success_rate_of_docked"] is None and success["success_rate_of_slots"] is None
    assert success["success_rate_of_proposed"] is None and success["n_without_usable_baseline"] == 2
    assert result["funnel"]["docks_per_success"] is None
    assert all(card["success_rate_of_docked"] is None for card in result["per_mode"].values())
    note = next(n for n in result["notes"] if n.startswith("Success is undefined"))
    assert "all 2 docked molecule(s) lack a usable parent baseline" in note
    assert not any("no endpoint criterion" in n for n in result["notes"])
    assert "undefined (parent improvement is required" in summarize_analysis(result)
    # With only a dataset baseline available, in-run-only success is undefined as well.
    dataset_only = AnalysisConfig(elite=EliteConfig(max_size=4), success=SuccessCriteria(
        require_parent_improvement=True, baseline_sources=("docked_in_run",)))
    undefined = analyze_round(build_run(SCENARIO), 1, dataset_only, dataset=StubDataset(SEED_AT_MINUS_8))
    assert undefined["success"]["defined"] is False
    assert undefined["ranking"][1]["baseline_source"] == "dockstring_dataset"  # reported, just not usable for success
    # A required parent improvement with a declared score bar is undefined too: the conjunction cannot be assessed.
    both = AnalysisConfig(elite=EliteConfig(max_size=4), success=SuccessCriteria(
        score_threshold=-9.0, require_parent_improvement=True))
    assert analyze_round(build_run(SCENARIO), 1, both)["success"]["defined"] is False
    # No docked molecule at all is not "no usable baseline": there is simply nothing to rate.
    nothing = analyze_round(build_run([{**SCENARIO[0], "dock": "failed"}]), 1, config)["success"]
    assert nothing["defined"] is True and nothing["n_success"] == 0 and nothing["success_rate_of_docked"] is None


def test_success_notes_how_many_molecules_lack_a_baseline_when_some_do():
    config = AnalysisConfig(elite=EliteConfig(max_size=4), success=SuccessCriteria(require_parent_improvement=True))
    result = analyze_round(build_run(SCENARIO), 2, config)
    assert result["success"]["defined"] is True and result["success"]["n_without_usable_baseline"] == 1
    assert any("1 of 2 docked molecule(s) have no usable parent baseline" in n for n in result["notes"])


def test_success_criteria_baseline_sources_are_validated_and_ordered():
    assert SuccessCriteria().baseline_sources == ("docked_in_run", "dockstring_dataset")
    assert SuccessCriteria(baseline_sources=["dockstring_dataset", "docked_in_run"]).baseline_sources == (
        "docked_in_run", "dockstring_dataset")
    assert SuccessCriteria(baseline_sources=("docked_in_run",)).to_dict()["baseline_sources"] == ["docked_in_run"]
    for bad in ((), [], "docked_in_run", ("guess",), ("docked_in_run", "guess"), None, 3):
        with pytest.raises(ValueError):
            SuccessCriteria(baseline_sources=bad)
    with pytest.raises(ValueError):
        metrics.success_metrics([], direction=None, n_proposed=0, score_threshold=-9.0, baseline_sources=("guess",))


def test_success_metrics_parent_improvement_filters_by_baseline_source():
    entries = [{"candidate_id": "a", "score": -9.0, "parent_improvement": 0.5, "baseline_source": "docked_in_run",
                "novel": None},
               {"candidate_id": "b", "score": -9.0, "parent_improvement": 0.5, "baseline_source": "dockstring_dataset",
                "novel": None}]
    kwargs = dict(direction="minimize", n_proposed=2, require_parent_improvement=True)
    assert metrics.success_metrics(entries, **kwargs)["successful_candidate_ids"] == ["a", "b"]  # no filter given
    assert metrics.success_metrics(entries, baseline_sources=("docked_in_run",), **kwargs)[
        "successful_candidate_ids"] == ["a"]
    only_dataset = metrics.success_metrics(entries[1:], baseline_sources=("docked_in_run",), **kwargs)
    assert only_dataset["defined"] is False and only_dataset["n_without_usable_baseline"] == 1


# --- honesty and robustness ------------------------------------------------------------------------------------

def test_valid_unique_novelty_counts_reference_members_the_docked_populations_cannot_show():
    extra = {1: [bare_row(ASPIRIN, "filtered", eligible=False),  # a reference member the controller filtered out
                 bare_row(SALICYLIC, "eligible", eligible=True)]}
    reference = ReferenceSet([ASPIRIN, A_F])
    result = analyze_round(build_run(SCENARIO, extra_rows=extra), 1, ELITE4, reference=reference)
    unique = result["novelty"]["valid_unique"]
    # Round 1 proposed six distinct valid molecules (a1-a4, aspirin, salicylic acid) and one is in the reference.
    assert (unique["n"], unique["n_known_in_reference"], unique["fraction_known"]) == (6, 1, 1 / 6)
    assert unique["available"] is True and "filtered" in unique["population"]
    docked = result["novelty"]["docked_this_round"]
    assert docked["fraction_novel_exact"] == 1.0 and "docked successfully" in docked["population"]
    assert "surrogate prediction" in result["novelty"]["predicted_population"]["population"]
    without = analyze_round(build_run(SCENARIO, extra_rows=extra), 1, ELITE4)["novelty"]["valid_unique"]
    assert without["n"] == 6 and without["available"] is False
    assert without["n_known_in_reference"] is None and without["fraction_known"] is None
    empty = analyze_round(build_run(SCENARIO), 1, ELITE4, reference=ReferenceSet())["novelty"]["valid_unique"]
    assert empty["available"] is False and empty["fraction_known"] is None
    assert metrics.valid_unique_novelty([], reference)["fraction_known"] is None


def test_surrogate_agreement_says_whom_it_was_computed_on_and_when_spearman_is_unreliable():
    agreement = analyze_round(build_run(SCENARIO), 2, ELITE4)["surrogate_agreement"]
    assert agreement["population"] == "selected top-k that were docked (not the full scored pool)"
    assert agreement["selection_biased"] is True and agreement["spearman_reliable"] is False
    assert agreement["run_to_date"]["population"] == agreement["population"]
    assert agreement["run_to_date"]["selection_biased"] is True and agreement["run_to_date"]["n"] == 4
    assert agreement["run_to_date"]["spearman"] == 1.0 and agreement["run_to_date"]["spearman_reliable"] is False


def test_spearman_is_reliable_only_with_enough_pairs_and_a_defined_value():
    def pairs(count, docked=lambda i: -9.0 - 0.1 * i):
        return [(-8.0 - 0.1 * i, docked(i), "minimize", "minimize", True) for i in range(count)]
    seven = metrics.surrogate_agreement(pairs(7))
    assert seven["spearman"] == 1.0 and seven["spearman_reliable"] is False
    eight = metrics.surrogate_agreement(pairs(8))
    assert eight["spearman"] == 1.0 and eight["spearman_reliable"] is True
    constant = metrics.surrogate_agreement(pairs(8, docked=lambda i: -9.0))
    assert constant["spearman"] is None and constant["spearman_reliable"] is False


def test_analysis_config_records_exactly_what_was_used():
    reference = ReferenceSet([A_F], label="known_ref")
    config = AnalysisConfig(
        elite=EliteConfig(max_size=4, score_threshold=-9.0),
        success=SuccessCriteria(score_threshold=-9.5, require_parent_improvement=True, baseline_sources=("docked_in_run",)),
        improvement_epsilon=0.1, top_scaffolds=3, novelty_similarity_threshold=0.9)
    result = analyze_round(build_run(SCENARIO), 2, config, reference=reference,
                           dataset=StubDataset({SEED_SMILES: StubHit(-8.5)}), known_scores={canon(CAFFEINE): -7.0})
    used = result["analysis_config"]
    assert used["elite"] == {"max_size": 4, "niche_similarity": 0.7, "max_per_scaffold": None, "score_threshold": -9.0,
                             "threshold_declared": True}
    assert used["success"] == config.success.to_dict() and used["improvement_epsilon"] == 0.1
    assert used["top_scaffolds"] == 3 and used["novelty_similarity_threshold"] == 0.9
    assert used["reference"] == {"label": "known_ref", "size": 1}
    assert used["dataset"]["backend"] == "stub" and used["dataset_used"] is True
    assert used["known_scores"]["n"] == 1 and used["known_scores"]["used"] is True
    assert len(used["known_scores"]["sha256"]) == 64 and used["fingerprint"] == FP.signature()
    assert used["seed_baselines"] == [{"candidate_id": "seedS", "score": -8.5, "source": "dockstring_dataset"}]
    plain = analyze_round(build_run(SCENARIO), 1, ELITE4)["analysis_config"]
    assert plain["reference"] is None and plain["dataset"] is None and plain["dataset_used"] is False
    assert plain["known_scores"] is None and plain["seed_baselines"] == []
    assert plain["elite"]["threshold_declared"] is False and plain["success"]["score_threshold"] is None
    same = analyze_round(build_run(SCENARIO), 2, config, known_scores={canon(CAFFEINE): -7.0})["analysis_config"]
    other = analyze_round(build_run(SCENARIO), 2, config, known_scores={canon(CAFFEINE): -7.5})["analysis_config"]
    assert same["known_scores"]["sha256"] != other["known_scores"]["sha256"]


def test_cost_block_comes_from_the_stored_round_summary():
    summary = {"generation_usage": {"api_calls": 3, "tokens": {"total_tokens": 1234}}, "compute_seconds_recorded": 12.5,
               "budget": {"limit": 10, "used": 3, "remaining": 7, "unit": "docking_attempts"}, "counts": {}}
    run = build_run(SCENARIO, summaries={1: summary})
    assert analyze_round(run, 1, ELITE4)["cost"] == {
        "generation_usage": {"api_calls": 3, "tokens": {"total_tokens": 1234}}, "compute_seconds_recorded": 12.5,
        "docking_attempts_this_round": 3, "budget": {"limit": 10, "used": 3, "remaining": 7, "unit": "docking_attempts"}}
    assert analyze_round(run, 2, ELITE4)["cost"] is None  # round 2 has no stored summary
    odd = build_run(SCENARIO, summaries={1: {"generation_usage": {"tokens": math.inf, "ok": 1},
                                             "compute_seconds_recorded": math.nan, "budget": ["x", math.nan]}})
    cost = analyze_round(odd, 1, ELITE4)["cost"]
    assert cost["generation_usage"] == {"tokens": None, "ok": 1} and cost["compute_seconds_recorded"] is None
    assert cost["budget"] == ["x", None]
    assert analyze_round(build_run(SCENARIO, summaries={1: "not a dict"}), 1, ELITE4)["cost"] is None
    bare = analyze_round(build_run(SCENARIO, summaries={1: {}}), 1, ELITE4)["cost"]
    assert bare == {"generation_usage": None, "compute_seconds_recorded": None, "docking_attempts_this_round": 3,
                    "budget": None}


def csv_row(**cells):
    return {"rank": 1, "candidate_id": "m", "smiles": "CCO", "score": -9.8, "parent_improvement": -0.3, **cells}


def test_ranking_csv_neutralizes_text_cells_a_spreadsheet_would_run_as_formulas():
    hypotheses = ["=HYPERLINK(\"http://evil\",\"x\")", "+1+1", "-2+3", "@SUM(A1:A9)", "\tTABBED", "\rRETURNED"]
    text = render_ranking_csv({"ranking": [csv_row(hypothesis=h) for h in hypotheses]})
    rows = list(csv.DictReader(io.StringIO(text)))
    assert [row["hypothesis"] for row in rows] == ["'" + h for h in hypotheses]
    ordinary = list(csv.DictReader(io.StringIO(render_ranking_csv({"ranking": [csv_row(
        hypothesis="Replace Cl with F", parent_smiles="=CC", candidate_id="-x")]}))))[0]
    assert ordinary["hypothesis"] == "Replace Cl with F"  # nothing else is altered
    assert ordinary["parent_smiles"] == "'=CC" and ordinary["candidate_id"] == "'-x"
    # Numbers are numbers, not text, so a negative score is not mistaken for a formula and gets no apostrophe.
    assert (rows[0]["score"], rows[0]["parent_improvement"]) == ("-9.8", "-0.3")
    assert not any(cell.startswith("'") for cell in (rows[0]["rank"], rows[0]["smiles"]))


def test_connectivity_only_dataset_matches_are_counted_in_the_notes():
    dataset = StubDataset({SEED_SMILES: StubHit(-8.5, "connectivity")})
    first = analyze_round(build_run(SCENARIO), 1, ELITE4, dataset=dataset)
    expected = ("1 parent(s) matched the DOCKSTRING dataset only by connectivity (stereo/isomer differ) and were "
                "not used as baselines")
    assert expected in first["notes"]
    assert first["improvement"]["seed_baseline"] is None  # a connectivity-only match is no baseline for the seed either
    assert not any("seed(s) matched" in n for n in first["notes"])  # the seed is the parent: counted once
    # In round 2 the seed is nobody's parent, so it is reported as a seed.
    second = analyze_round(build_run(SCENARIO), 2, ELITE4, dataset=dataset)
    assert not any("parent(s) matched" in n for n in second["notes"])
    assert any(n.startswith("1 seed(s) matched the DOCKSTRING dataset only by connectivity") for n in second["notes"])
    exact = analyze_round(build_run(SCENARIO), 1, ELITE4, dataset=StubDataset({SEED_SMILES: StubHit(-8.5, "exact")}))
    assert not any("only by connectivity" in n for n in exact["notes"])


# --- loading known scores and dataset thresholds ----------------------------------------------------------------

def write_json(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def test_load_known_scores_reads_the_seeds_portfolio_and_plain_maps(tmp_path):
    portfolio = {"schema_version": 1, "target": "F2", "dataset": {"units": "kcal/mol"}, "warnings": [],
                 "roles": {"elite": [{"smiles": "c1ccccc1NC(=O)c1ccc(OC)cc1", "score": -10.4, "role": "elite"}],
                           "diverse": [{"smiles": SULFONAMIDE, "score": -9.1, "role": "diverse"}]}}
    path = write_json(tmp_path / "seeds.json", portfolio)
    expected = {canon(SEED_SMILES): -10.4, canon(SULFONAMIDE): -9.1}
    assert load_known_scores(path) == expected
    assert load_known_scores(path, target="F2") == expected and load_known_scores(str(path)) == expected
    plain = write_json(tmp_path / "plain.json", {"c1ccccc1NC(=O)c1ccc(OC)cc1": -8, SULFONAMIDE: -9.5})
    assert load_known_scores(plain) == {canon(SEED_SMILES): -8.0, canon(SULFONAMIDE): -9.5}
    duplicate = write_json(tmp_path / "dup.json", {SEED_SMILES: -9.0, "c1ccccc1NC(=O)c1ccc(OC)cc1": -9.5})
    assert load_known_scores(duplicate) == {canon(SEED_SMILES): -9.5}  # the better (lower) score is kept
    unnamed = write_json(tmp_path / "no_target.json", {"roles": {"elite": [{"smiles": A, "score": -9.0}]}})
    assert load_known_scores(unnamed, target="DRD2") == {canon(A): -9.0}  # a file that names no target is not refused


def test_load_known_scores_refuses_another_targets_scores(tmp_path):
    path = write_json(tmp_path / "seeds.json", {"target": "F2", "roles": {"elite": [{"smiles": A, "score": -9.0}]}})
    with pytest.raises(ValueError, match="target F2.*target is DRD2"):
        load_known_scores(path, target="DRD2")


def test_load_known_scores_rejects_bad_files_with_a_short_message(tmp_path):
    def bad(name, content):
        path = tmp_path / name
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return path
    cases = {
        "missing": tmp_path / "nowhere.json",
        "not_json": bad("not_json.json", "{oops"),
        "binary": bad("binary.json", b"\xff\xfe\x00\x01 not utf-8 \x80"),
        "list": bad("list.json", "[1, 2]"),
        "nan": bad("nan.json", '{"CCO": NaN}'),
        "infinity": bad("inf.json", '{"CCO": Infinity}'),
        "text_score": bad("text.json", '{"CCO": "low"}'),
        "bool_score": bad("bool.json", '{"CCO": true}'),
        "bad_smiles": bad("smiles.json", '{"not a molecule": -9.0}'),
        "empty": bad("empty.json", "{}"),
        "empty_roles": bad("empty_roles.json", '{"roles": {"elite": [], "diverse": []}}'),
        "roles_not_dict": bad("roles.json", '{"roles": []}'),
        "roles_not_lists": bad("roles2.json", '{"roles": {"elite": 3}}'),
        "role_entry_not_dict": bad("roles3.json", '{"roles": {"elite": ["CCO"]}}'),
        "entry_without_score": bad("roles4.json", '{"roles": {"elite": [{"smiles": "CCO"}]}}'),
        "deeply_nested": bad("deep.json", "[" * 100000),
        "directory": tmp_path,
    }
    for name, path in cases.items():
        with pytest.raises(ValueError) as caught:
            load_known_scores(path)
        message = str(caught.value)
        assert message and "\n" not in message and len(message) < 120, (name, message)


def test_dataset_threshold_turns_a_top_fraction_into_a_bar_only_on_a_compatible_endpoint():
    dataset = StubDataset({})
    kcal = {"endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize"}
    assert dataset_threshold(dataset, 0.01, endpoint=kcal, target="F2") == pytest.approx(-9.01)
    assert dataset_threshold(dataset, 0.25, endpoint=None, target=None) == -9.25  # nothing docked yet: no conflict
    for endpoint, target in (({"endpoint": "p", "units": "pIC50", "direction": "maximize"}, "F2"), (kcal, "DRD2")):
        with pytest.raises(ValueError, match="differ from this run's endpoint"):
            dataset_threshold(dataset, 0.01, endpoint=endpoint, target=target)
    with pytest.raises(ValueError):
        dataset_threshold(None, 0.01, endpoint=kcal, target="F2")
