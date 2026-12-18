"""DOCKSTRING pre-flight: the same rejections DOCKSTRING makes before Vina, found without docking.

The real ``dockstring`` package and Open Babel are not required: the RDKit mirror backend is the
default, and the ``dockstring_utils`` backend is exercised against a fake ``dockstring.utils`` /
``dockstring.errors`` pair that is written independently of the mirror (different RDKit entry
points, DOCKSTRING-shaped exceptions). Embedding is not delegated to the helpers in either backend
(see the module docstring of ``docking_selection.dockability``), so the fake's ``embed_mol`` must
never be called. Agreement with the real package lives in ``test_docking_selection_dockstring_real``.
"""
import hashlib
import json
import math
from pathlib import Path
import sys
import time
import types

import numpy as np
import pytest
from rdkit import Chem, rdBase
from rdkit.Chem import AllChem, rdDistGeom
from rdkit.Chem.MolStandardize import rdMolStandardize

from docking_selection import dockability
from docking_selection.dockability import (
    REASONS, DockabilityChecker, DockabilityResult, DockstringUnavailable)

ASPIRIN = "CC(=O)Oc1ccccc1C(=O)O"  # 13 heavy atoms
IBUPROFEN = "CC(C)Cc1ccc(C(C)C(=O)O)cc1"
CAFFEINE = "Cn1cnc2c1c(=O)n(C)c(=O)n2C"
PARACETAMOL = "CC(=O)Nc1ccc(O)cc1"
DIAZEPAM = "CN1C(=O)CN=C(c2ccccc2)c2cc(Cl)ccc21"
NICOTINE = "CN1CCCC1c1cccnc1"
BENZAMIDINE_PROLINAMIDE = "N=C(N)c1ccc(CNC(=O)[C@@H]2CCCN2)cc1"  # thrombin-inhibitor-like
VALID = [ASPIRIN, IBUPROFEN, CAFFEINE, PARACETAMOL, DIAZEPAM, NICOTINE, BENZAMIDINE_PROLINAMIDE,
         "C[Se]C",  # no MMFF94 parameters for Se, but UFF has them: still dockable
         "CC(=O)[O-]",  # a lone carboxylate is neutralized by the Uncharger
         "C[H]"]  # RDKit strips a hydrogen with a neighbour while parsing, so DOCKSTRING never sees it
UNEMBEDDABLE = ["[C@H]12CC[C@@H](C1)CC2",  # trans-bridged bicyclo[2.2.2]octane: impossible geometry
                "C1CCC#CCC1"]  # cycloheptyne
# Eligible, stereo-specified, 31 heavy atoms, and impossible to embed: built from the unembeddable unit
# C1=C2CCC1CC2, it takes 28-48 s to fail in RDKit without a time limit (about 1 s when limited to 1 s).
SLOW_UNEMBEDDABLE = "C1=C2CC[C@@H]1C[C@@H]2CC1=C2CC[C@@H]1C[C@@H]2CC1=C2CC[C@@H]1C[C@@H]2CC1=C2CCC1CC2"


# a DOCKSTRING-shaped fake, written without the module under test
def install_fake_dockstring(monkeypatch, *, omit=(), overrides=None, version="0.3.4-fake"):
    """Put a fake ``dockstring.utils``/``dockstring.errors`` pair in ``sys.modules``."""
    errors = types.ModuleType("dockstring.errors")

    class DockstringError(Exception):
        pass

    class SanityError(DockstringError):
        pass

    class EmbeddingError(DockstringError):
        pass

    class StructureOptimizationError(DockstringError):
        pass

    for cls in (DockstringError, SanityError, EmbeddingError, StructureOptimizationError):
        setattr(errors, cls.__name__, cls)

    utils = types.ModuleType("dockstring.utils")
    utils.__version__ = version
    utils.calls = []

    def smiles_to_mol(smiles):
        utils.calls.append("smiles_to_mol")
        mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            raise DockstringError("cannot read " + smiles)
        return mol

    def sanitize_mol(mol):
        utils.calls.append("sanitize_mol")
        return rdMolStandardize.Uncharger().uncharge(mol)

    def check_mol(mol):
        utils.calls.append("check_mol")
        if any(a.GetAtomicNum() == 1 for a in mol.GetAtoms()):
            raise SanityError("explicit hydrogen")
        if sum(a.GetNumRadicalElectrons() for a in mol.GetAtoms()):
            raise SanityError("radical")
        if len(Chem.GetMolFrags(mol)) != 1:
            raise SanityError("fragments")

    def embed_mol(mol, seed):
        utils.calls.append("embed_mol")  # the checker bounds embedding itself; reaching this is a bug
        mol = Chem.AddHs(mol)
        if AllChem.EmbedMolecule(mol, randomSeed=seed, maxAttempts=10 * mol.GetNumAtoms()) != 0:
            raise EmbeddingError("no conformer")
        return mol

    def refine_mol_with_ff(mol):
        utils.calls.append("refine_mol_with_ff")
        if AllChem.MMFFHasAllMoleculeParams(mol):
            status = AllChem.MMFFOptimizeMolecule(mol, maxIters=1000)
        elif AllChem.UFFHasAllMoleculeParams(mol):
            status = AllChem.UFFOptimizeMolecule(mol, maxIters=1000)
        else:
            raise StructureOptimizationError("no force field")
        if status != 0:
            raise StructureOptimizationError("did not converge")
        return mol

    functions = {"smiles_to_mol": smiles_to_mol, "sanitize_mol": sanitize_mol, "check_mol": check_mol,
                 "embed_mol": embed_mol, "refine_mol_with_ff": refine_mol_with_ff, **(overrides or {})}
    for name, function in functions.items():
        if name not in omit:
            setattr(utils, name, function)
    monkeypatch.setitem(sys.modules, "dockstring.utils", utils)
    monkeypatch.setitem(sys.modules, "dockstring.errors", errors)
    return utils, errors


def hide_dockstring(monkeypatch):
    """Make ``import dockstring.utils`` fail whether or not the real package is installed."""
    monkeypatch.setitem(sys.modules, "dockstring.utils", None)
    monkeypatch.setitem(sys.modules, "dockstring.errors", None)


@pytest.fixture
def mirror():
    return DockabilityChecker(backend="rdkit")


# result type
def test_result_is_consistent_and_serializable():
    assert DockabilityResult(True).to_dict() == {"ok": True, "reasons": []}
    failed = DockabilityResult(False, ["radical", "multiple_fragments"])
    assert failed.reasons == ("radical", "multiple_fragments")  # lists are stored as tuples
    assert json.loads(json.dumps(failed.to_dict(), allow_nan=False)) == {
        "ok": False, "reasons": ["radical", "multiple_fragments"]}
    for ok, reasons in [(True, ("radical",)), (False, ()), (False, ("made_up",)), (1, ())]:
        with pytest.raises(ValueError):
            DockabilityResult(ok, reasons)


