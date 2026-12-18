"""PortfolioSelector: potency + diversity + novelty selection with caps, exclusions, and per-mode quotas.

Real RDKit molecules throughout. Expected values are worked out by hand from the specified
formulas; similarities come from the (separately tested) Fingerprinter, never from the selector.
"""
from fractions import Fraction
import hashlib
import itertools
import json
import math
from pathlib import Path
import random
import re
import time

import pytest
from rdkit.Chem import rdDistGeom

from docking_selection import selector as selector_module
from docking_selection.dockability import DockabilityChecker
from docking_selection.fingerprints import Fingerprinter, FingerprintSpec, tanimoto
from docking_selection.reference_set import ReferenceSet
from docking_selection.selector import PortfolioSelector, SelectionConfig, allocate_quotas

FP = Fingerprinter()
MOLS = {
    "aspirin": "CC(=O)Oc1ccccc1C(=O)O", "paracetamol": "CC(=O)Nc1ccc(O)cc1", "ibuprofen": "CC(C)Cc1ccc(C(C)C(=O)O)cc1",
    "naproxen": "COc1ccc2cc(C(C)C(=O)O)ccc2c1", "caffeine": "Cn1cnc2c1c(=O)n(C)c(=O)n2C",
    "diazepam": "CN1C(=O)CN=C(c2ccccc2)c2cc(Cl)ccc21", "nicotine": "CN1CCCC1c1cccnc1",
    "metformin": "CN(C)C(=N)NC(=N)N", "lidocaine": "CCN(CC)CC(=O)Nc1c(C)cccc1C",
    "propranolol": "CC(C)NCC(O)COc1cccc2ccccc12", "sulfanilamide": "Nc1ccc(S(N)(=O)=O)cc1",
    "amidine": "N=C(N)c1ccc(CNC(=O)C2CCCN2)cc1", "toluidine": "Nc1ccc(C)cc1", "ethylaniline": "Nc1ccc(CC)cc1",
    "xylidine": "Nc1ccc(C)c(C)c1", "indole": "c1ccc2[nH]ccc2c1", "methylindole": "Cc1cc2ccccc2[nH]1",
    "thiophenamide": "NC(=O)c1cccs1", "naphthol": "Oc1cccc2ccccc12", "cyclopentanamide": "NC(=O)C1CCCC1",
    "guanidine": "NC(=N)N", "ethanolamine": "NCCO"}
BENZENE = "C1CCCCC1"  # generic Bemis-Murcko scaffold of every single-benzene-ring molecule above
# Six single-benzene-ring molecules (one generic scaffold) that are pairwise dissimilar: a series of local analogs.
SERIES = ["aspirin", "paracetamol", "ibuprofen", "lidocaine", "sulfanilamide", "toluidine"]
# 31 heavy atoms, stereo-specified, impossible to embed: RDKit needs 28-48 s to give up unless it is told to stop.
SLOW_UNEMBEDDABLE = "C1=C2CC[C@@H]1C[C@@H]2CC1=C2CC[C@@H]1C[C@@H]2CC1=C2CC[C@@H]1C[C@@H]2CC1=C2CCC1CC2"
ALL_MODES = ("local", "diverse", "explore", "unknown")
REASON_FORMAT = re.compile(
    r"^portfolio_v1 \| mode=(local|diverse|explore|unknown) \| predicted=-?\d+\.\d{3} \S+ \(pool rank \d+/\d+\) \| "
    r"utility=-?\d+\.\d{3} \| novelty=(\d\.\d{2}|n/a) \| nearest_selected=(\d\.\d{2}|n/a) \| slot=\d+/\d+"
    r"( \| epsilon=scaffold_cap)?$")


def sim(a, b):
    return tanimoto(FP.fingerprint(FP.canonical(a)), FP.fingerprint(FP.canonical(b)))


def row(cid, smiles, score, parent=None, **prediction):
    return {"proposal_id": "p_" + cid, "proposal": {"smiles": smiles, "parent_id": parent, "hypothesis": ""},
            "candidate_id": cid, "canonical_smiles": FP.canonical(smiles), "eligible": True, "status": "eligible",
            "reasons": [], "properties": {},
            "prediction": {"score": score, **{"endpoint": "F2_docking_score", "units": "kcal/mol",
                                              "direction": "minimize", **prediction}}}


def generation(assignment):
    """A saved ``generation`` payload recording each (row, mode) like the Designer's per-seed responses."""
    by_mode = {}
    for candidate, mode in assignment:
        by_mode.setdefault(mode, []).append(
            {"smiles": candidate["canonical_smiles"], "parent_seed_id": "seed_" + mode, "mode": mode, "note": ""})
    return {"proposals": [], "usage": {}, "designer_responses": [
        {"round_id": 1, "seed_id": "seed_" + mode, "mode": mode, "candidates": found, "meta": {}}
        for mode, found in by_mode.items()]}


def potency_only(**overrides):
    return SelectionConfig(**{"w_potency": 1, "w_diversity": 0, "w_novelty": 0, "max_per_scaffold": None,
                              "max_similarity": 1.0, "require_dockable": False, **overrides})


def make(config=None, *, reference=None, embed=False):
    config = config or SelectionConfig(require_dockable=False)
    checker = DockabilityChecker(check_embedding=embed, backend="rdkit") if config.require_dockable else None
    return PortfolioSelector(FingerprintSpec(), config, reference, checker)


def ids(selection):
    return [s["candidate_id"] for s in selection]


def ranked(report):
    return {entry["candidate_id"]: entry for entry in report["ranked"]}


# configuration
def test_config_defaults_follow_the_spec():
    config = SelectionConfig()
    assert (config.w_potency, config.w_diversity, config.w_novelty) == (0.60, 0.25, 0.15)
    assert config.max_similarity == 0.85 and config.max_per_scaffold == 2 and config.mode_allocation is None
    assert config.novelty_modes == config.history_diversity_modes == ("diverse", "explore", "unknown")
    # Local-search children are analogs of one parent, so they share its scaffold by design: not capped by default.
    assert config.scaffold_cap_modes == ("diverse", "explore", "unknown")
    assert config.exclude_reference_members is True and config.require_dockable is True
    assert config.epsilon == 0.0 and config.epsilon_pool == "scaffold_cap"


def test_config_round_trips_through_json():
    config = SelectionConfig(w_potency=1, w_diversity=0.5, w_novelty=0, max_similarity=0.7, max_per_scaffold=None,
                             mode_allocation={"explore": 1, "local": 3}, novelty_modes=["explore"],
                             history_diversity_modes=(), exclude_reference_members=False, require_dockable=False,
                             scaffold_cap_modes=["local", "diverse"])
    data = config.to_dict()
    assert data == {"w_potency": 1.0, "w_diversity": 0.5, "w_novelty": 0.0, "max_similarity": 0.7,
                    "max_per_scaffold": None, "scaffold_cap_modes": ["local", "diverse"],
                    "mode_allocation": {"explore": 1.0, "local": 3.0},
                    "novelty_modes": ["explore"], "history_diversity_modes": [],
                    "exclude_reference_members": False, "require_dockable": False,
                    "epsilon": 0.0, "epsilon_pool": "scaffold_cap",
                    "mode_quality_top_fraction": None}
    assert config.scaffold_cap_modes == ("local", "diverse")  # stored as a tuple, serialized as a list
    assert list(data["mode_allocation"]) == ["explore", "local"]  # sorted, so serialization is stable
    assert SelectionConfig.from_dict(json.loads(json.dumps(data, allow_nan=False))) == config
    assert SelectionConfig.from_dict({}) == SelectionConfig()
    assert SelectionConfig().to_dict()["scaffold_cap_modes"] == ["diverse", "explore", "unknown"]
    assert SelectionConfig.from_dict({"scaffold_cap_modes": ["unknown"]}).scaffold_cap_modes == ("unknown",)
    for bad in (["not", "a", "mapping"], {"w_potency": 1, "surprise": 2}):
        with pytest.raises(ValueError):
            SelectionConfig.from_dict(bad)


@pytest.mark.parametrize("kwargs", [
    {"w_potency": -0.1}, {"w_potency": math.nan}, {"w_potency": math.inf}, {"w_potency": True}, {"w_potency": "1"},
    {"w_potency": None}, {"w_diversity": -1}, {"w_diversity": math.nan}, {"w_novelty": -0.01}, {"w_novelty": "x"},
    {"w_potency": 0, "w_diversity": 0}, {"w_potency": 0, "w_diversity": 0, "w_novelty": 1},
    {"max_similarity": 0}, {"max_similarity": -0.5}, {"max_similarity": 1.0001}, {"max_similarity": math.nan},
    {"max_similarity": True}, {"max_similarity": "0.5"},
    {"max_per_scaffold": 0}, {"max_per_scaffold": -1}, {"max_per_scaffold": True}, {"max_per_scaffold": 1.5},
    {"max_per_scaffold": "2"},
    {"mode_allocation": {}}, {"mode_allocation": []}, {"mode_allocation": "local"}, {"mode_allocation": {"local": 0}},
    {"mode_allocation": {"local": -1}}, {"mode_allocation": {"unknown": 1}}, {"mode_allocation": {"bogus": 1}},
    {"mode_allocation": {"local": math.nan}}, {"mode_allocation": {"local": True}}, {"mode_allocation": {"local": "1"}},
    {"mode_allocation": {1: 1}},
    {"novelty_modes": "diverse"}, {"novelty_modes": ("bogus",)}, {"novelty_modes": ("local", "local")},
    {"novelty_modes": (1,)}, {"novelty_modes": None},
    {"history_diversity_modes": "diverse"}, {"history_diversity_modes": ("explore", "nope")},
    {"history_diversity_modes": ("unknown", "unknown")},
    {"scaffold_cap_modes": "diverse"}, {"scaffold_cap_modes": ("bogus",)}, {"scaffold_cap_modes": ("local", "local")},
    {"scaffold_cap_modes": (1,)}, {"scaffold_cap_modes": None}, {"scaffold_cap_modes": ["diverse", "nope"]},
    {"exclude_reference_members": 1}, {"exclude_reference_members": "yes"}, {"require_dockable": None},
    {"require_dockable": 0},
    {"epsilon": -0.1}, {"epsilon": 1.1}, {"epsilon": True}, {"epsilon_pool": "random"}, {"epsilon_pool": ""},
])
def test_config_rejects_every_invalid_value(kwargs):
    with pytest.raises(ValueError):
        SelectionConfig(**kwargs)


def test_config_accepts_the_edge_values():
    SelectionConfig(w_potency=0, w_diversity=0.1, w_novelty=0)  # diversity alone is enough
    SelectionConfig(w_potency=0.1, w_diversity=0)
    SelectionConfig(max_similarity=1.0, max_per_scaffold=None, novelty_modes=(), history_diversity_modes=[])
    SelectionConfig(scaffold_cap_modes=())  # no mode is capped: the same as max_per_scaffold=None
    SelectionConfig(scaffold_cap_modes=list(ALL_MODES))
    SelectionConfig(mode_allocation={"local": 1e-9})
    SelectionConfig(max_per_scaffold=1)


def test_config_does_not_alias_the_callers_allocation_dict():
    allocation = {"local": 0.5, "diverse": 0.5}
    config = SelectionConfig(mode_allocation=allocation)
    allocation["explore"] = 9
    allocation["local"] = 100
    assert config.mode_allocation == {"diverse": 0.5, "local": 0.5}
    with pytest.raises(Exception):  # frozen
        config.w_potency = 0.1


# constructor
def test_constructor_accepts_spec_settings_dict_or_nothing():
    assert PortfolioSelector().signature["fingerprint"] == FingerprintSpec().to_dict()
    settings = {"radius": 3, "bits": 1024, "include_chirality": False}
    assert PortfolioSelector(settings).signature["fingerprint"] == settings
    assert PortfolioSelector(FingerprintSpec(radius=1)).signature["fingerprint"]["radius"] == 1
    for bad in ("morgan", 5, {"radius": 2}, ["radius"]):
        with pytest.raises(ValueError):
            PortfolioSelector(bad)


