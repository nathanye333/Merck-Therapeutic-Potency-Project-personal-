"""Shared primitives: fingerprints, direction helpers, reference set, provenance."""
import math

import pytest

from docking_selection.fingerprints import (
    FingerprintSpec, Fingerprinter, goodness, improvement, internal_diversity, max_similarity,
    rank_normalize, require_finite)
from docking_selection.provenance import UNKNOWN, mode_for, provenance_lookup, seed_for
from docking_selection.reference_set import ReferenceSet

ASPIRIN = "CC(=O)Oc1ccccc1C(=O)O"
SALICYLIC = "O=C(O)c1ccccc1O"
CAFFEINE = "Cn1cnc2c1c(=O)n(C)c(=O)n2C"


def test_spec_defaults_match_controller_and_validate():
    assert FingerprintSpec().to_dict() == {"radius": 2, "bits": 2048, "include_chirality": True}
    assert FingerprintSpec.from_settings({"radius": 3, "bits": 1024, "include_chirality": False}).bits == 1024
    assert FingerprintSpec.from_settings(None) == FingerprintSpec()
    for bad in [{"radius": -1}, {"radius": True}, {"bits": 8}, {"bits": 2048.0}, {"include_chirality": 1}]:
        with pytest.raises(ValueError):
            FingerprintSpec(**bad)


def test_fingerprinter_canonicalizes_and_rejects_bad_input():
    fp = Fingerprinter()
    assert fp.canonical("OC(=O)c1ccccc1OC(C)=O") == fp.canonical(ASPIRIN)
    for bad in ["", "   ", None, 5, "not_a_smiles", "[Xx]"]:
        with pytest.raises(ValueError):
            fp.mol(bad)


def test_similarity_is_one_for_identical_and_lower_for_different():
    fp = Fingerprinter()
    a, b = fp.fingerprint(ASPIRIN), fp.fingerprint(SALICYLIC)
    assert max_similarity(a, [a]) == 1.0
    assert 0.0 < max_similarity(a, [b]) < 1.0
    assert max_similarity(a, []) == 0.0
    assert internal_diversity([a]) is None
    assert internal_diversity([a, a]) == 0.0
    assert 0.0 < internal_diversity([a, b, fp.fingerprint(CAFFEINE)]) <= 1.0


def test_scaffolds_group_by_shape_and_handle_acyclic():
    fp = Fingerprinter()
    assert fp.scaffold("CCO") == ""
    assert fp.scaffold("CCO", generic=True) == ""
    # Toluene and phenol share one benzene scaffold; pyridine differs unless generic.
    assert fp.scaffold("Cc1ccccc1") == fp.scaffold("Oc1ccccc1") == "c1ccccc1"
    assert fp.scaffold("c1ccncc1") != fp.scaffold("c1ccccc1")
    assert fp.scaffold("c1ccncc1", generic=True) == fp.scaffold("c1ccccc1", generic=True)
    # Stereo never splits a scaffold.
    assert fp.scaffold("C[C@H](N)c1ccccc1") == fp.scaffold("C[C@@H](N)c1ccccc1")


def test_generic_scaffold_falls_back_for_hypervalent_ring_atom():
    fp = Fingerprinter()
    smiles = "CC1=COCCCCC(=O)c2ccccc2C2=C1C1=CC=C[SH]3(NC3=O)(N2)C1=O"
    original = fp.scaffold(smiles)
    assert original
    assert fp.scaffold(smiles, generic=True) == original


def test_goodness_and_improvement_respect_direction():
    assert goodness(-9.0, "minimize") == 9.0 and goodness(7.0, "maximize") == 7.0
    assert improvement(-10.0, -9.0, "minimize") == 1.0
    assert improvement(-8.0, -9.0, "minimize") == -1.0
    assert improvement(8.0, 7.0, "maximize") == 1.0
    with pytest.raises(ValueError):
        goodness(1.0, "sideways")


def test_rank_normalize_handles_ties_singletons_and_outliers():
    assert rank_normalize([]) == []
    assert rank_normalize([5.0]) == [1.0]
    assert rank_normalize([1.0, 2.0, 3.0]) == [0.0, 0.5, 1.0]
    assert rank_normalize([2.0, 2.0, 2.0]) == [0.5, 0.5, 0.5]
    assert rank_normalize([1.0, 1000.0, 2.0]) == [0.0, 1.0, 0.5]  # an outlier does not squash the rest


def test_require_finite():
    assert require_finite(3, "x") == 3.0
    for bad in [True, math.nan, math.inf, "1", None]:
        with pytest.raises(ValueError):
            require_finite(bad, "x")