def test_reason_codes_are_the_documented_fixed_strings():
    assert REASONS[:4] == ("unparseable_smiles", "explicit_hydrogens", "radical", "multiple_fragments")
    assert {"too_many_heavy_atoms", "embedding_failed", "embedding_timeout", "no_force_field_parameters",
            "force_field_optimization_failed"} <= set(REASONS)
    assert dockability.EMBEDDING_TIMEOUT == "embedding_timeout" and len(set(REASONS)) == len(REASONS)
    assert DockabilityResult(False, ["embedding_timeout"]).to_dict() == {"ok": False, "reasons": ["embedding_timeout"]}


# structural rejections, mirror backend
@pytest.mark.parametrize("check_embedding", [True, False])
@pytest.mark.parametrize("smiles", VALID)
def test_valid_drug_like_molecules_are_dockable(smiles, check_embedding):
    checker = DockabilityChecker(check_embedding=check_embedding, backend="rdkit")
    result = checker.check(smiles)
    assert result.ok and result.reasons == ()


@pytest.mark.parametrize("smiles, reasons", [
    ("CC.CC", ("multiple_fragments",)),
    ("[Na+].[Cl-]", ("multiple_fragments",)),  # the Uncharger cannot merge a salt
    ("CC(=O)[O-].[Na+]", ("multiple_fragments",)),
    ("[CH3]", ("radical",)),
    ("C[O]", ("radical",)),
    # RDKit keeps isotopic and isolated hydrogens as explicit atoms, which dockstring's check_mol rejects.
    ("[2H]C", ("explicit_hydrogens",)),
    ("[3H]C", ("explicit_hydrogens",)),
    ("[H][H]", ("explicit_hydrogens",)),
    ("[H+]", ("explicit_hydrogens",)),
    # Several structural problems are reported together, in the documented order.
    ("[CH3].[CH3]", ("radical", "multiple_fragments")),
    ("[2H]C.[2H]C", ("explicit_hydrogens", "multiple_fragments")),
    ("[2H][CH2].C", ("explicit_hydrogens", "radical", "multiple_fragments")),
])
def test_structural_rejections_and_their_order(mirror, smiles, reasons):
    result = mirror.check(smiles)
    assert not result.ok and result.reasons == reasons


@pytest.mark.parametrize("bad", ["", "   ", "not_a_smiles", "C1CC", "c1ccccc", "[Xx]", None, 42, 3.5, b"CC", ["CC"]])
def test_unparseable_input_is_reported_not_raised(mirror, bad):
    assert mirror.check(bad).reasons == ("unparseable_smiles",)


def test_hydrogen_stripped_by_rdkit_is_not_an_explicit_hydrogen(mirror):
    assert Chem.MolFromSmiles("C[H]").GetNumAtoms() == 1  # documents the real RDKit behaviour the test relies on
    assert mirror.check("C[H]").ok


def test_heavy_atom_limit_is_inclusive_and_skips_embedding(monkeypatch):
    embedded = []
    original = dockability._MirrorOps.embed_mol
    monkeypatch.setattr(dockability._MirrorOps, "embed_mol",
                        lambda self, mol, seed: embedded.append(1) or original(self, mol, seed))
    assert DockabilityChecker(max_heavy_atoms=13, backend="rdkit").check(ASPIRIN).ok  # aspirin has 13 heavy atoms
    assert embedded == [1]
    too_big = DockabilityChecker(max_heavy_atoms=12, backend="rdkit").check(ASPIRIN)
    assert too_big.reasons == ("too_many_heavy_atoms",)
    assert embedded == [1]  # the oversized molecule was never embedded
    # It combines with other structural reasons, after them.
    assert DockabilityChecker(max_heavy_atoms=1, backend="rdkit").check("CC.CC").reasons == (
        "multiple_fragments", "too_many_heavy_atoms")


@pytest.mark.parametrize("backend", ["rdkit", "dockstring"])
def test_heavy_atom_limit_is_judged_before_any_3d_work_even_for_a_molecule_that_would_hang(monkeypatch, backend):
    # Without the short circuit this molecule would be embedded (and burn the whole timeout) before being rejected.
    installed = install_fake_dockstring(monkeypatch)[0] if backend == "dockstring" else None
    spied = []
    real_embed = rdDistGeom.EmbedMolecule
    monkeypatch.setattr(rdDistGeom, "EmbedMolecule", lambda *a, **k: spied.append("embed") or real_embed(*a, **k))
    for name in ("MMFFOptimizeMolecule", "UFFOptimizeMolecule"):
        original = getattr(dockability.rdForceFieldHelpers, name)
        monkeypatch.setattr(dockability.rdForceFieldHelpers, name,
                            lambda *a, _o=original, **k: spied.append("optimize") or _o(*a, **k))
    checker = DockabilityChecker(backend=backend, max_heavy_atoms=30)
    spied.clear()  # a dockstring backend probes its helpers (embedding included) when it is constructed
    if installed is not None:
        installed.calls.clear()
    started = time.monotonic()
    result = checker.check(SLOW_UNEMBEDDABLE)  # 31 heavy atoms
    assert result.reasons == ("too_many_heavy_atoms",)
    assert time.monotonic() - started < 2.0  # not the 28-48 s the embedding alone would take
    assert spied == []
    if installed is not None:
        assert "refine_mol_with_ff" not in installed.calls and "embed_mol" not in installed.calls
    # One atom more headroom and the same molecule does reach the 3D stage.
    roomier = DockabilityChecker(backend=backend, max_heavy_atoms=31, embedding_timeout_seconds=1)
    spied.clear()
    assert roomier.check(SLOW_UNEMBEDDABLE).reasons == ("embedding_timeout",)
    assert spied == ["embed"]


def test_structural_failure_and_disabled_embedding_both_skip_the_3d_stage(monkeypatch):
    embedded = []
    monkeypatch.setattr(dockability._MirrorOps, "embed_mol",
                        lambda self, mol, seed: embedded.append(seed) or Chem.AddHs(mol))
    DockabilityChecker(backend="rdkit").check("CC.CC")
    DockabilityChecker(check_embedding=False, backend="rdkit").check(ASPIRIN)
    assert embedded == []
    # With embedding on, a sound molecule is embedded once with the configured seed (and then memoized).
    checker = DockabilityChecker(embed_seed=7, backend="rdkit")
    monkeypatch.setattr(dockability._MirrorOps, "refine_mol_with_ff", lambda self, mol: mol)
    checker.check(ASPIRIN)
    checker.check(ASPIRIN)
    assert embedded == [7]


def test_molecule_is_uncharged_before_it_is_checked_like_dockstring_does(monkeypatch):
    seen = []
    original = dockability._MirrorOps.check_mol
    monkeypatch.setattr(dockability._MirrorOps, "check_mol",
                        lambda self, mol: seen.append(Chem.MolToSmiles(mol)) or original(self, mol))
    assert DockabilityChecker(check_embedding=False, backend="rdkit").check("CC(=O)[O-]").ok
    assert seen == ["CC(=O)O"]  # the carboxylate was neutralized first