def test_constructor_validates_the_other_components():
    for kwargs in ({"config": "fast"}, {"config": 3}, {"reference": ["CCO"]}, {"dockability": object()},
                   {"dockability": "yes"}):
        with pytest.raises(ValueError):
            PortfolioSelector(**kwargs)
    assert PortfolioSelector(config={"max_per_scaffold": 3}).config.max_per_scaffold == 3  # a dict is converted


def test_a_default_dockability_checker_exists_exactly_when_required():
    required = PortfolioSelector()
    assert isinstance(required.dockability, DockabilityChecker) and required.dockability.check_embedding
    assert required.signature["dockability"] == required.dockability.signature
    optional = PortfolioSelector(config=SelectionConfig(require_dockable=False))
    assert optional.dockability is None and optional.signature["dockability"] is None
    # A supplied checker is used as given, and ignored when dockability is not required.
    checker = DockabilityChecker(check_embedding=False, embed_seed=3)
    assert PortfolioSelector(dockability=checker).dockability is checker
    assert PortfolioSelector(config=SelectionConfig(require_dockable=False), dockability=checker).dockability is None


def test_selector_advertises_context_support_and_exposes_its_reference():
    reference = ReferenceSet([MOLS["aspirin"]])
    selector = PortfolioSelector(reference=reference)
    assert PortfolioSelector.uses_context is True and selector.reference is reference
    assert PortfolioSelector().reference is None and PortfolioSelector().last_report is None


# input validation
def test_limit_must_be_a_non_negative_integer():
    candidates = [row("a", MOLS["aspirin"], -9.0)]
    selector = make()
    for bad in (-1, True, False, 1.0, 2.5, "3", None):
        with pytest.raises(ValueError):
            selector.select(candidates, bad)
    assert ids(selector.select(candidates, 1)) == ["a"]


def test_candidates_must_be_a_list_of_complete_unique_rows():
    selector = make()
    good = row("a", MOLS["aspirin"], -9.0)
    bad_rows = [
        "a", [None], [[]], [{}], [{**good, "candidate_id": ""}], [{**good, "candidate_id": 7}],
        [{**good, "canonical_smiles": ""}], [{**good, "canonical_smiles": None}],
        [{**good, "canonical_smiles": "not_a_smiles"}], [{**good, "prediction": None}],
        [{**good, "prediction": {"endpoint": "e", "units": "u", "direction": "minimize"}}],
        [{**good, "prediction": {**good["prediction"], "score": math.nan}}],
        [{**good, "prediction": {**good["prediction"], "score": math.inf}}],
        [{**good, "prediction": {**good["prediction"], "score": True}}],
        [{**good, "prediction": {**good["prediction"], "score": "-9"}}],
        [{**good, "prediction": {**good["prediction"], "direction": "lower"}}],
        [{**good, "prediction": {**good["prediction"], "units": None}}],
        [good, dict(good)]]  # duplicate candidate_id
    for bad in bad_rows:
        with pytest.raises(ValueError):
            selector.select(bad, 1)
    with pytest.raises(ValueError):
        selector.select((good,), 1)  # a tuple is not a list
    with pytest.raises(ValueError):
        selector.select([good], 1, context="round 1")
    with pytest.raises(ValueError):
        selector.select([good], 1, context={"attempts": "none"})


@pytest.mark.parametrize("other", [{"endpoint": "F10_docking_score"}, {"units": "kJ/mol"}, {"direction": "maximize"}])
def test_mixed_prediction_endpoints_are_refused(other):
    candidates = [row("a", MOLS["aspirin"], -9.0), row("b", MOLS["caffeine"], -8.0, **other)]
    with pytest.raises(ValueError, match="Cannot rank different prediction endpoints"):
        make().select(candidates, 2)


def test_errors_do_not_leave_a_stale_report():
    selector = make()
    selector.select([row("a", MOLS["aspirin"], -9.0)], 1)
    assert selector.last_report is not None
    with pytest.raises(ValueError):
        selector.select([row("a", MOLS["aspirin"], -9.0)], -1)
    assert selector.last_report is None


# the reference selector is a special case
def reference_diverse_selector(candidates, limit, max_similarity=0.85):
    """The controller's DiverseSelector, re-implemented here so the test never imports the controller."""
    from rdkit import DataStructs
    if not candidates or not limit:
        return []
    multiplier = 1 if candidates[0]["prediction"]["direction"] == "minimize" else -1
    ordered = sorted(candidates, key=lambda r: (multiplier * r["prediction"]["score"], r["candidate_id"]))
    selected, fps = [], []
    for item in ordered:
        fp = FP.fingerprint(item["canonical_smiles"])
        nearest = max(DataStructs.BulkTanimotoSimilarity(fp, fps)) if fps else 0
        if nearest > max_similarity:
            continue
        fps.append(fp)
        selected.append(item["candidate_id"])
        if len(selected) == limit:
            break
    return selected


EQUIVALENCE_SCORES = [-9.9, -9.8, -9.8, -9.6, -9.6, -9.6, -9.0, -8.5, -8.5, -8.0, -7.5, -7.0, -6.5, -6.0, -5.0, -4.0]


def equivalence_candidates(direction):
    names = list(MOLS)[:len(EQUIVALENCE_SCORES)]
    sign = 1 if direction == "minimize" else -1
    # Repeated scores force the candidate_id tie-break; ids are not in score order on purpose.
    return [row(f"id{(index * 7) % 16:02d}", MOLS[name], sign * score, direction=direction)
            for index, (name, score) in enumerate(zip(names, EQUIVALENCE_SCORES))]


@pytest.mark.parametrize("direction", ["minimize", "maximize"])
@pytest.mark.parametrize("max_similarity", [1.0, 0.85, 0.40, 0.30])
@pytest.mark.parametrize("limit", [1, 3, 6, 100])
def test_potency_only_selector_equals_the_existing_diverse_selector(direction, max_similarity, limit):
    candidates = equivalence_candidates(direction)
    assert len(candidates) >= 8 and len({c["candidate_id"] for c in candidates}) == len(candidates)
    selector = make(potency_only(max_similarity=max_similarity))
    expected = reference_diverse_selector(candidates, limit, max_similarity)
    assert ids(selector.select(candidates, limit)) == expected
    if max_similarity <= 0.40:  # the similarity cap really rejected something in these cases
        assert len(reference_diverse_selector(candidates, 100, max_similarity)) < len(candidates)
    shuffled = random.Random(1).sample(candidates, len(candidates))
    assert ids(selector.select(shuffled, limit)) == expected


# what each term does
def test_potency_alone_orders_by_predicted_score_in_either_direction():
    scores = {"a": -9.0, "b": -9.9, "c": -8.0, "d": -9.5}
    minimize = [row(k, MOLS[m], v) for (k, v), m in zip(scores.items(), ["aspirin", "caffeine", "indole", "nicotine"])]
    assert ids(make(potency_only()).select(minimize, 4)) == ["b", "d", "a", "c"]
    # The same numbers under "maximize" mean the opposite ranking: the largest score comes first.
    maximize = [row(k, MOLS[m], v, direction="maximize")
                for (k, v), m in zip(scores.items(), ["aspirin", "caffeine", "indole", "nicotine"])]
    assert ids(make(potency_only()).select(maximize, 4)) == ["c", "a", "d", "b"]


def test_potency_is_rank_normalized_so_an_outlier_does_not_squash_the_rest():
    candidates = [row("a", MOLS["aspirin"], -100.0), row("b", MOLS["caffeine"], -9.0), row("c", MOLS["indole"], -8.9),
                  row("d", MOLS["nicotine"], -8.9)]
    _, report = make(potency_only()).select_detailed(candidates, 1)
    terms = {k: v["potency_term"] for k, v in ranked(report).items()}
    # Ranks 0..3 over four values, ties share the average rank: -100 -> 3, -9.0 -> 2, the two -8.9 -> 0.5 each.
    assert terms == {"a": 1.0, "b": pytest.approx(2 / 3), "c": pytest.approx(1 / 6), "d": pytest.approx(1 / 6)}


def test_diversity_pushes_the_next_pick_away_from_what_is_already_selected():
    near, far = row("b", MOLS["ethylaniline"], -9.8), row("c", MOLS["indole"], -9.0)
    best = row("a", MOLS["toluidine"], -9.9)
    pool = [best, near, far]
    # Potency alone takes the near-duplicate of the best molecule second.
    assert ids(make(potency_only()).select(pool, 2)) == ["a", "b"]
    diverse = SelectionConfig(w_potency=0.1, w_diversity=0.9, w_novelty=0, max_per_scaffold=None, max_similarity=1.0,
                              require_dockable=False)
    selection, report = make(diverse).select_detailed(pool, 2)
    assert ids(selection) == ["a", "c"]
    s_ab, s_ac = sim(MOLS["toluidine"], MOLS["ethylaniline"]), sim(MOLS["toluidine"], MOLS["indole"])
    assert s_ab == pytest.approx(0.45)
    # Potency terms over three values: 1, 0.5, 0. Slot 1 utilities are (0.1 P + 0.9 * 1) / 1.0.
    assert ranked(report)["a"]["utility"] == pytest.approx(1.0)
    # Slot 2: near = 0.1*0.5 + 0.9*(1 - 0.45) = 0.545; far = 0.1*0 + 0.9*(1 - s_ac).
    assert ranked(report)["c"]["utility"] == pytest.approx(0.9 * (1 - s_ac))
    assert 0.9 * (1 - s_ac) > 0.1 * 0.5 + 0.9 * (1 - s_ab)
    assert ranked(report)["b"]["selected"] is False


def test_zero_weight_terms_are_not_applicable():
    # Diversity-only: potency contributes nothing, so the first pick is a tie broken by candidate_id.
    config = SelectionConfig(w_potency=0, w_diversity=1, w_novelty=0, max_per_scaffold=None, max_similarity=1.0,
                             require_dockable=False)
    pool = [row("z", MOLS["aspirin"], -9.9), row("m", MOLS["caffeine"], -1.0), row("a", MOLS["indole"], -5.0)]
    selection, report = make(config).select_detailed(pool, 1)
    assert ids(selection) == ["a"]  # all utilities are 1.0, ties go to the smaller candidate_id
    assert ranked(report)["a"]["utility"] == 1.0


def test_novelty_favours_far_from_reference_molecules_for_non_local_modes_only():
    reference = ReferenceSet([MOLS["toluidine"]])
    close, far = row("x", MOLS["xylidine"], -9.0), row("y", MOLS["indole"], -8.0)
    n_close, n_far = 1 - sim(MOLS["xylidine"], MOLS["toluidine"]), 1 - sim(MOLS["indole"], MOLS["toluidine"])
    assert n_close == pytest.approx(0.55)
    config = SelectionConfig(w_potency=0.1, w_diversity=0.1, w_novelty=0.8, max_per_scaffold=None, max_similarity=1.0,
                             require_dockable=False)
    selector = make(config, reference=reference)

    # No provenance -> mode "unknown", which is in novelty_modes: slot 1 utilities (P, D=1, N) / 1.0.
    selection, report = selector.select_detailed([close, far], 1)
    assert ids(selection) == ["y"]
    assert ranked(report)["y"]["utility"] == pytest.approx(0.1 * 0 + 0.1 * 1 + 0.8 * n_far)
    assert 0.1 * 1 + 0.1 * 1 + 0.8 * n_close < 0.1 * 0 + 0.1 * 1 + 0.8 * n_far
    assert ranked(report)["x"]["novelty"] == pytest.approx(n_close)
    assert selection[0]["reason"].split(" | ")[4] == f"novelty={n_far:.2f}"

    # Local-search children are meant to resemble known parents: the novelty term does not apply, only
    # potency and diversity count (renormalized over weights 0.1 + 0.1), so the better-predicted molecule wins.
    locals_ = [row("x", MOLS["xylidine"], -9.0, parent="seed"), row("y", MOLS["indole"], -8.0, parent="seed")]
    selection, report = selector.select_detailed(locals_, 1)
    assert ids(selection) == ["x"]
    assert ranked(report)["x"]["utility"] == pytest.approx((0.1 * 1 + 0.1 * 1) / 0.2)
    assert ranked(report)["x"]["novelty"] == pytest.approx(n_close)  # still reported for the Critic

    # Which modes get the novelty term is configurable.
    flipped = SelectionConfig(**{**config.to_dict(), "novelty_modes": ["local"]})
    assert ids(make(flipped, reference=reference).select(locals_, 1)) == ["y"]
    assert ids(make(flipped, reference=reference).select([close, far], 1)) == ["x"]