def test_reference_set_membership_novelty_and_digest():
    reference = ReferenceSet([ASPIRIN, "OC(=O)c1ccccc1OC(C)=O", "not_a_smiles", SALICYLIC])
    assert len(reference) == 2 and reference.skipped_invalid == 1
    assert ASPIRIN in reference and "OC(=O)c1ccccc1OC(C)=O" in reference
    assert CAFFEINE not in reference and "garbage" not in reference
    assert reference.max_similarity(ASPIRIN) == 1.0 and reference.novelty(ASPIRIN) == 0.0
    assert 0.0 < reference.novelty(CAFFEINE) <= 1.0
    similarity, nearest = reference.nearest(SALICYLIC)
    assert similarity == 1.0 and nearest == Fingerprinter().canonical(SALICYLIC)
    assert not reference.is_novel(ASPIRIN)
    assert reference.is_novel(CAFFEINE)
    assert not reference.is_novel("O=C(O)c1ccccc1OC", max_similarity=0.2)
    assert ReferenceSet().nearest(ASPIRIN) == (0.0, None) and ReferenceSet().novelty(ASPIRIN) == 1.0


def test_reference_digest_ignores_order_and_changes_with_content():
    first = ReferenceSet([ASPIRIN, CAFFEINE])
    second = ReferenceSet([CAFFEINE, ASPIRIN])
    assert first.digest == second.digest
    before = first.digest
    assert first.extend([SALICYLIC, ASPIRIN]) == 1
    assert first.digest != before
    signature = first.signature()
    assert signature["size"] == 3 and signature["sha256"] == first.digest


def test_provenance_prefers_designer_records_then_parent_then_unknown():
    generation = {"designer_responses": [
        {"seed_id": "S1", "mode": "diverse", "candidates": [
            {"smiles": "CCO", "parent_seed_id": "S1", "mode": "diverse", "note": ""},
            {"smiles": "CCN", "parent_seed_id": "S1", "mode": "diverse", "note": ""}]},
        {"seed_id": "S2", "mode": "local", "candidates": [
            {"smiles": "CCO", "parent_seed_id": "S2", "mode": "local", "note": ""}]},
        "garbage", {"seed_id": "S3", "mode": "bogus", "candidates": [{"smiles": "CCC"}]},
    ]}
    lookup = provenance_lookup(generation)
    assert lookup["CCO"] == {"mode": "diverse", "seed_id": "S1"}  # first occurrence wins
    assert "CCC" not in lookup
    assert mode_for({"canonical_smiles": "CCN"}, lookup) == "diverse"
    assert seed_for({"canonical_smiles": "CCN"}, lookup) == "S1"
    child = {"canonical_smiles": "CCCC", "proposal": {"parent_id": "mol_abc"}}
    assert mode_for(child, lookup) == "local" and seed_for(child, lookup) == "mol_abc"
    orphan = {"canonical_smiles": "CCCCC", "proposal": {"parent_id": None}}
    assert mode_for(orphan, lookup) == UNKNOWN and seed_for(orphan, lookup) is None
    assert mode_for(orphan) == UNKNOWN
    assert provenance_lookup(None) == {} and provenance_lookup({"designer_responses": None}) == {}


def test_provenance_matches_the_proposal_smiles_when_the_controller_restandardizes():
    # The Designer keeps the carboxylate as written; a standardizing controller neutralizes it, so
    # the screened row's canonical SMILES no longer equals the Designer's candidate SMILES.
    designer = "O=C([O-])c1ccccc1"
    lookup = provenance_lookup({"designer_responses": [
        {"seed_id": "S9", "mode": "explore", "candidates": [{"smiles": designer, "mode": "explore"}]}]})
    row = {"canonical_smiles": "O=C(O)c1ccccc1", "proposal": {"smiles": designer, "parent_id": None}}
    assert mode_for(row, lookup) == "explore" and seed_for(row, lookup) == "S9"
    # A row whose proposal text is not a Designer record still falls back to its parent, then to unknown.
    assert mode_for({"canonical_smiles": "CCO", "proposal": "garbage"}, lookup) == UNKNOWN
    assert mode_for({"canonical_smiles": "CCO", "proposal": {"smiles": "CCO", "parent_id": "p"}}, lookup) == "local"


def test_tool_proposals_cannot_inherit_designer_search_mode():
    lookup = {"CCO": {"mode": "diverse", "seed_id": "S1"}}
    for proposal in (
        {"smiles": "OCC", "parent_id": None, "generation_source": "enum_edits"},
        {"smiles": "CCO", "parent_id": None, "generation_source": "enum_edits"},
    ):
        row = {"canonical_smiles": "CCO", "proposal": proposal}
        assert mode_for(row, lookup) == UNKNOWN
        assert seed_for(row, lookup) is None


def test_overlong_smiles_are_refused_before_rdkit_parses_them():
    from docking_selection.fingerprints import MAX_SMILES_LENGTH
    fp = Fingerprinter()
    assert fp.mol("C" * 50) is not None
    with pytest.raises(ValueError, match="invalid_smiles_field"):
        fp.mol("C" * (MAX_SMILES_LENGTH + 1))
    assert len(ReferenceSet(["C" * (MAX_SMILES_LENGTH + 1), "CCO"])) == 1  # skipped and counted, not a crash