# embedding stage
@pytest.mark.parametrize("backend", ["rdkit", "dockstring"])
def test_embedding_adds_hydrogens_and_uses_the_configured_seed_dockstrings_attempt_budget_and_the_time_limit(
        monkeypatch, backend):
    if backend == "dockstring":
        install_fake_dockstring(monkeypatch)
    calls = []
    real = rdDistGeom.EmbedMolecule

    def spy(mol, params):
        calls.append((mol.GetNumAtoms(), any(a.GetAtomicNum() == 1 for a in mol.GetAtoms()), params.randomSeed,
                      params.maxIterations, params.timeout))
        return real(mol, params)

    monkeypatch.setattr(rdDistGeom, "EmbedMolecule", spy)
    checker = DockabilityChecker(embed_seed=1234, backend=backend, embedding_timeout_seconds=7)
    calls.clear()  # the construction probe of the dockstring backend embeds too
    assert checker.check("CCO").ok
    # Ethanol with its six hydrogens: nine atoms, so dockstring's budget of 10 attempts per atom is 90.
    assert calls == [(9, True, 1234, 90, 7)]
    if backend == "dockstring":
        assert "embed_mol" not in sys.modules["dockstring.utils"].calls  # the unbounded helper is never used


@pytest.mark.parametrize("requested, expected", [(10.0, 10), (0.2, 1), (1, 1), (2.5, 3), (3.0000001, 4), (45, 45),
                                                 (1e12, 2**32 - 1)])
def test_the_timeout_is_handed_to_rdkit_in_whole_seconds_rounded_up_and_never_zero(monkeypatch, requested, expected):
    seen = []
    real = rdDistGeom.EmbedMolecule
    monkeypatch.setattr(rdDistGeom, "EmbedMolecule", lambda mol, params: seen.append(params.timeout) or real(mol, params))
    checker = DockabilityChecker(backend="rdkit", embedding_timeout_seconds=requested)
    assert checker.embedding_timeout_seconds == float(requested)
    assert checker.check("CCO").ok and seen == [expected]  # a timeout of 0 would mean "no limit" to RDKit


# The tests below are the proof that bounding the embedding changed nothing but the clock.
EQUIVALENCE_BATTERY = [
    # drug-like
    "CC(=O)Oc1ccccc1C(=O)O", "CC(C)Cc1ccc(C(C)C(=O)O)cc1", "Cn1cnc2c1c(=O)n(C)c(=O)n2C", "CN1C(=O)CN=C(c2ccccc2)c2cc(Cl)ccc21",
    "CCCc1nc(C)c2c(=O)[nH]c(-c3cc(S(=O)(=O)N4CCN(C)CC4)ccc3OCC)nn12",
    "Cc1ccc(NC(=O)c2ccc(CN3CCN(C)CC3)cc2)cc1Nc1nccc(-c2cccnc2)n1",
    "CC(C)c1c(C(=O)Nc2ccccc2)c(-c2ccccc2)c(-c2ccc(F)cc2)n1CC[C@@H](O)C[C@@H](O)CC(=O)O",
    "CN1CCC[C@H]1c1cccnc1", "N=C(N)c1ccc(CNC(=O)[C@@H]2CCCN2)cc1", "O=C1CCCN1c1ccc(cc1)S(N)(=O)=O",
    "CC(C)(C)NCC(O)c1ccc(O)c(CO)c1", "COc1ccc2[nH]cc(CCNC(C)=O)c2c1",
    # macrocycles
    "C1CCCCCCCCCCC1", "C1COCCOCCOCCOCCOCCO1", "O=C1CCCCCCCCCCCCCCN1", "c1ccc2c(c1)CCCCCCCCCC2",
    "CC1CCCCCCCCCCCCCC(=O)O1", "C1CC[C@@H]2CCCCCCCCCCC[C@H]2C1",
    "CC[C@@H]1[C@@H](C)C(=O)O[C@H](C)C[C@H](C)C(=O)[C@H](C)[C@@H](O)[C@H](C)C[C@@H](C)C=CC=C1",
    "O=C1CNC(=O)[C@H](C)NC(=O)[C@@H](Cc2ccccc2)NC(=O)CNC(=O)[C@@H](C)N1", "C[C@H]1CCCCCCCCCC(=O)O[C@@H](C)C(=O)N[C@@H](C)C(=O)N1",
    # bridged and caged
    "C1C2CC3CC1CC(C2)C3", "C1CC2CCC1C2", "CC1(C)C2CCC1(C)C(=O)C2", "C1CC2CCC1CC2", "C12C3C4C1C5C2C3C45",
    "CN1C2CCC1CC(C2)OC(=O)C(CO)c1ccccc1", "C1C2CC3CC1CC(C2)(C3)N", "C1=CC2CC1C=C2",
    # fused and polycyclic
    "c1ccc2c(c1)ccc1ccccc12", "C[C@]12CC[C@H]3[C@@H](CCc4cc(O)ccc43)[C@@H]1CC[C@@H]2O", "c1ccc2[nH]ccc2c1",
    "c1ccc2cc3ccccc3cc2c1", "C1CCC2(CC1)CCCCC2", "c1ccc2c(c1)c1ccccc1[nH]2",
    "C[C@H](CCCC(C)C)[C@H]1CC[C@@H]2[C@@]1(CC[C@H]3[C@H]2CC=C4[C@@]3(CC[C@@H](C4)O)C)C",  # cholesterol
    # charged and unusual elements (as the checker sees them after uncharging, and a few it would not change)
    "c1ccccc1C(=O)[O-]", "C[N+](C)(C)C", "O=[N+]([O-])c1ccccc1", "C[S+](C)C", "C[N+]([O-])(C)C", "B(O)(O)c1ccccc1",
    "C[Se]C", "C[Si](C)(C)C", "C[P+](C)(C)C",
    # stereo-rich
    "OC[C@H]1O[C@@H](O)[C@H](O)[C@@H](O)[C@@H]1O", "C[C@H](N)C(=O)O", "C/C=C/C=C/C(=O)O", "C/C=C\\C",
    "O=C(O)[C@@H]1C[C@H](O)[C@@H](O)[C@H](O)C1",
    # molecules RDKit cannot embed
    "[C@H]12CC[C@@H](C1)CC2", "C1CCC#CCC1", "C1=C2CCC1CC2", "C1CCC#CC1", "C1C=CC#CCC1"]


def _legacy_embedding(smiles, seed):
    """What DOCKSTRING 0.3.4 runs: ``AllChem.EmbedMolecule`` with keyword arguments and no time limit."""
    mol = Chem.AddHs(Chem.MolFromSmiles(smiles))
    with rdBase.BlockLogs():
        conformer_id = AllChem.EmbedMolecule(mol, randomSeed=seed, maxAttempts=10 * mol.GetNumAtoms())
    return (mol.GetConformer(conformer_id).GetPositions() if conformer_id >= 0 and mol.GetNumConformers() else None)