def test_novelty_needs_a_non_empty_reference():
    config = SelectionConfig(w_potency=0.1, w_diversity=0.1, w_novelty=0.8, max_per_scaffold=None, max_similarity=1.0,
                             require_dockable=False)
    pool = [row("x", MOLS["xylidine"], -9.0), row("y", MOLS["indole"], -8.0)]
    for reference in (None, ReferenceSet()):
        selection, report = make(config, reference=reference).select_detailed(pool, 1)
        assert ids(selection) == ["x"]  # potency and diversity only
        assert all(entry["novelty"] is None for entry in report["ranked"])
        assert selection[0]["reason"].split(" | ")[4] == "novelty=n/a"


def test_history_pushes_diverse_and_explore_molecules_away_from_earlier_dockings():
    config = SelectionConfig(w_potency=0.1, w_diversity=0.9, w_novelty=0, max_per_scaffold=None, max_similarity=1.0,
                             require_dockable=False)
    x, y = row("x", MOLS["indole"], -9.0), row("y", MOLS["thiophenamide"], -8.9)
    history_smiles = FP.canonical(MOLS["methylindole"])
    attempts = [
        {"candidate_id": "old", "canonical_smiles": history_smiles, "round_id": 1, "status": "completed"},
        # Ignored: a failed attempt, an interrupted one, an unparseable SMILES, and non-dict junk.
        {"candidate_id": "bad", "canonical_smiles": FP.canonical(MOLS["thiophenamide"]), "status": "failed"},
        {"candidate_id": "int", "canonical_smiles": FP.canonical(MOLS["thiophenamide"]), "status": "interrupted"},
        {"candidate_id": "junk", "canonical_smiles": "not_a_smiles", "status": "completed"},
        {"candidate_id": "none", "canonical_smiles": None, "status": "completed"}, "garbage"]
    modes = generation([(x, "diverse"), (y, "diverse")])
    selector = make(config)
    s_xh, s_yh = sim(MOLS["indole"], MOLS["methylindole"]), sim(MOLS["thiophenamide"], MOLS["methylindole"])

    without = selector.select_detailed([x, y], 1, {"generation": modes, "attempts": []})
    assert ids(without[0]) == ["x"] and ranked(without[1])["x"]["utility"] == pytest.approx(1.0)  # 0.1*1 + 0.9*1
    selection, report = selector.select_detailed([x, y], 1, {"generation": modes, "attempts": attempts})
    assert ids(selection) == ["y"]
    # y: P = 0, D = 1 - 0.111; x would have scored 0.1*1 + 0.9*(1 - 0.370) = 0.667.
    assert ranked(report)["y"]["utility"] == pytest.approx(0.9 * (1 - s_yh))
    assert 0.1 + 0.9 * (1 - s_xh) < 0.9 * (1 - s_yh)
    assert report["context_used"] is True and without[1]["context_used"] is True

    # The same molecules proposed by local search ignore history by default ...
    locals_ = [row("x", MOLS["indole"], -9.0, parent="seed"), row("y", MOLS["thiophenamide"], -8.9, parent="seed")]
    assert ids(selector.select(locals_, 1, {"attempts": attempts})) == ["x"]
    # ... unless the config says history applies to local too, and a config with no history modes ignores it entirely.
    local_history = make(SelectionConfig(**{**config.to_dict(), "history_diversity_modes": ["local"]}))
    assert ids(local_history.select(locals_, 1, {"attempts": attempts})) == ["y"]
    no_history = make(SelectionConfig(**{**config.to_dict(), "history_diversity_modes": []}))
    assert ids(no_history.select([x, y], 1, {"generation": modes, "attempts": attempts})) == ["x"]


def test_history_diversity_is_measured_against_the_closest_of_all_earlier_dockings():
    # Two earlier dockings, and each candidate's closest one sits at a different position of the history (which the
    # selector reads in sorted-SMILES order: the amide first, the indole second), so using only the first, only the
    # last, or the least similar earlier molecule gives a different answer.
    config = SelectionConfig(w_potency=0.02, w_diversity=0.98, w_novelty=0, max_per_scaffold=None, max_similarity=1.0,
                             require_dockable=False)
    x, y = row("x", MOLS["methylindole"], -9.0), row("y", MOLS["thiophenamide"], -8.9)
    amide, indole = FP.canonical(MOLS["cyclopentanamide"]), FP.canonical(MOLS["indole"])
    assert amide < indole
    sx = [sim(MOLS["methylindole"], MOLS["cyclopentanamide"]), sim(MOLS["methylindole"], MOLS["indole"])]
    sy = [sim(MOLS["thiophenamide"], MOLS["cyclopentanamide"]), sim(MOLS["thiophenamide"], MOLS["indole"])]
    assert sx[1] > sx[0] and sy[0] > sy[1]  # x is closest to the second history molecule, y to the first
    # Being better predicted, x wins if only the least similar earlier molecule counted; y wins on the closest one.
    assert 0.02 * 1 + 0.98 * (1 - min(sx)) > 0.98 * (1 - min(sy))
    assert 0.02 * 1 + 0.98 * (1 - max(sx)) < 0.98 * (1 - max(sy))
    completed = [{"candidate_id": "h_indole", "canonical_smiles": indole, "round_id": 1, "status": "completed"},
                 {"candidate_id": "h_amide", "canonical_smiles": amide, "round_id": 1, "status": "completed"}]
    # Copies of the two candidates that did not finish are not "docked molecules": each would zero out a diversity term.
    unfinished = [{"candidate_id": "f_x", "canonical_smiles": x["canonical_smiles"], "status": "failed"},
                  {"candidate_id": "f_y", "canonical_smiles": y["canonical_smiles"], "status": "interrupted"},
                  {"candidate_id": "r_y", "canonical_smiles": y["canonical_smiles"], "status": "running"}]
    selector = make(config)
    for attempts in (completed + unfinished, unfinished + completed[::-1]):  # the order of the ledger is irrelevant
        selection, report = selector.select_detailed([x, y], 1, {"attempts": attempts})  # no provenance: "unknown" mode
        assert ids(selection) == ["y"]
        assert ranked(report)["y"]["utility"] == pytest.approx(0.98 * (1 - max(sy)))
        # On their own each candidate's utility pins its closest earlier docking (P = 1 for a single candidate).
        alone_x = selector.select_detailed([x], 1, {"attempts": attempts})[1]
        alone_y = selector.select_detailed([y], 1, {"attempts": attempts})[1]
        assert alone_x["ranked"][0]["utility"] == pytest.approx(0.02 + 0.98 * (1 - max(sx)))
        assert alone_y["ranked"][0]["utility"] == pytest.approx(0.02 + 0.98 * (1 - max(sy)))


# hard caps
def test_similarity_cap_allows_exactly_equal_and_rejects_anything_above():
    a, b = row("a", MOLS["toluidine"], -9.9), row("b", MOLS["ethylaniline"], -9.8)
    boundary = tanimoto(FP.fingerprint(a["canonical_smiles"]), FP.fingerprint(b["canonical_smiles"]))
    assert boundary == pytest.approx(0.45)
    at_boundary = make(potency_only(max_similarity=boundary))
    assert ids(at_boundary.select([a, b], 2)) == ["a", "b"]
    # Exactly at the cap is still admissible, so a molecule left out by a one-slot limit was outranked, not blocked.
    _, report = at_boundary.select_detailed([a, b], 1)
    assert ranked(report)["b"]["blocked_by"] == "outranked"
    below = make(potency_only(max_similarity=math.nextafter(boundary, 0.0)))
    selection, report = below.select_detailed([a, b], 2)
    assert ids(selection) == ["a"]
    assert ranked(report)["b"]["blocked_by"] == "similar_to:a@0.45"
    assert report["counts"]["selected"] == 1 and report["limit"] == 2  # fewer than limit is a valid outcome


def test_similarity_cap_is_checked_against_every_selected_molecule_not_just_the_last():
    # b resembles a, c resembles b, but only b is similar enough to a to be blocked at 0.40.
    a, b, c = (row("a", MOLS["toluidine"], -9.9), row("b", MOLS["ethylaniline"], -9.8),
               row("c", MOLS["xylidine"], -9.7))
    assert sim(MOLS["xylidine"], MOLS["toluidine"]) > 0.40 and sim(MOLS["xylidine"], MOLS["ethylaniline"]) <= 0.45
    selection, report = make(potency_only(max_similarity=0.40)).select_detailed([a, b, c], 3)
    assert ids(selection) == ["a"]
    assert {k: v["blocked_by"] for k, v in ranked(report).items() if k != "a"} == {
        "b": "similar_to:a@0.45", "c": "similar_to:a@0.45"}


def test_scaffold_cap_limits_each_generic_scaffold_and_exempts_acyclic_molecules():
    pool = [row("a", MOLS["aspirin"], -9.9), row("b", MOLS["paracetamol"], -9.8), row("c", MOLS["ibuprofen"], -9.7),
            row("d", MOLS["metformin"], -5.0), row("e", MOLS["guanidine"], -4.0)]
    capped = make(potency_only(max_per_scaffold=2))
    selection, report = capped.select_detailed(pool, 5)
    assert ids(selection) == ["a", "b", "d", "e"]  # c is a third benzene; both acyclic molecules ignore the cap
    assert ranked(report)["c"]["blocked_by"] == f"scaffold_cap:{BENZENE}"
    assert ranked(report)["d"]["scaffold"] == ranked(report)["e"]["scaffold"] == ""
    strict = make(potency_only(max_per_scaffold=1))
    assert ids(strict.select(pool, 5)) == ["a", "d", "e"]
    assert ids(make(potency_only(max_per_scaffold=None)).select(pool, 5)) == ["a", "b", "c", "d", "e"]


def test_scaffold_cap_uses_the_generic_scaffold_so_heteroatom_swaps_share_a_series():
    # Pyridine and benzene have different Murcko scaffolds but the same generic one.
    pool = [row("a", "Nc1ccc(C)cc1", -9.9), row("b", "Nc1ccc(C)nc1", -9.8), row("c", MOLS["indole"], -9.7)]
    selection, report = make(potency_only(max_per_scaffold=1)).select_detailed(pool, 3)
    assert ids(selection) == ["a", "c"]
    assert ranked(report)["b"]["blocked_by"] == f"scaffold_cap:{BENZENE}"


def series(prefix, parent=None, start=-9.9):
    """The SERIES molecules as candidates ``<prefix>0``, ``<prefix>1``..., predicted better to worse."""
    return [row(f"{prefix}{i}", MOLS[name], start + 0.1 * i, parent=parent) for i, name in enumerate(SERIES)]


def test_local_children_of_one_parent_are_not_throttled_by_the_scaffold_cap_by_default():
    children = series("c", parent="seed")
    assert all(sim(MOLS[a], MOLS[b]) < 0.85 for a, b in itertools.combinations(SERIES, 2))  # the similarity cap is idle
    config = potency_only(max_per_scaffold=2)
    selection, report = make(config).select_detailed(children, 6)
    assert ids(selection) == [f"c{i}" for i in range(6)]  # all six analogs of the parent fit, with slots to spare
    assert {e["mode"] for e in report["ranked"]} == {"local"} and {e["scaffold"] for e in report["ranked"]} == {BENZENE}
    assert all(e["blocked_by"] is None for e in report["ranked"])
    # Spare slots are not wasted either: with room for four, the four best are taken (not two).
    four, report = make(config).select_detailed(children, 4)
    assert ids(four) == ["c0", "c1", "c2", "c3"]
    assert {k: v["blocked_by"] for k, v in ranked(report).items() if not v["selected"]} == {
        "c4": "outranked", "c5": "outranked"}  # beaten on utility, never blocked by the cap


def test_listing_local_in_scaffold_cap_modes_restores_the_old_cap_on_local_children():
    children = series("c", parent="seed")
    every_mode = potency_only(max_per_scaffold=2, scaffold_cap_modes=ALL_MODES)
    selection, report = make(every_mode).select_detailed(children, 6)
    assert ids(selection) == ["c0", "c1"]
    assert {k: v["blocked_by"] for k, v in ranked(report).items() if not v["selected"]} == {
        f"c{i}": f"scaffold_cap:{BENZENE}" for i in range(2, 6)}


def test_epsilon_reserves_scaffold_cap_bypass_slots_ranked_by_chemprop():
    """ε>0 fills reserved slots from scaffold-capped pool (best ChemProp first)."""
    children = series("c", parent="seed")  # 6 locals, same generic scaffold
    # Cap=1 → greedy main slots only fit c0; ε=0.2 on limit=5 → 1 reserved bypass → c1.
    cfg = potency_only(
        max_per_scaffold=1,
        scaffold_cap_modes=ALL_MODES,
        epsilon=0.2,
        epsilon_pool="scaffold_cap",
        max_similarity=1.0,
    )
    selection, report = make(cfg).select_detailed(children, 5)
    assert report["epsilon"]["n_requested"] == 1
    assert report["epsilon"]["n_scaffold_cap"] == 1
    assert report["epsilon"]["n_filled"] == 1
    assert ids(selection) == ["c0", "c1"]
    eps_rows = [r for r in report["ranked"] if r.get("epsilon_pick")]
    assert len(eps_rows) == 1 and eps_rows[0]["candidate_id"] == "c1"
    assert any("epsilon=scaffold_cap" in s["reason"] for s in selection if s["candidate_id"] == "c1")
    # Without epsilon, only c0 would be selected under the same cap.
    baseline, _ = make(potency_only(max_per_scaffold=1, scaffold_cap_modes=ALL_MODES, max_similarity=1.0)).select_detailed(
        children, 5
    )
    assert ids(baseline) == ["c0"]


def test_diverse_candidates_are_still_blocked_when_local_children_already_hold_their_scaffold():
    children = series("c", parent="seed")[:3]                    # local, better predicted
    visitor = row("d0", MOLS["sulfanilamide"], -9.0)             # recorded as diverse, same generic scaffold
    context = {"generation": generation([(visitor, "diverse")])}
    selection, report = make(potency_only(max_per_scaffold=2)).select_detailed([*children, visitor], 4, context)
    # The three local children are exempt from the cap but count towards it, so the diverse molecule has no room.
    assert ids(selection) == ["c0", "c1", "c2"]
    assert ranked(report)["d0"]["mode"] == "diverse"
    assert ranked(report)["d0"]["blocked_by"] == f"scaffold_cap:{BENZENE}"
    # With a single local child there is still one free place, so the diverse molecule gets it.
    selection, report = make(potency_only(max_per_scaffold=2)).select_detailed([children[0], visitor], 4, context)
    assert ids(selection) == ["c0", "d0"] and report["ranked"][1]["blocked_by"] is None


def test_local_children_ignore_a_scaffold_that_diverse_molecules_have_filled():
    diverse = [row(f"d{i}", MOLS[name], -9.9 + 0.1 * i) for i, name in enumerate(SERIES[:3])]
    local = row("l0", MOLS["toluidine"], -5.0, parent="seed")  # worst prediction, shares the scaffold
    context = {"generation": generation([(r, "diverse") for r in diverse])}
    selection, report = make(potency_only(max_per_scaffold=2)).select_detailed([*diverse, local], 4, context)
    assert ids(selection) == ["d0", "d1", "l0"]                  # d2 is capped; the local child is not
    assert ranked(report)["d2"]["blocked_by"] == f"scaffold_cap:{BENZENE}"
    assert ranked(report)["l0"]["selected"] is True
    # Make local capped as well and the local child is blocked too.
    capped = potency_only(max_per_scaffold=2, scaffold_cap_modes=ALL_MODES)
    selection, report = make(capped).select_detailed([*diverse, local], 4, context)
    assert ids(selection) == ["d0", "d1"] and ranked(report)["l0"]["blocked_by"] == f"scaffold_cap:{BENZENE}"


@pytest.mark.parametrize("mode", ["diverse", "explore", "unknown"])
def test_the_default_cap_still_binds_every_non_local_mode(mode):
    rows = series("m")
    context = {"generation": generation([(r, mode) for r in rows])} if mode != "unknown" else None
    selection, report = make(potency_only(max_per_scaffold=2)).select_detailed(rows, 6, context)
    assert ids(selection) == ["m0", "m1"] and {e["mode"] for e in report["ranked"]} == {mode}
    assert all(e["blocked_by"] == f"scaffold_cap:{BENZENE}" for e in report["ranked"][2:])


def test_an_empty_scaffold_cap_mode_list_switches_the_cap_off_and_acyclic_molecules_are_never_capped():
    rows = series("m")
    assert len(make(potency_only(max_per_scaffold=1, scaffold_cap_modes=())).select(rows, 6)) == 6
    acyclic = [row("a0", MOLS["metformin"], -9.0, parent="seed"), row("a1", MOLS["guanidine"], -8.0)]
    selection = make(potency_only(max_per_scaffold=1, scaffold_cap_modes=ALL_MODES)).select(acyclic, 2)
    assert ids(selection) == ["a0", "a1"]


def test_a_quota_for_local_is_not_starved_by_the_scaffold_cap_any_more():
    children = series("c", parent="seed")
    others = [row("d0", MOLS["naphthol"], -5.0), row("d1", MOLS["indole"], -4.9)]
    context = {"generation": generation([(r, "diverse") for r in others] + [(r, "local") for r in children])}
    config = potency_only(max_per_scaffold=2, mode_allocation={"local": 0.75, "diverse": 0.25})
    selection, report = make(config).select_detailed(children + others, 4, context)
    assert report["quotas"] == {"local": 3, "diverse": 1}
    assert sum(ranked(report)[i]["mode"] == "local" for i in ids(selection)) == 3  # the whole local entitlement is used


def test_caps_are_never_relaxed_to_reach_the_limit():
    near_duplicates = [row(c, m, s) for c, m, s in
                       [("a", MOLS["toluidine"], -9.0), ("b", MOLS["ethylaniline"], -8.9), ("c", MOLS["xylidine"], -8.8)]]
    selection, report = make(potency_only(max_similarity=0.40)).select_detailed(near_duplicates, 3)
    assert ids(selection) == ["a"] and report["counts"]["selected"] == 1
    selection, _ = make(potency_only(max_per_scaffold=1)).select_detailed(near_duplicates, 3)
    assert ids(selection) == ["a"]


# quotas
@pytest.mark.parametrize("weights, total, expected", [
    ({"local": 0.5, "diverse": 0.3, "explore": 0.2}, 10, {"local": 5, "diverse": 3, "explore": 2}),
    # 1.5, 0.9, 0.6 -> floors 1, 0, 0; the two spare slots go to the largest remainders 0.9 and 0.6.
    ({"local": 0.5, "diverse": 0.3, "explore": 0.2}, 3, {"local": 1, "diverse": 1, "explore": 1}),
    ({"local": 0.5, "diverse": 0.3, "explore": 0.2}, 1, {"local": 1, "diverse": 0, "explore": 0}),
    # Fewer slots than modes: 1.0, 0.6, 0.4 -> one spare slot to the 0.6 remainder.
    ({"local": 0.5, "diverse": 0.3, "explore": 0.2}, 2, {"local": 1, "diverse": 1, "explore": 0}),
    ({"local": 0.5, "diverse": 0.3, "explore": 0.2}, 0, {"local": 0, "diverse": 0, "explore": 0}),
    # Equal remainders and equal weights: the mode name decides ("diverse" < "local").
    ({"local": 1, "diverse": 1}, 3, {"local": 1, "diverse": 2}),
    # Equal remainders (0.5 each) but unequal weights: the larger weight wins.
    ({"local": 0.75, "explore": 0.25}, 2, {"local": 2, "explore": 0}),
    # Weights need not sum to one.
    ({"local": 2, "diverse": 1, "explore": 1}, 8, {"local": 4, "diverse": 2, "explore": 2}),
    # 0.1 + 0.2 + 0.7 is 0.9999999999999999 in floating point; the result must still be exact.
    ({"local": 0.1, "diverse": 0.2, "explore": 0.7}, 10, {"local": 1, "diverse": 2, "explore": 7}),
    ({"local": 1.0}, 4, {"local": 4})])
def test_largest_remainder_quotas(weights, total, expected):
    quotas = allocate_quotas(weights, total)
    assert quotas == expected and sum(quotas.values()) == total


def test_quota_helper_validates_its_arguments():
    for weights, total in [({}, 1), ({"local": 0}, 1), ({"local": -1}, 1), ({"local": math.nan}, 1),
                           ({"local": math.inf}, 1), ({"local": 1, "diverse": math.inf}, 5),
                           ({"local": 1}, -1), ({"local": 1}, True), ({"local": 1}, 1.5)]:
        with pytest.raises(ValueError, match="allocate_quotas needs positive finite weights"):
            allocate_quotas(weights, total)


def exact_largest_remainder(weights, total):
    """Largest remainder in exact rational arithmetic (weights read as the decimals they are written as)."""
    share = {m: Fraction(repr(w)) for m, w in weights.items()}
    norm = sum(share.values())
    exact = {m: total * w / norm for m, w in share.items()}
    quotas = {m: math.floor(x) for m, x in exact.items()}
    order = sorted(share, key=lambda m: (-(exact[m] - quotas[m]), -share[m], m))
    for mode in order[:total - sum(quotas.values())]:
        quotas[mode] += 1
    return quotas


@pytest.mark.parametrize("weights, total, expected", [
    # Remainders that tie exactly on paper but differ in the last float bits: the larger weight must win the spare slot.
    # 0.1 : 0.1 : 0.4 over 2 slots is 1/3 : 1/3 : 4/3; floors 0, 0, 1; the three remainders are all 1/3.
    ({"local": 0.1, "diverse": 0.1, "explore": 0.4}, 2, {"local": 0, "diverse": 0, "explore": 2}),
    # 0.1 : 0.2 : 0.7 over 2 slots is 0.2 : 0.4 : 1.4; the 0.4 remainders of diverse and explore tie, explore weighs more.
    ({"local": 0.1, "diverse": 0.2, "explore": 0.7}, 2, {"local": 0, "diverse": 0, "explore": 2}),
    ({"local": 0.1, "diverse": 0.4, "explore": 0.1}, 2, {"local": 0, "diverse": 2, "explore": 0}),
    ({"local": 0.4, "diverse": 0.1, "explore": 0.1}, 2, {"local": 2, "diverse": 0, "explore": 0}),
    # 0.1 : 0.2 : 0.3 over 3 slots is 0.5 : 1.0 : 1.5; local and explore tie at 0.5, explore weighs more.
    ({"local": 0.1, "diverse": 0.2, "explore": 0.3}, 3, {"local": 0, "diverse": 1, "explore": 2}),
    ({"local": 0.1, "diverse": 0.1, "explore": 0.7}, 3, {"local": 0, "diverse": 0, "explore": 3}),
    ({"local": 0.3, "diverse": 0.2, "explore": 0.1}, 3, {"local": 2, "diverse": 1, "explore": 0})])
def test_remainder_ties_are_decided_on_paper_not_by_float_noise(weights, total, expected):
    assert allocate_quotas(weights, total) == expected == exact_largest_remainder(weights, total)


def test_quotas_agree_with_exact_arithmetic_across_many_weights_and_totals():
    values = [0.1, 0.2, 0.3, 0.4, 0.6, 0.7, 0.15, 0.35, 1, 3]
    modes = ["local", "diverse", "explore"]
    for size in (2, 3):
        for combo in itertools.product(values, repeat=size):
            weights = dict(zip(modes, combo))
            for total in range(0, 10):
                quotas = allocate_quotas(weights, total)
                assert quotas == exact_largest_remainder(weights, total), (weights, total)
                assert sum(quotas.values()) == total