def _bounded_embedding(smiles, seed):
    try:
        mol = dockability._embed_mol(Chem.MolFromSmiles(smiles), seed, 120)  # far above what any of these needs
    except dockability._EmbeddingError:
        return None
    return mol.GetConformer().GetPositions()


@pytest.mark.parametrize("seed", [42, 7])
def test_bounded_embedding_is_the_same_algorithm_as_dockstrings_keyword_call(seed):
    assert len(EQUIVALENCE_BATTERY) >= 40 and len(set(EQUIVALENCE_BATTERY)) == len(EQUIVALENCE_BATTERY)
    failures = 0
    for smiles in EQUIVALENCE_BATTERY:
        legacy, bounded = _legacy_embedding(smiles, seed), _bounded_embedding(smiles, seed)
        assert (legacy is None) == (bounded is None), smiles  # the same molecules succeed and fail
        if legacy is None:
            failures += 1
        else:
            assert legacy.shape == bounded.shape and np.abs(legacy - bounded).max() < 1e-6, smiles  # and the same conformer
    assert failures >= 4 and len(EQUIVALENCE_BATTERY) - failures >= 30  # the battery really contains both outcomes


def test_every_embedding_option_the_keyword_call_exposes_is_pinned_to_its_default():
    params = dockability._embed_parameters(5, 20, 10)
    assert (params.randomSeed, params.maxIterations, params.timeout) == (5, 200, 10)
    assert (params.useExpTorsionAnglePrefs, params.useBasicKnowledge, params.useSmallRingTorsions) == (True, True, False)
    assert (params.useMacrocycleTorsions, params.useMacrocycle14config, params.ETversion) == (True, True, 2)
    assert (params.enforceChirality, params.useRandomCoords, params.randNegEig, params.numZeroFail) == (
        True, False, True, 1)
    assert (params.ignoreSmoothingFailures, params.clearConfs, params.boxSizeMult) == (False, True, 2.0)
    assert params.optimizerForceTol == 0.001 and params.trackFailures is True
    # Whatever else EmbedParameters carries is left as RDKit constructs it, as the keyword call also does.
    untouched = rdDistGeom.EmbedParameters()
    assert (params.embedFragmentsSeparately, params.pruneRmsThresh, params.useSymmetryForPruning) == (
        untouched.embedFragmentsSeparately, untouched.pruneRmsThresh, untouched.useSymmetryForPruning)


@pytest.mark.parametrize("backend", ["rdkit", "dockstring"])
def test_an_unembeddable_molecule_that_would_hang_times_out_instead_and_is_not_dockable(monkeypatch, backend):
    if backend == "dockstring":
        install_fake_dockstring(monkeypatch)
    checker = DockabilityChecker(backend=backend, embedding_timeout_seconds=1)
    assert checker.backend == {"rdkit": "rdkit_mirror", "dockstring": "dockstring_utils"}[backend]
    started = time.monotonic()
    result = checker.check(SLOW_UNEMBEDDABLE)
    elapsed = time.monotonic() - started
    assert result.reasons == ("embedding_timeout",) and not result.ok
    assert 0.9 <= elapsed < 10  # bounded by the limit (RDKit stops on its first check after one second), not 28-48 s
    # The verdict is memoized: asking again costs nothing, and no second attempt is made.
    started = time.monotonic()
    assert checker.check(SLOW_UNEMBEDDABLE) is result and time.monotonic() - started < 0.5


def test_a_time_limit_changes_nothing_for_molecules_that_embed_or_fail_quickly():
    limited = DockabilityChecker(backend="rdkit", embedding_timeout_seconds=1)
    unlimited = DockabilityChecker(backend="rdkit", embedding_timeout_seconds=600)
    for smiles in VALID + UNEMBEDDABLE + ["[Og]", "C1=C2CCC1CC2"]:
        assert limited.check(smiles) == unlimited.check(smiles), smiles
    # A geometrically impossible molecule is still an embedding failure, not a timeout.
    assert limited.check(UNEMBEDDABLE[0]).reasons == ("embedding_failed",)
    assert limited.check("C1=C2CCC1CC2").reasons == ("embedding_failed",)


def test_a_timeout_is_classified_by_what_rdkit_reports_not_by_how_long_a_failure_took(monkeypatch):
    # An embedding that fails *slowly* for its own reasons is still an embedding failure: nothing is called a
    # timeout unless RDKit says it stopped because of the clock.
    real = rdDistGeom.EmbedMolecule

    def slow_failure(mol, params):
        outcome = real(mol, params)
        time.sleep(1.1)
        return outcome

    monkeypatch.setattr(rdDistGeom, "EmbedMolecule", slow_failure)
    assert DockabilityChecker(backend="rdkit", embedding_timeout_seconds=1).check(UNEMBEDDABLE[1]).reasons == (
        "embedding_failed",)


@pytest.mark.parametrize("bad", [0, 0.0, -1, -0.5, math.nan, math.inf, -math.inf, True, False, None, "5", [5], 10**400])
def test_the_timeout_must_be_a_finite_positive_number(bad):
    with pytest.raises(ValueError, match="embedding_timeout_seconds"):
        DockabilityChecker(backend="rdkit", embedding_timeout_seconds=bad)


def test_the_timeout_defaults_to_ten_seconds_and_is_keyword_only():
    assert DockabilityChecker(backend="rdkit").embedding_timeout_seconds == 10.0
    assert dockability.DEFAULT_EMBEDDING_TIMEOUT_SECONDS == 10.0
    assert DockabilityChecker(backend="rdkit", embedding_timeout_seconds=3).embedding_timeout_seconds == 3.0
    import inspect
    parameter = inspect.signature(DockabilityChecker).parameters["embedding_timeout_seconds"]
    assert parameter.default == 10.0 and parameter.kind is inspect.Parameter.KEYWORD_ONLY


def test_a_rdkit_that_cannot_bound_embedding_is_refused_loudly_rather_than_run_unbounded(monkeypatch):
    class OldEmbedParameters:  # an RDKit from before EmbedParameters.timeout existed
        randomSeed = 0

    monkeypatch.setattr(dockability, "rdDistGeom", types.SimpleNamespace(EmbedParameters=OldEmbedParameters))
    with pytest.raises(RuntimeError, match="cannot limit embedding time"):
        DockabilityChecker(backend="rdkit")
    assert DockabilityChecker(backend="rdkit", check_embedding=False).check(ASPIRIN).ok  # no 3D work, no problem


@pytest.mark.parametrize("smiles", UNEMBEDDABLE)
def test_geometrically_impossible_molecules_fail_embedding_only_when_embedding_is_checked(smiles):
    assert DockabilityChecker(check_embedding=True, backend="rdkit").check(smiles).reasons == ("embedding_failed",)
    assert DockabilityChecker(check_embedding=False, backend="rdkit").check(smiles).ok  # structurally fine