@pytest.mark.parametrize("weights, expected", [
    ({"a": 1e308, "b": 1e308}, {"a": 3, "b": 2}),              # the weights' sum (and sum * total) overflows a float
    ({"a": 1.7e308, "b": 1.7e308, "c": 1.7e308}, {"a": 2, "b": 2, "c": 1}),
    ({"a": 1e308, "b": 1e-300}, {"a": 5, "b": 0}),              # a weight far below the largest earns nothing
    ({"a": 5e-324, "b": 1e-300}, {"a": 0, "b": 5}),
    ({"a": 5e-324, "b": 5e-324}, {"a": 3, "b": 2}),              # denormal weights, equal: the mode name decides
    ({"a": 1e-320, "b": 1e-320}, {"a": 3, "b": 2}),
    ({"a": 3e300, "b": 1e300}, {"a": 4, "b": 1})])               # 3 : 1 over 5 slots is 3.75 : 1.25
def test_quotas_do_not_overflow_or_underflow_for_extreme_finite_weights(weights, expected):
    quotas = allocate_quotas(weights, 5)
    assert quotas == expected and sum(quotas.values()) == 5


def test_selection_works_with_huge_validated_allocation_weights():
    # SelectionConfig accepts any finite positive weight; their sum is infinite as a float, which must not break select().
    config = potency_only(mode_allocation={"local": 1e308, "diverse": 1e308})
    assert config.mode_allocation == {"diverse": 1e308, "local": 1e308}
    rows = [row("l0", MOLS["aspirin"], -9.0), row("l1", MOLS["caffeine"], -8.9), row("d0", MOLS["indole"], -5.0),
            row("d1", MOLS["nicotine"], -4.9)]
    context = {"generation": generation([(rows[0], "local"), (rows[1], "local"), (rows[2], "diverse"),
                                         (rows[3], "diverse")])}
    selection, report = make(config).select_detailed(rows, 3, context)
    assert report["quotas"] == {"local": 1, "diverse": 2}  # an equal split of 3 slots: the spare goes to "diverse" by name
    assert ids(selection) == ["d0", "d1", "l0"]  # remaining quota D2 L1, then a D1/L1 tie broken by name, then L
    tiny = potency_only(mode_allocation={"local": 5e-324, "diverse": 5e-324})
    assert make(tiny).select_detailed(rows, 3, context)[1]["quotas"] == report["quotas"]
    json.dumps(report, allow_nan=False)


def test_quotas_reach_every_mode_and_slots_are_served_by_remaining_quota_then_weight_then_name():
    plan = ([("l%d" % i, name, -9.9 + 0.1 * i, "local") for i, name in enumerate(
                ["aspirin", "paracetamol", "ibuprofen", "naproxen", "caffeine"])]
            + [("d%d" % i, name, -8.9 + 0.1 * i, "diverse") for i, name in enumerate(
                ["diazepam", "nicotine", "metformin", "lidocaine"])]
            + [("e%d" % i, name, -7.9 + 0.1 * i, "explore") for i, name in enumerate(
                ["propranolol", "sulfanilamide", "amidine"])])
    rows = [row(cid, MOLS[name], score) for cid, name, score, _ in plan]
    context = {"generation": generation([(r, p[3]) for r, p in zip(rows, plan)])}
    config = potency_only(mode_allocation={"local": 0.5, "diverse": 0.3, "explore": 0.2})
    selection, report = make(config).select_detailed(rows, 10, context)
    assert report["quotas"] == {"local": 5, "diverse": 3, "explore": 2}
    by_id = ranked(report)
    sequence = [by_id[i]["mode"] for i in ids(selection)]
    # Remaining quotas (L5 D3 E2) -> L L L(tie L3/D3: weight) D L(tie of three: weight) D E L D E.
    assert sequence == ["local", "local", "local", "diverse", "local", "diverse", "explore", "local", "diverse",
                        "explore"]
    # Within a mode, the better-predicted molecule goes first, and the worst predictions of diverse/explore are cut.
    assert ids(selection) == ["l0", "l1", "l2", "d0", "l3", "d1", "e0", "l4", "d2", "e1"]
    assert {i for i in ids(selection) if i.startswith("e")} == {"e0", "e1"}  # explore is not crowded out by local
    # Without quotas the same potency ranking gives 5 local, 4 diverse and only 1 explore molecule: the quotas moved
    # a slot from diverse to explore.
    plain = ranked(make(potency_only()).select_detailed(rows, 10, context)[1])
    chosen = [e["mode"] for e in plain.values() if e["selected"]]
    assert {m: chosen.count(m) for m in ("local", "diverse", "explore")} == {"local": 5, "diverse": 4, "explore": 1}


def test_limit_smaller_than_the_number_of_modes():
    rows = [row("l", MOLS["aspirin"], -9.0), row("d", MOLS["caffeine"], -8.0), row("e", MOLS["indole"], -7.0)]
    context = {"generation": generation([(rows[0], "local"), (rows[1], "diverse"), (rows[2], "explore")])}
    config = potency_only(mode_allocation={"local": 0.5, "diverse": 0.3, "explore": 0.2})
    selection, report = make(config).select_detailed(rows, 2, context)
    assert report["quotas"] == {"local": 1, "diverse": 1, "explore": 0}
    assert ids(selection) == ["l", "d"]
    # The explore molecule never competed for a slot, which is what limit_reached means.
    assert ranked(report)["e"]["blocked_by"] == "limit_reached" and ranked(report)["e"]["selected"] is False
    one, one_report = make(config).select_detailed(rows, 1, context)
    assert ids(one) == ["l"] and one_report["quotas"] == {"local": 1, "diverse": 0, "explore": 0}


def test_modes_without_candidates_are_dropped_and_the_allocation_renormalized():
    rows = [row("l%d" % i, MOLS[n], -9.0 + 0.1 * i) for i, n in enumerate(["aspirin", "caffeine", "indole", "nicotine",
                                                                         "diazepam", "lidocaine"])]
    rows += [row("d%d" % i, MOLS[n], -7.0 + 0.1 * i) for i, n in enumerate(["metformin", "naproxen", "naphthol"])]
    modes = [(r, "local" if r["candidate_id"].startswith("l") else "diverse") for r in rows]
    config = potency_only(mode_allocation={"local": 0.5, "diverse": 0.3, "explore": 0.2})
    selection, report = make(config).select_detailed(rows, 8, {"generation": generation(modes)})
    # No explore candidates: weights 0.5 : 0.3 over 8 slots -> exactly 5 and 3 (explore is absent from the quotas).
    assert report["quotas"] == {"local": 5, "diverse": 3}
    assert sorted(ranked(report)[i]["mode"] for i in ids(selection)) == ["diverse"] * 3 + ["local"] * 5


def test_an_unfillable_quota_spills_to_the_best_feasible_candidate_of_any_mode():
    rows = [row("l%d" % i, MOLS[n], -9.0 + 0.1 * i) for i, n in enumerate(["aspirin", "caffeine", "indole", "nicotine"])]
    rows.append(row("d0", MOLS["diazepam"], -5.0))
    modes = [(r, "local" if r["candidate_id"].startswith("l") else "diverse") for r in rows]
    config = potency_only(mode_allocation={"local": 0.5, "diverse": 0.5})
    selection, report = make(config).select_detailed(rows, 4, {"generation": generation(modes)})
    assert report["quotas"] == {"local": 2, "diverse": 2}  # entitlements, though there is only one diverse molecule
    # Tie on remaining quota and weight -> "diverse" first; then local, local; the unfillable diverse slot spills to local.
    assert ids(selection) == ["d0", "l0", "l1", "l2"]
    assert ranked(report)["l3"]["blocked_by"] == "outranked"


def test_a_quota_blocked_by_the_similarity_cap_spills_too():
    # Both diverse molecules are near-duplicates, so only one can be selected whatever the quota says.
    rows = [row("l0", MOLS["aspirin"], -9.0), row("l1", MOLS["caffeine"], -8.9), row("l2", MOLS["nicotine"], -8.8),
            row("d0", MOLS["toluidine"], -5.0), row("d1", MOLS["ethylaniline"], -4.9)]
    modes = [(r, "local" if r["candidate_id"].startswith("l") else "diverse") for r in rows]
    config = potency_only(mode_allocation={"local": 0.5, "diverse": 0.5}, max_similarity=0.40)
    selection, report = make(config).select_detailed(rows, 4, {"generation": generation(modes)})
    assert report["quotas"] == {"local": 2, "diverse": 2}
    assert ids(selection) == ["d0", "l0", "l1", "l2"]
    assert ranked(report)["d1"]["blocked_by"] == "similar_to:d0@0.45"


def test_unknown_mode_has_no_quota_and_only_receives_spilled_slots():
    rows = [row("l0", MOLS["aspirin"], -9.0), row("l1", MOLS["caffeine"], -8.9),
            row("u0", MOLS["indole"], -9.9), row("u1", MOLS["nicotine"], -9.8)]  # no provenance, no parent: unknown
    context = {"generation": generation([(rows[0], "local"), (rows[1], "local")])}
    config = potency_only(mode_allocation={"local": 1.0})
    two, report = make(config).select_detailed(rows, 2, context)
    assert ids(two) == ["l0", "l1"] and report["quotas"] == {"local": 2}  # unknown molecules out-predict them but wait
    assert {ranked(report)[u]["blocked_by"] for u in ("u0", "u1")} == {"limit_reached"}
    three, _ = make(config).select_detailed(rows, 3, context)
    assert ids(three) == ["l0", "l1", "u0"]  # the third slot's local quota is unfillable and spills to the best unknown
    assert report["modes"] == {"local": 2, "unknown": 2}


def warning_rows():
    return [row("l0", MOLS["aspirin"], -9.0, parent="seed"), row("l1", MOLS["caffeine"], -8.9, parent="seed"),
            row("u0", MOLS["indole"], -9.9), row("u1", MOLS["nicotine"], -9.8)]  # the last two have no provenance


def test_warnings_say_when_quotas_cannot_reach_candidates_without_a_recorded_mode():
    rows = warning_rows()
    context = {"generation": generation([(rows[0], "local"), (rows[1], "local")])}
    config = potency_only(mode_allocation={"local": 1.0})
    _, report = make(config).select_detailed(rows, 3, context)
    [warning] = report["warnings"]  # a context was supplied, so only the unknown-mode warning applies
    assert "2 of 4 pool candidates" in warning and "mode 'unknown'" in warning
    assert "quotas cannot be applied" in warning and "spill slots" in warning
    json.dumps(report, allow_nan=False)
    # The warning is about the pool: an unknown-mode candidate that was excluded does not count.
    extra = row("salt", "CC.CC", -9.95)
    checked = make(SelectionConfig(require_dockable=True, w_potency=1, w_diversity=0, w_novelty=0, max_per_scaffold=None,
                                   max_similarity=1.0, mode_allocation={"local": 1.0}))
    _, report = checked.select_detailed([*rows, extra], 3, context)
    assert report["excluded"] == [{"candidate_id": "salt", "reasons": ["not_dockable:multiple_fragments"]}]
    assert "2 of 4 pool candidates" in report["warnings"][0]
    # Nothing unknown left in the pool, nothing to warn about.
    assert make(config).select_detailed(rows[:2], 2, context)[1]["warnings"] == []


def test_warnings_say_when_provenance_was_unavailable_and_come_in_a_fixed_order():
    rows = warning_rows()
    config = potency_only(mode_allocation={"local": 0.7, "diverse": 0.3})
    _, report = make(config).select_detailed(rows, 3)  # no context at all
    provenance, unknown = report["warnings"]
    assert "no context was supplied" in provenance and "provenance was unavailable" in provenance
    assert "2 of 4 pool candidates" in unknown
    assert report["context_used"] is False
    # An empty context is still a context: provenance is "available" (just empty), so only the unknown count remains.
    _, with_context = make(config).select_detailed(rows, 3, {})
    assert with_context["warnings"] == [unknown]
    # Deterministic: the same call gives the same warnings, whatever the input order.
    assert make(config).select_detailed(rows[::-1], 3)[1]["warnings"] == report["warnings"]
    # When nothing has a parent either, every candidate is unknown.
    bare = [row("a", MOLS["aspirin"], -9.0), row("b", MOLS["caffeine"], -8.0)]
    assert "2 of 2 pool candidates" in make(config).select_detailed(bare, 1)[1]["warnings"][1]


def test_there_are_no_warnings_without_a_mode_allocation_or_when_every_mode_is_known():
    rows = warning_rows()
    # No quotas: unknown candidates and a missing context are harmless.
    assert make(potency_only()).select_detailed(rows, 3)[1]["warnings"] == []
    assert make(potency_only()).select_detailed(rows, 3, {"attempts": []})[1]["warnings"] == []
    known = [rows[0], rows[1]]
    context = {"generation": generation([(known[0], "local"), (known[1], "diverse")])}
    config = potency_only(mode_allocation={"local": 0.5, "diverse": 0.5})
    assert make(config).select_detailed(known, 2, context)[1]["warnings"] == []
    # The key is always there; an empty pool has no unknown candidates, only the missing context to report.
    [only] = make(config).select_detailed([], 3)[1]["warnings"]
    assert "no context was supplied" in only
    assert make(config).select_detailed(known, 0, context)[1]["warnings"] == []


def test_without_a_mode_allocation_there_are_no_quotas():
    rows = [row("a", MOLS["aspirin"], -9.0), row("b", MOLS["caffeine"], -8.0)]
    _, report = make(potency_only()).select_detailed(rows, 1)
    assert report["quotas"] is None


# provenance
def test_modes_come_from_the_designer_records_then_parent_id_then_unknown():
    r1 = row("r1", MOLS["aspirin"], -9.0)                     # recorded as diverse; no parent
    r2 = row("r2", MOLS["caffeine"], -8.0, parent="seed")     # no record; has a parent -> local
    r3 = row("r3", MOLS["indole"], -7.0)                      # neither -> unknown
    r4 = row("r4", MOLS["nicotine"], -6.0, parent="seed")     # a parent, but the Designer recorded it as explore
    outsider = row("zz", MOLS["diazepam"], -5.0)              # in the records but not among the candidates
    context = {"generation": generation([(r1, "diverse"), (r4, "explore"), (outsider, "local")])}
    selector = make(potency_only())
    _, report = selector.select_detailed([r1, r2, r3, r4], 4, context)
    assert {k: v["mode"] for k, v in ranked(report).items()} == {
        "r1": "diverse", "r2": "local", "r3": "unknown", "r4": "explore"}
    assert report["modes"] == {"local": 1, "diverse": 1, "explore": 1, "unknown": 1}
    # Without a context, the only signal is the parent id.
    _, report = selector.select_detailed([r1, r2, r3, r4], 4)
    assert {k: v["mode"] for k, v in ranked(report).items()} == {
        "r1": "unknown", "r2": "local", "r3": "unknown", "r4": "local"}
    assert report["context_used"] is False
    # A context without designer records behaves like no provenance at all.
    _, report = selector.select_detailed([r1, r2, r3, r4], 4, {"round_id": 2, "generation": {"proposals": []}})
    assert {k: v["mode"] for k, v in ranked(report).items()}["r4"] == "local"


# exclusions
def test_reference_members_are_never_selected_unless_the_switch_is_off():
    reference = ReferenceSet([MOLS["aspirin"], MOLS["caffeine"]])
    known = row("known", "OC(=O)c1ccccc1OC(C)=O", -12.0)  # aspirin written differently
    new = row("new", MOLS["indole"], -8.0)
    selection, report = make(SelectionConfig(require_dockable=False), reference=reference).select_detailed(
        [known, new], 2)
    assert ids(selection) == ["new"]
    assert report["excluded"] == [{"candidate_id": "known", "reasons": ["reference_member"]}]
    assert report["counts"] == {"candidates": 2, "excluded": 1, "pool": 1, "selected": 1}
    assert [e["candidate_id"] for e in report["ranked"]] == ["new"]
    # The excluded molecule does not distort potency normalization: the one remaining molecule is the pool's best.
    assert ranked(report)["new"]["potency_term"] == 1.0 and ranked(report)["new"]["pool_rank"] == 1
    off = SelectionConfig(require_dockable=False, exclude_reference_members=False)
    assert ids(make(off, reference=reference).select([known, new], 2)) == ["known", "new"] or \
        set(ids(make(off, reference=reference).select([known, new], 2))) == {"known", "new"}


def test_non_dockable_molecules_are_excluded_with_their_reason_codes():
    good = row("good", MOLS["aspirin"], -8.0)
    salt, radical = row("salt", "CC.CC", -12.0), row("radical", "[CH3]", -11.0)
    both = row("both", "[CH3].[CH3]", -10.0)
    config = SelectionConfig(require_dockable=True, max_per_scaffold=None, max_similarity=1.0)
    selector = make(config)
    selection, report = selector.select_detailed([good, salt, radical, both], 4)
    assert ids(selection) == ["good"]
    assert report["excluded"] == [
        {"candidate_id": "both", "reasons": ["not_dockable:radical+multiple_fragments"]},
        {"candidate_id": "radical", "reasons": ["not_dockable:radical"]},
        {"candidate_id": "salt", "reasons": ["not_dockable:multiple_fragments"]}]  # sorted by candidate_id
    assert ranked(report)["good"]["potency_term"] == 1.0  # normalized over the pool only
    # Turning the requirement off docks them all (they are still ranked by their predictions).
    off = make(SelectionConfig(require_dockable=False, max_per_scaffold=None, max_similarity=1.0))
    assert set(ids(off.select([good, salt, radical, both], 4))) == {"good", "salt", "radical", "both"}


def test_embedding_failures_are_excluded_when_the_checker_embeds():
    good, strained = row("good", MOLS["caffeine"], -8.0), row("strained", "[C@H]12CC[C@@H](C1)CC2", -12.0)
    config = SelectionConfig(require_dockable=True, max_per_scaffold=None, max_similarity=1.0)
    _, report = make(config, embed=True).select_detailed([good, strained], 2)
    assert report["excluded"] == [{"candidate_id": "strained", "reasons": ["not_dockable:embedding_failed"]}]
    selection, _ = make(config, embed=False).select_detailed([good, strained], 2)  # structural checks only
    assert set(ids(selection)) == {"good", "strained"}


def test_a_molecule_that_cannot_be_embedded_in_time_is_excluded_instead_of_stalling_the_selection():
    good, slow = row("good", MOLS["caffeine"], -8.0), row("slow", SLOW_UNEMBEDDABLE, -12.0)
    config = SelectionConfig(require_dockable=True, max_per_scaffold=None, max_similarity=1.0)
    checker = DockabilityChecker(backend="rdkit", embedding_timeout_seconds=1)
    selector = PortfolioSelector(FingerprintSpec(), config, None, checker)
    started = time.monotonic()
    selection, report = selector.select_detailed([good, slow], 2)
    assert time.monotonic() - started < 15  # bounded by pool size x timeout, not the 28-48 s one molecule would take
    assert ids(selection) == ["good"]
    assert report["excluded"] == [{"candidate_id": "slow", "reasons": ["not_dockable:embedding_timeout"]}]
    assert report["counts"] == {"candidates": 2, "excluded": 1, "pool": 1, "selected": 1}


def test_a_heavy_atom_limit_on_the_checker_excludes_oversized_molecules_before_any_embedding(monkeypatch):
    good, big = row("good", MOLS["caffeine"], -8.0), row("big", SLOW_UNEMBEDDABLE, -12.0)  # big has 31 heavy atoms
    embedded = []
    real = rdDistGeom.EmbedMolecule
    monkeypatch.setattr(rdDistGeom, "EmbedMolecule", lambda mol, params: embedded.append(mol.GetNumAtoms()) or real(mol, params))
    config = SelectionConfig(require_dockable=True, max_per_scaffold=None, max_similarity=1.0)
    selector = PortfolioSelector(FingerprintSpec(), config, None, DockabilityChecker(backend="rdkit", max_heavy_atoms=30))
    started = time.monotonic()
    selection, report = selector.select_detailed([good, big], 2)
    assert time.monotonic() - started < 3
    assert ids(selection) == ["good"]
    assert report["excluded"] == [{"candidate_id": "big", "reasons": ["not_dockable:too_many_heavy_atoms"]}]
    assert embedded == [24]  # caffeine (14 heavy atoms and 10 hydrogens) was embedded; the oversized molecule never was


def test_a_molecule_can_be_excluded_for_both_reasons():
    reference = ReferenceSet(["CC.CC"])
    selector = make(SelectionConfig(require_dockable=True), reference=reference)
    _, report = selector.select_detailed([row("x", "CC.CC", -9.0), row("y", MOLS["aspirin"], -8.0)], 1)
    assert report["excluded"] == [{"candidate_id": "x", "reasons": ["reference_member", "not_dockable:multiple_fragments"]}]


def test_everything_excluded_gives_an_empty_selection_and_a_full_report():
    reference = ReferenceSet([MOLS["aspirin"]])
    selection, report = make(SelectionConfig(require_dockable=False), reference=reference).select_detailed(
        [row("known", MOLS["aspirin"], -9.0)], 3)
    assert selection == [] and report["ranked"] == [] and report["counts"] == {
        "candidates": 1, "excluded": 1, "pool": 0, "selected": 0}


# edge inputs
def test_limit_zero_and_no_candidates_return_an_empty_selection_with_a_report():
    rows = [row("a", MOLS["aspirin"], -9.0), row("b", MOLS["caffeine"], -8.0)]
    selector = make(potency_only(mode_allocation={"local": 1.0}))
    selection, report = selector.select_detailed(rows, 0)
    assert selection == [] and selector.last_report is report
    assert report["limit"] == 0 and report["selected"] == [] and report["counts"] == {
        "candidates": 2, "excluded": 0, "pool": 2, "selected": 0}
    assert report["quotas"] == {}  # no allocated mode has candidates, so there is nothing to apportion
    assert [e["blocked_by"] for e in report["ranked"]] == ["limit_reached", "limit_reached"]
    selection, report = selector.select_detailed([], 5)
    assert selection == [] and report["counts"] == {"candidates": 0, "excluded": 0, "pool": 0, "selected": 0}
    assert report["ranked"] == [] and report["modes"] == {} and report["quotas"] == {}
    assert make(potency_only()).select_detailed([], 5)[1]["quotas"] is None
    json.dumps(report, allow_nan=False)


def test_one_candidate_is_selected_with_full_potency():
    selection, report = make().select_detailed([row("only", MOLS["aspirin"], -3.0)], 5)
    assert ids(selection) == ["only"] and report["ranked"][0]["potency_term"] == 1.0


def test_a_single_slot_is_given_to_the_best_candidate_and_ties_go_to_the_smaller_id():
    # Ids chosen so that their order differs from the order of the reversed strings, which a sloppy tie-break might use.
    tied = [row("b1", MOLS["aspirin"], -9.0), row("a2", MOLS["caffeine"], -9.0), row("c0", MOLS["indole"], -9.0)]
    assert ids(make(potency_only()).select(tied, 3)) == ["a2", "b1", "c0"]
    _, report = make(potency_only()).select_detailed(tied, 1)
    assert [e["pool_rank"] for e in report["ranked"]] == [1, 2, 3]
    assert [e["candidate_id"] for e in report["ranked"]] == ["a2", "b1", "c0"]
    assert {e["potency_term"] for e in report["ranked"]} == {0.5}  # three equal values share the average rank


def test_pool_rank_follows_the_prediction_then_the_candidate_id_whatever_the_input_order():
    # The tied ids are chosen so that neither their last characters (9, 5, 2) nor the order they are given in
    # (p5, k9, m2) sorts like the ids themselves (k9 < m2 < p5).
    best, worst = row("z0", MOLS["aspirin"], -9.5), row("a0", MOLS["nicotine"], -8.0)  # a0 has the smallest id and ranks last
    tied = [row("p5", MOLS["caffeine"], -9.0), row("k9", MOLS["indole"], -9.0), row("m2", MOLS["diazepam"], -9.0)]
    expected = ["z0", "k9", "m2", "p5", "a0"]
    selector = make(potency_only())
    for order in itertools.permutations([best, *tied, worst]):
        selection, report = selector.select_detailed(list(order), 4)
        assert [e["candidate_id"] for e in report["ranked"]] == expected
        assert [e["pool_rank"] for e in report["ranked"]] == [1, 2, 3, 4, 5]
        assert ids(selection) == expected[:4]
        assert [s["reason"].split(" | ")[2].split("(")[1] for s in selection] == [
            f"pool rank {rank}/5)" for rank in (1, 2, 3, 4)]
    # The three equal predictions share one average rank (rank 2 of 0..4 from the bottom), so one potency value.
    assert {e["candidate_id"]: e["potency_term"] for e in report["ranked"]} == {
        "z0": 1.0, "k9": 0.5, "m2": 0.5, "p5": 0.5, "a0": 0.0}