def test_element_without_any_force_field_parameters(mirror):
    # Oganesson has neither MMFF94 nor UFF parameters; a one-atom molecule still embeds, so the failure is the force field.
    assert mirror.check("[Og]").reasons == ("no_force_field_parameters",)
    assert DockabilityChecker(check_embedding=False, backend="rdkit").check("[Og]").ok


def test_the_force_field_iteration_budget_is_dockstrings_not_a_more_generous_one():
    assert dockability.FF_MAX_ITERATIONS == 1000  # dockstring.utils.refine_mol_with_ff(max_iters=1000)


def _iterations_needed(mol):
    """The fewest MMFF94 iterations that converge ``mol`` (monotonic: the optimizer is deterministic)."""
    def converges(budget):
        optimized = Chem.Mol(mol)
        AllChem.MMFFSanitizeMolecule(optimized)
        return AllChem.MMFFOptimizeMolecule(optimized, mmffVariant="MMFF94", maxIters=budget) == 0

    low, high = 1, 8000
    assert converges(high)
    while low < high:
        middle = (low + high) // 2
        low, high = (low, middle) if converges(middle) else (middle + 1, high)
    return low


def test_a_molecule_is_judged_against_the_budget_exactly(monkeypatch):
    # A flexible chain converges slowly. Measure how slowly, then put the budget on either side of it.
    # The checker embeds the canonical SMILES (atom order matters to the embedding), so calibrate on that.
    chain = Chem.MolToSmiles(Chem.MolFromSmiles("CC(=O)" + "NCC(=O)" * 4 + "O"))
    embedded = dockability._embed_mol(dockability._MirrorOps().smiles_to_mol(chain), 42, 120)
    needed = _iterations_needed(embedded)
    assert needed > 50  # a real optimization, so the boundary below is meaningful
    for budget, verdict in ((needed - 1, ("force_field_optimization_failed",)), (needed, ()), (needed + 500, ())):
        monkeypatch.setattr(dockability, "FF_MAX_ITERATIONS", budget)
        assert DockabilityChecker(backend="rdkit").check(chain).reasons == verdict, budget


def _ops_with_spies(monkeypatch, *, mmff_sanitize=None):
    """A mirror whose force-field calls are recorded as (name, arguments); optionally a custom MMFF sanitizer."""
    calls = []
    helpers = dockability.rdForceFieldHelpers
    for name in ("MMFFSanitizeMolecule", "MMFFOptimizeMolecule", "UFFOptimizeMolecule"):
        original = getattr(helpers, name)

        def spy(mol, *args, _name=name, _original=original, **kwargs):
            calls.append((_name, args, kwargs))
            if _name == "MMFFSanitizeMolecule" and mmff_sanitize is not None:
                return mmff_sanitize(mol)
            return _original(mol, *args, **kwargs)

        monkeypatch.setattr(helpers, name, spy)
    return dockability._MirrorOps(), calls


def _embedded(smiles):
    return dockability._embed_mol(Chem.MolFromSmiles(smiles), 42, 120)


def test_mmff94_runs_on_a_copy_after_mmff_sanitization_with_the_same_arguments_as_dockstring(monkeypatch):
    ops, calls = _ops_with_spies(monkeypatch)
    mol = _embedded(ASPIRIN)
    before = mol.GetConformer().GetPositions().copy()
    assert ops.refine_mol_with_ff(mol) is mol
    assert [name for name, _, _ in calls] == ["MMFFSanitizeMolecule", "MMFFOptimizeMolecule"]  # no UFF
    assert calls[1][2] == {"mmffVariant": "MMFF94", "maxIters": 1000}
    assert np.array_equal(mol.GetConformer().GetPositions(), before)  # dockstring optimizes a copy, so the input is kept


def test_a_kekulization_failure_in_mmff_falls_back_to_uff_like_dockstring(monkeypatch):
    def cannot_kekulize(mol):
        raise Chem.KekulizeException("simulated")

    ops, calls = _ops_with_spies(monkeypatch, mmff_sanitize=cannot_kekulize)
    mol = _embedded(ASPIRIN)
    assert ops.refine_mol_with_ff(mol) is mol
    assert [name for name, _, _ in calls] == ["MMFFSanitizeMolecule", "UFFOptimizeMolecule"]
    assert calls[1][2] == {"maxIters": 1000}
    # Only a kekulization failure triggers the fallback: any other error from the sanitizer is not swallowed.
    def other_error(mol):
        raise RuntimeError("something else")

    ops, calls = _ops_with_spies(monkeypatch, mmff_sanitize=other_error)
    with pytest.raises(RuntimeError, match="something else"):
        ops.refine_mol_with_ff(mol)
    assert [name for name, _, _ in calls] == ["MMFFSanitizeMolecule"]


def test_an_mmff94_run_that_does_not_converge_is_an_error_and_does_not_try_uff(monkeypatch):
    monkeypatch.setattr(dockability, "FF_MAX_ITERATIONS", 1)
    ops, calls = _ops_with_spies(monkeypatch)
    with pytest.raises(dockability._OptimizationError):
        ops.refine_mol_with_ff(_embedded(IBUPROFEN))
    assert [name for name, _, _ in calls] == ["MMFFSanitizeMolecule", "MMFFOptimizeMolecule"]  # as dockstring: no retry


def test_a_molecule_without_mmff_parameters_goes_straight_to_uff_and_one_without_any_is_an_error(monkeypatch):
    ops, calls = _ops_with_spies(monkeypatch)
    selenide = _embedded("C[Se]C")
    assert ops.refine_mol_with_ff(selenide) is selenide
    assert [name for name, _, _ in calls] == ["UFFOptimizeMolecule"] and calls[0][2] == {"maxIters": 1000}
    calls.clear()
    with pytest.raises(dockability._OptimizationError):
        ops.refine_mol_with_ff(_embedded("[Og]"))
    assert calls == []


def test_a_nonzero_optimizer_status_of_either_kind_is_a_failure(monkeypatch):
    ops, _ = _ops_with_spies(monkeypatch)
    for status in (1, -1):  # needs more iterations / could not be set up
        monkeypatch.setattr(dockability.rdForceFieldHelpers, "MMFFOptimizeMolecule", lambda *a, _s=status, **k: _s)
        with pytest.raises(dockability._OptimizationError):
            ops.refine_mol_with_ff(_embedded(ASPIRIN))
        monkeypatch.setattr(dockability.rdForceFieldHelpers, "UFFOptimizeMolecule", lambda *a, _s=status, **k: _s)
        with pytest.raises(dockability._OptimizationError):
            ops.refine_mol_with_ff(_embedded("C[Se]C"))


def test_force_field_that_does_not_converge_is_distinguished_from_missing_parameters(monkeypatch):
    monkeypatch.setattr(dockability, "FF_MAX_ITERATIONS", 1)
    checker = DockabilityChecker(backend="rdkit")
    assert checker.check(IBUPROFEN).reasons == ("force_field_optimization_failed",)
    assert checker.check("[Og]").reasons == ("no_force_field_parameters",)
    monkeypatch.undo()
    assert DockabilityChecker(backend="rdkit").check(IBUPROFEN).ok  # the shipped iteration budget converges