def test_maximize_direction_end_to_end():
    pool = [row("a", MOLS["aspirin"], 7.0, direction="maximize", endpoint="pIC50", units="log"),
            row("b", MOLS["caffeine"], 9.0, direction="maximize", endpoint="pIC50", units="log"),
            row("c", MOLS["indole"], 8.0, direction="maximize", endpoint="pIC50", units="log")]
    selection, report = make(potency_only()).select_detailed(pool, 2)
    assert ids(selection) == ["b", "c"]
    assert selection[0]["reason"].startswith("portfolio_v1 | mode=unknown | predicted=9.000 log (pool rank 1/3)")
    assert [(e["candidate_id"], e["potency_term"]) for e in report["ranked"]] == [("b", 1.0), ("c", 0.5), ("a", 0.0)]


# determinism, contract, report
def scenario():
    names = ["aspirin", "paracetamol", "ibuprofen", "naproxen", "caffeine", "diazepam", "nicotine", "metformin",
             "lidocaine", "propranolol", "sulfanilamide", "amidine", "toluidine", "indole", "naphthol", "guanidine"]
    scores = [-9.1, -9.1, -8.7, -8.2, -8.0, -9.4, -7.7, -6.0, -8.8, -9.0, -7.0, -8.1, -9.6, -8.3, -8.3, -5.0]
    rows = [row(f"mol_{i:02d}", MOLS[n], s, parent="seed" if i % 3 == 0 else None)
            for i, (n, s) in enumerate(zip(names, scores))]
    modes = [(r, ("diverse", "explore")[i % 2]) for i, r in enumerate(rows) if i % 3 != 0]
    attempts = [{"candidate_id": "old", "canonical_smiles": FP.canonical(MOLS["methylindole"]), "status": "completed"}]
    reference = ReferenceSet([MOLS["aspirin"], MOLS["guanidine"], MOLS["toluidine"]])
    return rows, {"round_id": 2, "generation": generation(modes), "attempts": attempts}, reference


def test_selection_does_not_depend_on_input_order():
    rows, context, reference = scenario()
    config = SelectionConfig(mode_allocation={"local": 0.4, "diverse": 0.3, "explore": 0.3}, max_per_scaffold=2,
                             require_dockable=True)
    selector = make(config, reference=reference)
    baseline = selector.select_detailed(rows, 8, context)
    assert len(baseline[0]) == 8
    rng = random.Random(0)
    for _ in range(5):
        shuffled = rng.sample(rows, len(rows))
        assert selector.select_detailed(shuffled, 8, context) == baseline
    again = make(config, reference=reference).select_detailed(rows, 8, context)  # a fresh instance agrees
    assert again == baseline and json.dumps(again[1], sort_keys=True) == json.dumps(baseline[1], sort_keys=True)


def test_every_selection_satisfies_the_controller_contract():
    rows, context, reference = scenario()
    config = SelectionConfig(mode_allocation={"local": 0.4, "diverse": 0.3, "explore": 0.3}, require_dockable=True)
    selector = make(config, reference=reference)
    allowed = {r["candidate_id"] for r in rows}
    for limit in (0, 1, 4, 8, 50):
        selection = selector.select(rows, limit, context)
        assert isinstance(selection, list) and len(selection) <= limit
        assert all(set(s) == {"candidate_id", "reason"} for s in selection)
        assert len(set(ids(selection))) == len(selection) and set(ids(selection)) <= allowed
        assert all(isinstance(s["reason"], str) and "\n" not in s["reason"] and REASON_FORMAT.match(s["reason"])
                   for s in selection)
        assert [int(s["reason"].rsplit("slot=", 1)[1].split("/")[0]) for s in selection] == list(
            range(1, len(selection) + 1))


def test_reason_and_report_for_a_small_case_worked_out_by_hand():
    a, b, c = (row("a", MOLS["toluidine"], -9.0), row("b", MOLS["ethylaniline"], -8.0), row("c", MOLS["indole"], -7.0))
    selector = make(potency_only())
    selection, report = selector.select_detailed([c, a, b], 2)
    s_ab = sim(MOLS["toluidine"], MOLS["ethylaniline"])
    assert selection == [
        {"candidate_id": "a", "reason": "portfolio_v1 | mode=unknown | predicted=-9.000 kcal/mol (pool rank 1/3) | "
                                        "utility=1.000 | novelty=n/a | nearest_selected=n/a | slot=1/2"},
        {"candidate_id": "b", "reason": "portfolio_v1 | mode=unknown | predicted=-8.000 kcal/mol (pool rank 2/3) | "
                                        f"utility=0.500 | novelty=n/a | nearest_selected={s_ab:.2f} | slot=2/2"}]
    scaffolds = {"a": BENZENE, "b": BENZENE, "c": "C1CCC2CCCC2C1"}
    assert report == {
        "schema_version": 1, "backend": "portfolio_selector_v1", "config": selector.config.to_dict(), "limit": 2,
        "context_used": False, "counts": {"candidates": 3, "excluded": 0, "pool": 3, "selected": 2}, "quotas": None,
        "modes": {"unknown": 3},
        "epsilon": {"n_requested": 0, "n_filled": 0, "n_scaffold_cap": 0, "n_fallback": 0,
                    "pool": "scaffold_cap", "picks": []},
        "excluded": [], "warnings": [],
        "ranked": [
            {"candidate_id": "a", "mode": "unknown", "predicted": -9.0, "pool_rank": 1, "potency_term": 1.0,
             "novelty": None, "scaffold": scaffolds["a"], "selected": True, "slot": 1, "utility": 1.0,
             "epsilon_pick": False, "blocked_by": None},
            {"candidate_id": "b", "mode": "unknown", "predicted": -8.0, "pool_rank": 2, "potency_term": 0.5,
             "novelty": None, "scaffold": scaffolds["b"], "selected": True, "slot": 2, "utility": 0.5,
             "epsilon_pick": False, "blocked_by": None},
            {"candidate_id": "c", "mode": "unknown", "predicted": -7.0, "pool_rank": 3, "potency_term": 0.0,
             "novelty": None, "scaffold": scaffolds["c"], "selected": False, "slot": None, "utility": None,
             "epsilon_pick": False, "blocked_by": "outranked"}],
        "selected": ["a", "b"]}


def test_report_is_json_safe_complete_and_remembered():
    rows, context, reference = scenario()
    # Excluded as reference members: this one and the scenario's own aspirin, toluidine and guanidine.
    rows.append(row("known", MOLS["aspirin"], -9.9))
    rows.append(row("frag", "CC.CC", -9.9))  # excluded: not dockable
    config = SelectionConfig(mode_allocation={"local": 0.4, "diverse": 0.3, "explore": 0.3}, require_dockable=True)
    selector = make(config, reference=reference)
    selection, report = selector.select_detailed(rows, 6, context)
    assert selector.last_report is report
    assert json.loads(json.dumps(report, allow_nan=False)) == report  # no NaN/inf, only JSON types
    assert set(report) == {"schema_version", "backend", "config", "limit", "context_used", "counts", "quotas", "modes",
                           "epsilon", "excluded", "warnings", "ranked", "selected"}
    assert report["warnings"] == []  # no quotas weakened: every pool member has a recorded mode
    assert report["epsilon"] == {"n_requested": 0, "n_filled": 0, "n_scaffold_cap": 0, "n_fallback": 0,
                                 "pool": "scaffold_cap", "picks": []}
    assert report["selected"] == ids(selection) and report["context_used"] is True
    assert report["counts"] == {"candidates": 18, "excluded": 5, "pool": 13, "selected": len(selection)}
    assert sum(report["modes"].values()) == 18 and set(report["modes"]) <= {"local", "diverse", "explore", "unknown"}
    assert sum(report["quotas"].values()) == min(6, 13)
    assert [e["candidate_id"] for e in report["excluded"]] == ["frag", "known", "mol_00", "mol_12", "mol_15"]
    ranking = report["ranked"]
    assert [e["pool_rank"] for e in ranking] == list(range(1, 14))
    assert [e["predicted"] for e in ranking] == sorted(e["predicted"] for e in ranking)  # best (lowest) first
    assert {e["candidate_id"] for e in ranking if e["selected"]} == set(ids(selection))
    for entry in ranking:
        assert set(entry) == {"candidate_id", "mode", "predicted", "pool_rank", "potency_term", "novelty", "scaffold",
                              "selected", "slot", "utility", "epsilon_pick", "blocked_by"}
        assert entry["epsilon_pick"] is False
        assert (entry["blocked_by"] is None) == entry["selected"]
        assert (entry["slot"] is not None) == entry["selected"] == (entry["utility"] is not None)
        assert 0.0 <= entry["potency_term"] <= 1.0 and 0.0 <= entry["novelty"] <= 1.0
        if not entry["selected"]:
            assert re.fullmatch(r"similar_to:\S+@\d\.\d\d|scaffold_cap:\S+|outranked|limit_reached", entry["blocked_by"])
    again = selector.select_detailed(rows, 3, context)[1]
    assert selector.last_report is again and again is not report and again["limit"] == 3


def test_blocked_by_names_the_most_recent_reason_judged_against_the_final_selection():
    # b is similar to a; c shares a's scaffold once the cap of one is used; d simply loses when slots are scarce.
    a, b = row("a", MOLS["toluidine"], -9.9), row("b", MOLS["ethylaniline"], -9.8)
    c, d = row("c", MOLS["paracetamol"], -9.7), row("d", MOLS["indole"], -9.6)
    config = potency_only(max_per_scaffold=1, max_similarity=0.40)
    selection, report = make(config).select_detailed([a, b, c, d], 2)
    assert ids(selection) == ["a", "d"]
    assert {k: v["blocked_by"] for k, v in ranked(report).items() if not v["selected"]} == {
        "b": "similar_to:a@0.45", "c": f"scaffold_cap:{BENZENE}"}
    more, report = make(potency_only()).select_detailed([a, b, c, d], 2)
    assert ids(more) == ["a", "b"]
    assert {k: v["blocked_by"] for k, v in ranked(report).items() if not v["selected"]} == {
        "c": "outranked", "d": "outranked"}


def test_similarity_blocks_name_the_most_similar_selected_molecule_not_just_the_first():
    first, second = row("a", MOLS["indole"], -9.9), row("c", MOLS["toluidine"], -9.8)
    blocked = row("b", MOLS["xylidine"], -9.7)  # 0.45 to toluidine, only 0.10 to indole
    selection, report = make(potency_only(max_similarity=0.40)).select_detailed([first, second, blocked], 3)
    assert ids(selection) == ["a", "c"]
    assert ranked(report)["b"]["blocked_by"] == "similar_to:c@0.45"


def test_a_blocked_molecule_equally_similar_to_two_selected_ones_names_the_earlier_slot():
    # Para-substituted phenylacetamides: methyl is exactly as similar to isopropyl as to methoxy (17/27), while the
    # isopropyl and methoxy analogs are less similar to each other (17/31), so a cap between the two admits both.
    methyl, isopropyl, methoxy = "Cc1ccc(CC(N)=O)cc1", "CC(C)c1ccc(CC(N)=O)cc1", "COc1ccc(CC(N)=O)cc1"
    cap = 0.60
    assert sim(methyl, isopropyl) == sim(methyl, methoxy) > cap > sim(isopropyl, methoxy)
    # The earlier slot is the larger id and the better prediction; the later slot has the smaller id.
    first, second = row("z1", isopropyl, -9.9), row("a2", methoxy, -9.8)
    blocked = row("m3", methyl, -9.0)
    config = potency_only(max_similarity=cap)
    expected = f"similar_to:z1@{sim(methyl, isopropyl):.2f}"
    for order in ([first, second, blocked], [blocked, second, first]):
        selection, report = make(config).select_detailed(order, 3)
        assert ids(selection) == ["z1", "a2"]
        assert ranked(report)["m3"]["blocked_by"] == expected == "similar_to:z1@0.63"
    # Swapping which analog is predicted better swaps which slot is the earlier one.
    swapped = [row("z1", methoxy, -9.8), row("a2", isopropyl, -9.9), blocked]
    selection, report = make(config).select_detailed(swapped, 3)
    assert ids(selection) == ["a2", "z1"] and ranked(report)["m3"]["blocked_by"] == "similar_to:a2@0.63"


def test_default_weights_combine_all_three_terms_and_renormalize_when_novelty_does_not_apply():
    reference = ReferenceSet([MOLS["toluidine"]])
    config = SelectionConfig(require_dockable=False)  # 0.60 potency, 0.25 diversity, 0.15 novelty
    candidate = [row("x", MOLS["xylidine"], -9.0)]
    novelty = 1 - sim(MOLS["xylidine"], MOLS["toluidine"])
    _, report = make(config, reference=reference).select_detailed(candidate, 1)  # unknown mode: novelty applies
    assert report["ranked"][0]["utility"] == pytest.approx(0.60 * 1.0 + 0.25 * 1.0 + 0.15 * novelty)
    local = [row("x", MOLS["xylidine"], -9.0, parent="seed")]
    _, report = make(config, reference=reference).select_detailed(local, 1)  # local: (0.6 + 0.25) / 0.85
    assert report["ranked"][0]["utility"] == pytest.approx(1.0)
    # A molecule identical to something already docked has no diversity left: D = 0.
    duplicate = {"canonical_smiles": FP.canonical(MOLS["xylidine"]), "status": "completed"}
    _, report = make(config, reference=reference).select_detailed(candidate, 1, {"attempts": [duplicate]})
    assert report["ranked"][0]["utility"] == pytest.approx(0.60 * 1.0 + 0.25 * 0.0 + 0.15 * novelty)


def test_quotas_are_apportioned_over_the_pool_after_exclusions():
    good = [row("l0", MOLS["aspirin"], -9.0), row("l1", MOLS["caffeine"], -8.0)]
    broken = [row("d0", "CC.CC", -9.5), row("d1", "[CH3]", -9.4)]  # diverse, but DOCKSTRING would reject them
    context = {"generation": generation([(r, "local") for r in good] + [(r, "diverse") for r in broken])}
    config = SelectionConfig(require_dockable=True, w_potency=1, w_diversity=0, w_novelty=0, max_per_scaffold=None,
                             max_similarity=1.0, mode_allocation={"local": 0.5, "diverse": 0.5})
    selection, report = make(config).select_detailed(good + broken, 4, context)
    assert ids(selection) == ["l0", "l1"]
    assert report["quotas"] == {"local": 2}  # no diverse molecule survived, so the whole budget is local's
    assert report["counts"] == {"candidates": 4, "excluded": 2, "pool": 2, "selected": 2}
    assert report["modes"] == {"local": 2, "diverse": 2}  # the mode census still counts the excluded ones


def test_quota_total_never_exceeds_the_pool():
    rows = [row("l0", MOLS["aspirin"], -9.0), row("d0", MOLS["caffeine"], -8.0)]
    context = {"generation": generation([(rows[0], "local"), (rows[1], "diverse")])}
    _, report = make(potency_only(mode_allocation={"local": 0.7, "diverse": 0.3})).select_detailed(rows, 10, context)
    assert report["quotas"] == {"local": 1, "diverse": 1} and report["counts"]["selected"] == 2


# signature
def test_signature_is_stable_and_tracks_every_input():
    reference = ReferenceSet([MOLS["aspirin"]])
    checker = DockabilityChecker(check_embedding=False, backend="rdkit")
    base = PortfolioSelector(FingerprintSpec(), SelectionConfig(), reference, checker)
    signature = base.signature
    assert set(signature) == {"backend", "config", "fingerprint", "reference", "dockability", "source_sha256"}
    assert signature["backend"] == "portfolio_selector_v1"
    assert signature["config"] == SelectionConfig().to_dict()
    assert signature["fingerprint"] == FingerprintSpec().to_dict()
    assert signature["reference"] == reference.signature() and signature["dockability"] == checker.signature
    folder = Path(selector_module.__file__).parent
    digest = hashlib.sha256()
    for name in ("selector.py", "dockability.py", "fingerprints.py", "provenance.py"):
        digest.update((folder / name).read_bytes().replace(b"\r\n", b"\n"))  # line endings are not part of the identity
    assert signature["source_sha256"] == digest.hexdigest()
    json.dumps(signature, allow_nan=False)
    same = PortfolioSelector(FingerprintSpec(), SelectionConfig(), ReferenceSet([MOLS["aspirin"]]),
                             DockabilityChecker(check_embedding=False, backend="rdkit"))
    assert same.signature == base.signature and base.signature == base.signature
    base.select([row("a", MOLS["indole"], -9.0)], 1)
    assert base.signature == same.signature  # selecting changes nothing about the identity

    variants = {
        "weights": PortfolioSelector(FingerprintSpec(), SelectionConfig(w_potency=0.7), reference, checker),
        "cap": PortfolioSelector(FingerprintSpec(), SelectionConfig(max_per_scaffold=3), reference, checker),
        "cap modes": PortfolioSelector(FingerprintSpec(), SelectionConfig(scaffold_cap_modes=ALL_MODES), reference,
                                       checker),
        "allocation": PortfolioSelector(FingerprintSpec(), SelectionConfig(mode_allocation={"local": 1}), reference,
                                        checker),
        # A different fingerprint must come with a reference built on the same fingerprint (see the guard test).
        "fingerprint": PortfolioSelector(
            FingerprintSpec(radius=3), SelectionConfig(),
            ReferenceSet([MOLS["aspirin"]], fingerprinter=Fingerprinter(FingerprintSpec(radius=3))), checker),
        "reference": PortfolioSelector(FingerprintSpec(), SelectionConfig(), ReferenceSet([MOLS["caffeine"]]), checker),
        "no reference": PortfolioSelector(FingerprintSpec(), SelectionConfig(), None, checker),
        "dockability": PortfolioSelector(FingerprintSpec(), SelectionConfig(), reference,
                                         DockabilityChecker(check_embedding=False, embed_seed=1, backend="rdkit")),
        "not required": PortfolioSelector(FingerprintSpec(), SelectionConfig(require_dockable=False), reference,
                                          checker)}
    seen = [json.dumps(base.signature, sort_keys=True)]
    for name, variant in variants.items():
        seen.append(json.dumps(variant.signature, sort_keys=True))
    assert len(set(seen)) == len(seen)


def test_source_digest_is_the_same_for_checkouts_with_windows_and_unix_line_endings(monkeypatch, tmp_path):
    folder = Path(selector_module.__file__).parent
    names = ("selector.py", "dockability.py", "fingerprints.py", "provenance.py")
    baseline = PortfolioSelector(config=SelectionConfig(require_dockable=False)).signature["source_sha256"]

    def digest_of_copy(name, rewrite):
        copy = tmp_path / name
        copy.mkdir()
        for source in names:
            lf = (folder / source).read_bytes().replace(b"\r\n", b"\n")
            (copy / source).write_bytes(rewrite(lf))
        monkeypatch.setattr(selector_module, "__file__", str(copy / "selector.py"))
        return PortfolioSelector(config=SelectionConfig(require_dockable=False)).signature["source_sha256"]

    assert digest_of_copy("lf", lambda text: text) == baseline
    assert digest_of_copy("crlf", lambda text: text.replace(b"\n", b"\r\n")) == baseline
    assert digest_of_copy("changed", lambda text: text + b"# edited\n") != baseline  # a real change still shows


def test_signature_follows_a_reference_that_grows():
    reference = ReferenceSet([MOLS["aspirin"]])
    selector = PortfolioSelector(config=SelectionConfig(require_dockable=False), reference=reference)
    before = selector.signature
    reference.extend([MOLS["caffeine"]])
    assert selector.signature != before and selector.signature["reference"]["size"] == 2


# the whole thing with the default checker (3D embedding on)
def test_default_selector_end_to_end_with_embedding_enabled():
    pool = [row("good", MOLS["lidocaine"], -9.0), row("strained", "[C@H]12CC[C@@H](C1)CC2", -12.0),
            row("frag", "CC.CC", -11.0), row("other", MOLS["indole"], -8.0)]
    selector = PortfolioSelector()
    selection, report = selector.select_detailed(pool, 3)
    assert ids(selection) == ["good", "other"]
    assert report["excluded"] == [{"candidate_id": "frag", "reasons": ["not_dockable:multiple_fragments"]},
                                  {"candidate_id": "strained", "reasons": ["not_dockable:embedding_failed"]}]
    assert selector.select(pool, 3) == selection


def test_reference_and_selector_must_share_fingerprint_settings():
    from docking_selection.fingerprints import Fingerprinter, FingerprintSpec
    from docking_selection.reference_set import ReferenceSet
    from docking_selection.selector import PortfolioSelector

    reference = ReferenceSet(["CCO"], fingerprinter=Fingerprinter(FingerprintSpec(bits=2048)))
    with pytest.raises(ValueError, match="same fingerprint"):
        PortfolioSelector(FingerprintSpec(bits=1024), reference=reference)
    assert PortfolioSelector(FingerprintSpec(bits=2048), reference=reference).reference is reference


def test_batch_accounting_blocks_reserved_scaffolds_in_portfolio():
    from docking_selection.batch_allocator import ReservedPortfolioSelector, ScaffoldLedger

    reserve = row("reserved", MOLS["aspirin"], -10)
    same = row("same", MOLS["paracetamol"], -12)
    other = row("other", MOLS["naproxen"], -9)
    ledger = ScaffoldLedger(1, FP.scaffold, [reserve, same, other])
    assert len(ledger.admit("develop", [{"candidate_id": "reserved", "reason": "focus"}])) == 1
    assert ledger.admit("exploit", [{"candidate_id": "same", "reason": "chemprop"}]) == []
    base = make(potency_only(max_per_scaffold=1))
    selector = ReservedPortfolioSelector(base, ledger.counts)
    selected = selector.select([same, other], 2, {"generation": generation([(same, "local")])})
    assert ids(selected) == ["other"]
    assert ledger.rejected == {"exploit": 1}


def test_escape_prioritizes_verified_under_tested_scaffolds_within_quality_gate():
    from docking_selection.batch_allocator import ScaffoldLedger

    parent = MOLS["aspirin"]
    near = row("near", MOLS["paracetamol"], -12)
    seen = row("seen", MOLS["naproxen"], -11)
    fresh = row("fresh", MOLS["cyclopentanamide"], -10)
    weak = row("weak", MOLS["nicotine"], -7)
    candidates = [near, seen, fresh, weak]
    ledger = ScaffoldLedger(2, FP.scaffold, candidates)
    picked = ledger.escape(
        candidates, 4, parents_for=lambda _: [parent], incumbent=parent,
        attempts=[{"canonical_smiles": MOLS["propranolol"]}],
        rank=lambda item: item["prediction"]["score"], ceiling=-9,
    )
    assert ids(picked) == ["fresh", "seen"]


def test_strong_escape_prioritizes_eligible_hops_then_distinct_scaffolds():
    from docking_selection.batch_allocator import ScaffoldLedger

    incumbent = MOLS["aspirin"]
    same_scaffold = row("same", MOLS["paracetamol"], -12)
    blocked = row("blocked", MOLS["nicotine"], -11)
    fallback = row("fallback", MOLS["naproxen"], -11)
    hop = row("hop", MOLS["cyclopentanamide"], -10)
    hop["proposal"] = {"generation_source": "scaffold_hop_retrieve"}
    candidates = [same_scaffold, blocked, fallback, hop]
    picked = ScaffoldLedger(2, FP.scaffold, candidates).escape(
        candidates, 4, parents_for=lambda item: [item["canonical_smiles"]],
        incumbent=incumbent, attempts=[], rank=lambda item: item["prediction"]["score"],
        ceiling=-9, strong_pivot=True, eligible=lambda smiles: smiles != blocked["canonical_smiles"],
    )
    assert ids(picked) == ["hop", "fallback"]