def test_unexpected_embedding_errors_become_embedding_failed_but_interrupts_propagate(monkeypatch):
    def broken(self, mol, seed=None):
        raise RuntimeError("RDKit exploded")

    for stage in ("embed_mol", "refine_mol_with_ff"):  # both halves of the 3D stage
        with monkeypatch.context() as patch:
            patch.setattr(dockability._MirrorOps, stage, broken)
            assert DockabilityChecker(backend="rdkit").check(ASPIRIN).reasons == ("embedding_failed",)

    for interrupt in (KeyboardInterrupt, SystemExit):
        def stop(self, mol, seed=None, interrupt=interrupt):
            raise interrupt()

        with monkeypatch.context() as patch:
            patch.setattr(dockability._MirrorOps, "embed_mol", stop)
            with pytest.raises(interrupt):
                DockabilityChecker(backend="rdkit").check(ASPIRIN)


def test_no_rdkit_log_noise_leaks_to_stderr(capfd, mirror):
    for smiles in ("[Og]", "[H][H]", "C1CC", "[Xe]"):
        mirror.check(smiles)
    assert capfd.readouterr().err == ""


# determinism, memoization, validation
def test_results_are_deterministic_across_instances_and_memoized_per_instance():
    corpus = VALID[:4] + UNEMBEDDABLE[1:] + ["CC.CC", "[CH3]", "xx", "[Og]"]
    first = [DockabilityChecker(backend="rdkit").check(s) for s in corpus]
    second = [DockabilityChecker(backend="rdkit").check(s) for s in corpus]
    assert first == second
    checker = DockabilityChecker(backend="rdkit")
    assert checker.check(ASPIRIN) is checker.check(ASPIRIN)


def test_non_canonical_input_is_judged_like_its_canonical_form(mirror):
    aspirin = Chem.MolFromSmiles(ASPIRIN)
    for atom in (0, 4, 8, 12):  # the same molecule written starting from different atoms
        assert mirror.check(Chem.MolToSmiles(aspirin, rootedAtAtom=atom, canonical=False)) == mirror.check(ASPIRIN)
    assert mirror.check("O=C(O)c1ccccc1OC(C)=O").ok
    mol = Chem.MolFromSmiles(UNEMBEDDABLE[1])
    variants = sorted({Chem.MolToSmiles(mol, rootedAtAtom=i, canonical=False) for i in range(mol.GetNumAtoms())})
    assert len(variants) > 2
    assert {mirror.check(v).reasons for v in variants[:3]} == {("embedding_failed",)}


@pytest.mark.parametrize("kwargs", [
    {"check_embedding": 1}, {"check_embedding": "yes"}, {"embed_seed": True}, {"embed_seed": -1},
    {"embed_seed": 2**31}, {"embed_seed": 1.5}, {"max_heavy_atoms": 0}, {"max_heavy_atoms": True},
    {"max_heavy_atoms": 12.5}, {"backend": "vina"}, {"backend": None}, {"embedding_timeout_seconds": 0}])
def test_constructor_validates_every_argument(kwargs):
    with pytest.raises(ValueError):
        DockabilityChecker(**kwargs)


def test_checker_arguments_are_keyword_only():
    with pytest.raises(TypeError):
        DockabilityChecker(True)


# signature
def test_signature_describes_the_check_and_is_json_safe(monkeypatch):
    hide_dockstring(monkeypatch)
    checker = DockabilityChecker(check_embedding=False, embed_seed=5, max_heavy_atoms=30)
    signature = checker.signature
    source = Path(dockability.__file__).read_bytes().replace(b"\r\n", b"\n")  # line endings are not part of the identity
    assert set(signature) == {"backend", "resolved_backend", "check_embedding", "embed_seed", "max_heavy_atoms",
                              "embedding_timeout_seconds", "dockstring", "rdkit", "approximate", "skips",
                              "source_sha256"}
    assert signature["backend"] == "dockability_v1" and signature["resolved_backend"] == "rdkit_mirror"
    assert (signature["check_embedding"], signature["embed_seed"], signature["max_heavy_atoms"]) == (False, 5, 30)
    assert signature["embedding_timeout_seconds"] == 10.0
    assert signature["dockstring"] is None and signature["approximate"] is True
    assert signature["skips"] == ["openbabel_protonation", "vina"]
    assert signature["source_sha256"] == hashlib.sha256(source).hexdigest()
    from rdkit import rdBase
    assert signature["rdkit"] == rdBase.rdkitVersion
    json.dumps(signature, allow_nan=False)
    assert checker.backend == "rdkit_mirror" and checker.fallback_reason  # auto fell back, and says why


def test_signature_changes_with_every_setting():
    base = DockabilityChecker(backend="rdkit").signature
    for kwargs in ({"check_embedding": False}, {"embed_seed": 43}, {"max_heavy_atoms": 36},
                   {"embedding_timeout_seconds": 11}):
        assert DockabilityChecker(backend="rdkit", **kwargs).signature != base
    assert DockabilityChecker(backend="rdkit").signature == base


def test_the_source_digest_ignores_line_endings_so_checkouts_on_every_platform_agree(monkeypatch, tmp_path):
    original = Path(dockability.__file__).read_bytes()
    lf = original.replace(b"\r\n", b"\n")
    crlf = lf.replace(b"\n", b"\r\n")
    assert lf != crlf
    expected = hashlib.sha256(lf).hexdigest()
    signatures = []
    for name, text in (("lf", lf), ("crlf", crlf), ("mixed", lf.replace(b"\n", b"\r\n", 5))):
        copy = tmp_path / f"{name}.py"
        copy.write_bytes(text)
        monkeypatch.setattr(dockability, "__file__", str(copy))
        signatures.append(DockabilityChecker(backend="rdkit", check_embedding=False).signature)
    assert [signature["source_sha256"] for signature in signatures] == [expected] * 3
    assert signatures[0] == signatures[1] == signatures[2]
    # A real change to the source still changes it.
    changed = tmp_path / "changed.py"
    changed.write_bytes(crlf + b"# edited\r\n")
    monkeypatch.setattr(dockability, "__file__", str(changed))
    assert DockabilityChecker(backend="rdkit", check_embedding=False).signature["source_sha256"] != expected


def test_normalized_source_bytes_only_rewrites_windows_line_endings(tmp_path):
    path = tmp_path / "sample.py"
    path.write_bytes(b"a\r\nb\nc\r\n\r\nd\re")
    assert dockability.normalized_source_bytes(path) == b"a\nb\nc\n\nd\re"  # a lone carriage return is data
    assert dockability.normalized_source_bytes(str(path)) == dockability.normalized_source_bytes(path)


# backend resolution
def test_dockstring_backend_is_refused_when_the_package_is_absent(monkeypatch):
    hide_dockstring(monkeypatch)
    with pytest.raises(DockstringUnavailable):
        DockabilityChecker(backend="dockstring")
    assert issubclass(DockstringUnavailable, RuntimeError)
    auto = DockabilityChecker(backend="auto")
    assert auto.backend == "rdkit_mirror" and auto.requested_backend == "auto"
    assert DockabilityChecker(backend="rdkit").fallback_reason is None


def pin_distribution_version(monkeypatch, version):
    """Make ``importlib.metadata.version("dockstring")`` answer ``version`` (None: not installed as a distribution)."""
    def fake(name):
        assert name == "dockstring"
        if version is None:
            raise dockability.metadata.PackageNotFoundError(name)
        return version

    monkeypatch.setattr(dockability.metadata, "version", fake)


def test_auto_uses_the_dockstring_helpers_when_they_import_and_work(monkeypatch):
    utils, _ = install_fake_dockstring(monkeypatch, version="9.9.9-fake")
    pin_distribution_version(monkeypatch, None)  # no distribution metadata: the fake module's own version is reported
    for backend in ("auto", "dockstring"):
        checker = DockabilityChecker(backend=backend)
        assert checker.backend == "dockstring_utils" and checker.fallback_reason is None
        assert checker.signature["resolved_backend"] == "dockstring_utils"
        assert checker.signature["dockstring"] == "9.9.9-fake"
    utils.calls.clear()
    assert DockabilityChecker(check_embedding=True).check(ASPIRIN).ok
    # The pipeline ran in dockstring's own order on the helpers rather than a copy of them, except that embedding is
    # RDKit's bounded call (dockstring's embed_mol cannot take a time limit) and so is never routed through the helper.
    assert utils.calls[-4:] == ["smiles_to_mol", "sanitize_mol", "check_mol", "refine_mol_with_ff"]
    assert "embed_mol" not in utils.calls
    forced_mirror = DockabilityChecker(backend="rdkit")
    assert forced_mirror.backend == "rdkit_mirror" and forced_mirror.signature["dockstring"] is None


def test_the_dockstring_version_in_the_signature_comes_from_the_distribution_then_the_module(monkeypatch):
    install_fake_dockstring(monkeypatch, version="9.9.9-fake")
    pin_distribution_version(monkeypatch, "0.3.4")
    assert DockabilityChecker(backend="dockstring").signature["dockstring"] == "0.3.4"  # installed metadata wins
    pin_distribution_version(monkeypatch, None)
    assert DockabilityChecker(backend="dockstring").signature["dockstring"] == "9.9.9-fake"
    # Neither source knows a version string: recorded as None, never as junk.
    install_fake_dockstring(monkeypatch, version=None)
    assert DockabilityChecker(backend="dockstring").signature["dockstring"] is None
    install_fake_dockstring(monkeypatch, version=3)
    assert DockabilityChecker(backend="dockstring").signature["dockstring"] is None
    # The mirror never reports a dockstring version, even when a distribution is installed.
    pin_distribution_version(monkeypatch, "0.3.4")
    assert DockabilityChecker(backend="rdkit").signature["dockstring"] is None
    # The version is part of the identity: different versions give different signatures (cache keys, manifests).
    install_fake_dockstring(monkeypatch, version="1.0")
    pin_distribution_version(monkeypatch, None)
    first = DockabilityChecker(backend="dockstring").signature
    install_fake_dockstring(monkeypatch, version="2.0")
    assert DockabilityChecker(backend="dockstring").signature != first


CORPUS = VALID + UNEMBEDDABLE + [
    "CC.CC", "[Na+].[Cl-]", "[CH3]", "C[O]", "[2H]C", "[H][H]", "[H+]", "[CH3].[CH3]", "[2H]C.[2H]C", "[2H][CH2].C",
    "", "   ", "not_a_smiles", "C1CC", None, 7, "[Og]", "[Xe]", "[Fe]", "C[Sn](C)(C)C", "C[N+](C)(C)C",
    "O=[N+]([O-])c1ccccc1", "CC(=O)Nc1ccc(O)cc1.O", "c1ccc2c(c1)[nH]c1ccccc12"]


@pytest.mark.parametrize("check_embedding", [True, False])
def test_both_backends_agree_on_every_reason_code(monkeypatch, check_embedding):
    install_fake_dockstring(monkeypatch)
    real = DockabilityChecker(backend="dockstring", check_embedding=check_embedding, max_heavy_atoms=40)
    mirror = DockabilityChecker(backend="rdkit", check_embedding=check_embedding, max_heavy_atoms=40)
    assert (real.backend, mirror.backend) == ("dockstring_utils", "rdkit_mirror")
    seen = set()
    for smiles in CORPUS:
        assert real.check(smiles) == mirror.check(smiles), smiles
        seen.update(mirror.check(smiles).reasons)
    assert {"unparseable_smiles", "explicit_hydrogens", "radical", "multiple_fragments"} <= seen
    assert ({"embedding_failed", "no_force_field_parameters"} <= seen) == check_embedding


def test_both_backends_agree_on_the_heavy_atom_limit(monkeypatch):
    install_fake_dockstring(monkeypatch)
    real = DockabilityChecker(backend="dockstring", max_heavy_atoms=10)
    mirror = DockabilityChecker(backend="rdkit", max_heavy_atoms=10)
    for smiles in (ASPIRIN, "CCO", "CC.CC.CC.CC.CC.CC"):
        assert real.check(smiles) == mirror.check(smiles)
    assert real.check(ASPIRIN).reasons == ("too_many_heavy_atoms",)


def test_force_field_failures_are_told_apart_even_though_dockstring_raises_one_exception_for_both(monkeypatch):
    def refine(mol):
        # Like dockstring: one exception class for "no parameters" and for "did not converge".
        errors = sys.modules["dockstring.errors"]
        if not (AllChem.MMFFHasAllMoleculeParams(mol) or AllChem.UFFHasAllMoleculeParams(mol)):
            raise errors.StructureOptimizationError("no force field")
        if mol.GetNumAtoms() > 25:  # hydrogens included: aspirin (21) passes, ibuprofen (33) does not
            raise errors.StructureOptimizationError("did not converge")
        return mol

    install_fake_dockstring(monkeypatch, overrides={"refine_mol_with_ff": refine})
    checker = DockabilityChecker(backend="dockstring")
    assert checker.check(ASPIRIN).ok
    assert checker.check(IBUPROFEN).reasons == ("force_field_optimization_failed",)
    assert checker.check("[Og]").reasons == ("no_force_field_parameters",)


def test_helpers_that_reject_the_probe_molecule_are_not_trusted(monkeypatch):
    def never_converges(mol):
        raise sys.modules["dockstring.errors"].StructureOptimizationError("did not converge")

    install_fake_dockstring(monkeypatch, overrides={"refine_mol_with_ff": never_converges})
    with pytest.raises(DockstringUnavailable, match="probe"):
        DockabilityChecker(backend="dockstring")
    assert DockabilityChecker(backend="auto").backend == "rdkit_mirror"


def test_dockstring_exception_with_missing_parameters_maps_to_no_force_field_parameters(monkeypatch):
    install_fake_dockstring(monkeypatch)
    checker = DockabilityChecker(backend="dockstring")
    assert checker.check("[Og]").reasons == ("no_force_field_parameters",)
    assert checker.check("[Og]") == DockabilityChecker(backend="rdkit").check("[Og]")


def test_unclassifiable_sanity_failure_from_dockstring_is_reported_as_such(monkeypatch):
    def strict_check_mol(mol):
        # A hypothetical stricter DOCKSTRING that also refuses charged molecules.
        if any(a.GetFormalCharge() for a in mol.GetAtoms()):
            raise sys.modules["dockstring.errors"].SanityError("charged")

    install_fake_dockstring(monkeypatch, overrides={"check_mol": strict_check_mol})
    checker = DockabilityChecker(backend="dockstring")
    assert checker.check("C[N+](C)(C)C").reasons == ("sanity_check_failed",)
    assert checker.check(ASPIRIN).ok


def test_unexpected_exceptions_in_the_dockstring_backends_3d_stage_become_embedding_failed(monkeypatch):
    calls = []

    def flaky_refine(mol):
        calls.append(1)
        if len(calls) > 1:  # the probe at construction succeeds; real molecules then fail
            raise RuntimeError("boom")
        return mol

    install_fake_dockstring(monkeypatch, overrides={"refine_mol_with_ff": flaky_refine})
    checker = DockabilityChecker(backend="dockstring", embed_seed=11)
    assert checker.check(ASPIRIN).reasons == ("embedding_failed",)
    assert len(calls) == 2
    # An unexpected error out of RDKit's own embedding call is treated the same way.
    monkeypatch.setattr(rdDistGeom, "EmbedMolecule", lambda mol, params: (_ for _ in ()).throw(RuntimeError("boom")))
    assert checker.check(IBUPROFEN).reasons == ("embedding_failed",)


def test_interrupts_propagate_through_the_dockstring_backend_too(monkeypatch):
    state = {"armed": False}

    def interrupted(mol):
        if state["armed"]:
            raise KeyboardInterrupt()
        return mol

    install_fake_dockstring(monkeypatch, overrides={"refine_mol_with_ff": interrupted})
    checker = DockabilityChecker(backend="dockstring")
    state["armed"] = True
    with pytest.raises(KeyboardInterrupt):
        checker.check(ASPIRIN)
    # ... and so does an interrupt that arrives while RDKit is embedding.
    state["armed"] = False
    monkeypatch.setattr(rdDistGeom, "EmbedMolecule", lambda mol, params: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        checker.check(IBUPROFEN)


@pytest.mark.parametrize("missing", ["smiles_to_mol", "sanitize_mol", "check_mol", "refine_mol_with_ff"])
def test_a_dockstring_without_the_expected_helpers_is_not_trusted(monkeypatch, missing):
    install_fake_dockstring(monkeypatch, omit=(missing,))
    with pytest.raises(DockstringUnavailable, match=missing):
        DockabilityChecker(backend="dockstring")
    fallback = DockabilityChecker(backend="auto")
    assert fallback.backend == "rdkit_mirror" and missing in fallback.fallback_reason
    assert fallback.check(ASPIRIN).ok  # and the fallback works


def test_helpers_the_checker_does_not_call_are_not_required(monkeypatch):
    # Embedding is bounded by the checker itself, so a dockstring without embed_mol (or EmbeddingError) is still usable.
    _, errors = install_fake_dockstring(monkeypatch, omit=("embed_mol",))
    del errors.EmbeddingError
    checker = DockabilityChecker(backend="dockstring")
    assert checker.backend == "dockstring_utils" and checker.check(ASPIRIN).ok
    assert checker.check(UNEMBEDDABLE[0]).reasons == ("embedding_failed",)


def test_a_dockstring_with_a_different_interface_is_caught_by_the_probe(monkeypatch):
    install_fake_dockstring(monkeypatch, overrides={"refine_mol_with_ff": lambda mol, extra: mol})  # wrong arity
    with pytest.raises(DockstringUnavailable, match="probe"):
        DockabilityChecker(backend="dockstring")
    auto = DockabilityChecker(backend="auto")
    assert auto.backend == "rdkit_mirror" and "probe" in auto.fallback_reason
    # Without the embedding stage the broken helper is never used, so the structural checks still run on dockstring.
    assert DockabilityChecker(backend="dockstring", check_embedding=False).backend == "dockstring_utils"


def test_in_place_dockstring_helpers_that_return_none_are_tolerated(monkeypatch):
    # Helpers that modify the molecule in place and return None must not be mistaken for failures.
    def sanitize_in_place(mol):
        return None

    install_fake_dockstring(monkeypatch, overrides={
        "sanitize_mol": sanitize_in_place, "refine_mol_with_ff": lambda mol: None})
    checker = DockabilityChecker(backend="dockstring")
    assert checker.backend == "dockstring_utils"
    assert checker.check(ASPIRIN).ok
    assert checker.check("CC.CC").reasons == ("multiple_fragments",)


def test_auto_backend_falls_back_when_importing_dockstring_raises_something_other_than_importerror(monkeypatch):
    # A broken native dependency can raise OSError/RuntimeError at import time; that must not crash construction.
    import docking_selection.dockability as module

    def broken():
        raise OSError("simulated broken native library")

    monkeypatch.setattr(module, "_import_dockstring", broken)
    checker = module.DockabilityChecker(backend="auto")
    assert checker.backend == "rdkit_mirror" and "OSError" in checker.fallback_reason
    with pytest.raises(module.DockstringUnavailable):
        module.DockabilityChecker(backend="dockstring")


def test_checking_restores_whatever_rdkit_log_state_it_found(monkeypatch):
    # A dockstring helper that switches the info log on (as the real sanitize_mol does) must not leave it on.
    import docking_selection.dockability as module
    from rdkit import rdBase

    checker = module.DockabilityChecker(backend="rdkit", check_embedding=False)
    original = checker._evaluate_unguarded

    def leaky(smiles):
        rdBase.EnableLog("rdApp.info")
        rdBase.DisableLog("rdApp.warning")
        return original(smiles)

    monkeypatch.setattr(checker, "_evaluate_unguarded", leaky)
    rdBase.DisableLog("rdApp.info")
    rdBase.EnableLog("rdApp.warning")
    before = rdBase.LogStatus()
    assert checker.check("CCO").ok
    assert rdBase.LogStatus() == before
    # ... and the same when the log was on to begin with.
    rdBase.EnableLog("rdApp.info")
    before = rdBase.LogStatus()
    assert checker.check("CCN").ok
    assert rdBase.LogStatus() == before
    rdBase.DisableLog("rdApp.info")  # leave the process as the rest of the suite expects it
