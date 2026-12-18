"""Pre-flight check that DOCKSTRING will not reject a molecule before it takes a docking slot.

A failed or interrupted docking attempt still consumes a slot of the run's docking budget, so a
molecule that DOCKSTRING is certain to reject should never be selected. ``Target.dock`` runs, in
order: canonicalize -> ``smiles_to_mol`` -> ``sanitize_mol`` (uncharge) -> ``check_mol`` (raises
``SanityError`` when an explicit hydrogen atom, a radical electron, or a fragment count other than
one is found) -> Open Babel protonation at pH 7.4 -> ``embed_mol`` (``AddHs`` + ETKDG embedding)
-> ``refine_mol_with_ff`` (MMFF94 with a UFF fallback, else UFF; no parameters or no convergence
within 1000 iterations is an error) -> stereochemistry assignment -> Vina. This module runs
everything up to and including the force field step and reports why a molecule would be rejected.

Two backends give the same reason codes:

* ``dockstring_utils`` calls the real ``dockstring.utils`` helpers ``smiles_to_mol``,
  ``sanitize_mol``, ``check_mol`` and ``refine_mol_with_ff`` and maps ``dockstring.errors``
  exceptions to reason codes (used when the package is importable and its interface checks out);
* ``rdkit_mirror`` re-implements those four steps with RDKit alone, using the same RDKit calls in
  the same control flow (MMFF94 after ``MMFFSanitizeMolecule`` with a ``KekulizeException``
  fallback to UFF, UFF when there are no MMFF parameters, an error otherwise, any non-zero
  optimization status a failure, 1000 iterations), so the check also runs where DOCKSTRING and
  Open Babel are not installed (Windows, CI).

``tests/test_docking_selection_dockstring_real.py`` runs both backends against the installed
DOCKSTRING 0.3.4 on a battery of molecules and asserts equal reason codes (it is skipped where
DOCKSTRING is absent); the mirror is a re-implementation, not DOCKSTRING's code.

Embedding is the one step that is *not* DOCKSTRING's helper, in either backend.
``dockstring.utils.embed_mol`` cannot take a time limit, and a stereo-specified molecule built
from an unembeddable unit can spend 30-50 s failing inside RDKit, in-process and uninterruptible,
for every pool member the selector checks. Embedding therefore goes through
``rdDistGeom.EmbedMolecule(mol, params)`` with ``params.timeout`` (RDKit's own native bound, in
whole seconds), and a molecule that exceeds it is reported as ``embedding_timeout`` and is not
dockable. The ``EmbedParameters`` reproduce the exact ETKDG variant of DOCKSTRING's call
``AllChem.EmbedMolecule(mol, randomSeed=seed, maxAttempts=10 * numAtoms)``: the tests compare
success, failure, and conformer coordinates of both calls on a battery of molecules (bit-identical
with the RDKit version they were written against), and that comparison is what to rerun after an
RDKit upgrade. Only the clock differs: a molecule that needs more than the timeout is rejected
here even though DOCKSTRING itself, given unlimited time, might still embed it, and because the
limit is wall-clock a molecule near it can be accepted on a fast machine and rejected on a slow
one (the timeout is part of the signature, and results are memoized per checker). The total
pre-flight time is therefore bounded by ``pool_size x embedding_timeout_seconds``.

Limitations, stated plainly: this is an **approximation**, not a guarantee. Protonation at pH 7.4
happens in the real run (it needs ``obabel``) and can change what embeds or optimizes, and Vina
itself can find no pose. The check only screens out clear failures; a molecule that passes can
still fail when docked, and the controller must keep treating a failed attempt as a spent slot.
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
import hashlib
import importlib
from importlib import metadata
import math
from numbers import Real
from pathlib import Path

from rdkit import Chem, rdBase
from rdkit.Chem import rdDistGeom, rdForceFieldHelpers
from rdkit.Chem.MolStandardize import rdMolStandardize

UNPARSEABLE_SMILES = "unparseable_smiles"
EXPLICIT_HYDROGENS = "explicit_hydrogens"
RADICAL = "radical"
MULTIPLE_FRAGMENTS = "multiple_fragments"
SANITY_CHECK_FAILED = "sanity_check_failed"  # dockstring's check_mol rejected it for a reason this module cannot classify
TOO_MANY_HEAVY_ATOMS = "too_many_heavy_atoms"
EMBEDDING_FAILED = "embedding_failed"
EMBEDDING_TIMEOUT = "embedding_timeout"  # the embedding hit ``embedding_timeout_seconds``: not dockable
NO_FORCE_FIELD_PARAMETERS = "no_force_field_parameters"
FORCE_FIELD_OPTIMIZATION_FAILED = "force_field_optimization_failed"
REASONS = (UNPARSEABLE_SMILES, EXPLICIT_HYDROGENS, RADICAL, MULTIPLE_FRAGMENTS, SANITY_CHECK_FAILED,
           TOO_MANY_HEAVY_ATOMS, EMBEDDING_FAILED, EMBEDDING_TIMEOUT, NO_FORCE_FIELD_PARAMETERS,
           FORCE_FIELD_OPTIMIZATION_FAILED)

FF_MAX_ITERATIONS = 1000  # dockstring.utils.refine_mol_with_ff's default ``max_iters``
DEFAULT_EMBEDDING_TIMEOUT_SECONDS = 10.0
_MAX_RDKIT_TIMEOUT = 2**32 - 1  # EmbedParameters.timeout is an unsigned int number of seconds
BACKENDS = ("auto", "dockstring", "rdkit")
_CACHE_LIMIT = 50000
_PROBE_SMILES = "Oc1ccccc1C"  # small, ordinary molecule used to prove a dockstring interface works before trusting it


def _log_state():
    """RDKit's per-level log switches, e.g. ``{"rdApp.info": False, "rdApp.warning": True, ...}``."""
    state = {}
    for line in rdBase.LogStatus().splitlines():
        name, _, status = line.partition(":")
        if name and status in ("enabled", "disabled"):
            state[name] = status == "enabled"
    return state


def _restore_log_state(before):
    for name, was_enabled in before.items():
        if _log_state().get(name) != was_enabled:
            (rdBase.EnableLog if was_enabled else rdBase.DisableLog)(name)


class DockstringUnavailable(RuntimeError):
    """``backend="dockstring"`` was requested but the installed package cannot be used."""


class _SanityError(Exception):
    pass


class _EmbeddingError(Exception):
    pass


class _EmbeddingTimeout(_EmbeddingError):
    pass


class _OptimizationError(Exception):
    pass


class _UnusableDockstring(Exception):
    pass


@dataclass(frozen=True)
class DockabilityResult:
    """Outcome of one pre-flight check; ``reasons`` is empty exactly when ``ok``."""
    ok: bool
    reasons: tuple[str, ...] = ()

    def __post_init__(self):
        object.__setattr__(self, "reasons", tuple(self.reasons))
        if type(self.ok) is not bool or any(r not in REASONS for r in self.reasons) or self.ok == bool(self.reasons):
            raise ValueError("DockabilityResult needs ok=True with no reasons, or ok=False with known reasons")

    def to_dict(self):
        return {"ok": self.ok, "reasons": list(self.reasons)}


def _sanity_reasons(mol):
    """The three conditions dockstring's ``check_mol`` rejects, in a fixed order."""
    reasons = []
    if any(atom.GetAtomicNum() == 1 for atom in mol.GetAtoms()):
        reasons.append(EXPLICIT_HYDROGENS)
    if any(atom.GetNumRadicalElectrons() for atom in mol.GetAtoms()):
        reasons.append(RADICAL)
    if len(Chem.GetMolFrags(mol)) != 1:
        reasons.append(MULTIPLE_FRAGMENTS)
    return reasons


def _has_force_field(mol):
    with rdBase.BlockLogs():  # RDKit prints one UFFTYPER line per unsupported atom otherwise
        return bool(rdForceFieldHelpers.MMFFHasAllMoleculeParams(mol)
                    or rdForceFieldHelpers.UFFHasAllMoleculeParams(mol))


def normalized_source_bytes(path):
    """A source file's bytes with Windows line endings turned into ``\\n``.

    Signatures hash source files so that a changed implementation changes the cache key. Hashing the
    raw bytes would make a Windows checkout (CRLF, ``core.autocrlf``) and a Linux or macOS checkout
    of the same commit disagree, and a run resumed on the other platform would look stale.
    """
    return Path(path).read_bytes().replace(b"\r\n", b"\n")


def _require_bounded_embedding():
    """Fail loudly if this RDKit cannot bound embedding time (an unbounded check is the bug being avoided)."""
    parameters = rdDistGeom.EmbedParameters()
    causes = getattr(rdDistGeom, "EmbedFailureCauses", None)
    if not all(hasattr(parameters, name) for name in ("timeout", "trackFailures", "GetFailureCounts")) \
            or not hasattr(causes, "EXCEEDED_TIMEOUT"):
        raise RuntimeError(
            f"RDKit {rdBase.rdkitVersion} cannot limit embedding time (EmbedParameters.timeout is missing): "
            "upgrade RDKit, or construct DockabilityChecker(check_embedding=False)")


def _embed_parameters(seed, num_atoms, timeout_seconds):
    """ETKDG settings of ``AllChem.EmbedMolecule(mol, randomSeed=seed, maxAttempts=10 * num_atoms)``, plus a time limit.

    Every field the keyword form exposes is set to that function's documented default instead of
    borrowing a preset such as ``ETKDGv3()``, so a future change to a preset cannot silently change
    what is being mirrored. ``maxIterations`` is the new name of ``maxAttempts``; the budget is
    ``10 * num_atoms`` of the hydrogen-added molecule, as in ``dockstring.utils.embed_mol``.
    RDKit counts the timeout in whole seconds, so fractions of a second round up (never to zero,
    which would mean "no limit"). ``trackFailures`` only makes RDKit count why attempts failed
    (used to tell a timeout from a geometrically impossible molecule); it does not change the result.
    """
    params = rdDistGeom.EmbedParameters()
    params.randomSeed = seed
    params.maxIterations = 10 * num_atoms
    params.clearConfs = True
    params.useRandomCoords = False
    params.boxSizeMult = 2.0
    params.randNegEig = True
    params.numZeroFail = 1
    params.optimizerForceTol = 0.001
    params.ignoreSmoothingFailures = False
    params.enforceChirality = True
    params.useExpTorsionAnglePrefs = True
    params.useBasicKnowledge = True
    params.useSmallRingTorsions = False
    params.useMacrocycleTorsions = True
    params.ETversion = 2
    params.useMacrocycle14config = True
    params.timeout = min(max(1, math.ceil(timeout_seconds)), _MAX_RDKIT_TIMEOUT)
    params.trackFailures = True
    return params


def _embed_mol(mol, seed, timeout_seconds):
    """``dockstring.utils.embed_mol`` with a time limit: add hydrogens, embed one conformer, return the new molecule.

    Raises ``_EmbeddingTimeout`` when RDKit gave up because of the clock and ``_EmbeddingError`` when it
    gave up for any other reason (``dockstring.utils.embed_mol`` raises ``EmbeddingError`` when no
    conformer results).
    """
    mol = Chem.AddHs(mol)
    params = _embed_parameters(seed, mol.GetNumAtoms(), timeout_seconds)
    with rdBase.BlockLogs():
        conformer_id = rdDistGeom.EmbedMolecule(mol, params)
    if conformer_id >= 0 and mol.GetNumConformers():
        return mol
    counts = tuple(params.GetFailureCounts())
    cause = int(rdDistGeom.EmbedFailureCauses.EXCEEDED_TIMEOUT)
    if cause < len(counts) and counts[cause] > 0:
        raise _EmbeddingTimeout()
    raise _EmbeddingError()


class _MirrorOps:
    """RDKit-only versions of the ``dockstring.utils`` steps that run before Vina."""
    name = "rdkit_mirror"

    def __init__(self, embedding_timeout_seconds=DEFAULT_EMBEDDING_TIMEOUT_SECONDS):
        self._uncharger = rdMolStandardize.Uncharger()
        self.embedding_timeout_seconds = embedding_timeout_seconds

    def smiles_to_mol(self, smiles):
        with rdBase.BlockLogs():
            mol = Chem.MolFromSmiles(smiles)
        if mol is None:
            raise ValueError("unparseable_smiles")
        return mol

    def sanitize_mol(self, mol):
        return self._uncharger.uncharge(mol)

    def check_mol(self, mol):
        if _sanity_reasons(mol):
            raise _SanityError()

    def embed_mol(self, mol, seed):
        return _embed_mol(mol, seed, self.embedding_timeout_seconds)

    def refine_mol_with_ff(self, mol):
        """``dockstring.utils.refine_mol_with_ff`` step for step: both optimizers work on a copy of ``mol``."""
        with rdBase.BlockLogs():
            if rdForceFieldHelpers.MMFFHasAllMoleculeParams(mol):
                try:
                    status = self._optimize_mmff94(mol)
                except Chem.KekulizeException:  # MMFFSanitizeMolecule could not kekulize: dockstring tries UFF
                    status = self._optimize_uff(mol)
            elif rdForceFieldHelpers.UFFHasAllMoleculeParams(mol):
                status = self._optimize_uff(mol)
            else:
                raise _OptimizationError()
        if status != 0:  # 0 converged, 1 needs more iterations, -1 could not be set up
            raise _OptimizationError()
        return mol

    @staticmethod
    def _optimize_mmff94(mol):
        optimized = copy.copy(mol)
        rdForceFieldHelpers.MMFFSanitizeMolecule(optimized)
        return rdForceFieldHelpers.MMFFOptimizeMolecule(optimized, mmffVariant="MMFF94", maxIters=FF_MAX_ITERATIONS)

    @staticmethod
    def _optimize_uff(mol):
        return rdForceFieldHelpers.UFFOptimizeMolecule(copy.copy(mol), maxIters=FF_MAX_ITERATIONS)


class _DockstringOps:
    """The real ``dockstring.utils`` helpers, with its exceptions mapped to this module's own.

    ``embed_mol`` is deliberately not DOCKSTRING's: it cannot take a time limit (see the module
    docstring), so embedding is the bounded RDKit call shared with the mirror and DOCKSTRING's
    ``embed_mol`` and ``EmbeddingError`` are neither required nor called.
    """
    name = "dockstring_utils"
    FUNCTIONS = ("smiles_to_mol", "sanitize_mol", "check_mol", "refine_mol_with_ff")
    ERRORS = ("SanityError", "StructureOptimizationError")

    def __init__(self, utils, errors, embedding_timeout_seconds=DEFAULT_EMBEDDING_TIMEOUT_SECONDS):
        missing = ([f"utils.{n}" for n in self.FUNCTIONS if not callable(getattr(utils, n, None))]
                   + [f"errors.{n}" for n in self.ERRORS if not isinstance(getattr(errors, n, None), type)])
        if missing:
            raise _UnusableDockstring("installed dockstring lacks " + ", ".join(missing))
        self.utils, self.errors = utils, errors
        self.embedding_timeout_seconds = embedding_timeout_seconds

    def smiles_to_mol(self, smiles):
        return self.utils.smiles_to_mol(smiles)

    def sanitize_mol(self, mol):
        result = self.utils.sanitize_mol(mol)
        return mol if result is None else result  # tolerate an in-place implementation

    def check_mol(self, mol):
        try:
            self.utils.check_mol(mol)
        except self.errors.SanityError as exc:
            raise _SanityError() from exc

    def embed_mol(self, mol, seed):
        return _embed_mol(mol, seed, self.embedding_timeout_seconds)

    def refine_mol_with_ff(self, mol):
        try:
            # dockstring's smiles_to_mol switches the error log back on inside the checker's own BlockLogs, and RDKit
            # prints one UFFTYPER line per unsupported atom when the parameter lookup runs inside refine_mol_with_ff.
            with rdBase.BlockLogs():
                self.utils.refine_mol_with_ff(mol)
        except self.errors.StructureOptimizationError as exc:
            raise _OptimizationError() from exc
        return mol


def _import_dockstring():
    return importlib.import_module("dockstring.utils"), importlib.import_module("dockstring.errors")


def _dockstring_version(utils):
    try:
        return metadata.version("dockstring")
    except metadata.PackageNotFoundError:
        version = getattr(utils, "__version__", None)
        return version if isinstance(version, str) else None


class DockabilityChecker:
    """Report whether DOCKSTRING would accept a molecule up to the force-field step.

    ``check`` never raises for a bad molecule and is deterministic: embedding always uses
    ``embed_seed`` (the seed the run docks with, so the same conformer search is attempted).
    Results are memoized per SMILES string. Structural problems (``unparseable_smiles``,
    ``explicit_hydrogens``, ``radical``, ``multiple_fragments``, ``too_many_heavy_atoms``) are all
    reported together and skip embedding; only a structurally sound molecule is embedded and
    optimized, which can add ``embedding_failed``, ``embedding_timeout``,
    ``no_force_field_parameters`` or ``force_field_optimization_failed``. With
    ``check_embedding=False`` only the structural checks run (fast; no 3D work).
    ``max_heavy_atoms`` is judged before any 3D work, so an oversized molecule costs no embedding time.

    ``embedding_timeout_seconds`` (finite, greater than zero, default 10) bounds each embedding with
    RDKit's own timeout, which counts whole seconds: a fraction rounds up, so 0.5 acts as 1 s.
    A molecule that exceeds it is ``embedding_timeout`` and not dockable. The worst-case cost of
    checking a pool is therefore ``pool size x embedding_timeout_seconds``; ordinary molecules embed in
    milliseconds, and without the bound one unembeddable 31-heavy-atom molecule took 28-48 s. The
    limit is wall-clock time, so a molecule that needs about as long as the limit can be accepted on a
    fast machine and rejected on a slow one; it is part of ``signature``.

    ``backend``: ``"auto"`` uses ``dockstring.utils`` when it imports and passes a probe
    molecule, else the RDKit mirror (``fallback_reason`` says why); ``"dockstring"`` insists on
    the real helpers and raises ``DockstringUnavailable``; ``"rdkit"`` always uses the mirror.
    """

    def __init__(self, *, check_embedding=True, embed_seed=42, max_heavy_atoms=None, backend="auto",
                 embedding_timeout_seconds=DEFAULT_EMBEDDING_TIMEOUT_SECONDS):
        if type(check_embedding) is not bool:
            raise ValueError("check_embedding must be a boolean")
        if type(embed_seed) is not int or not 0 <= embed_seed <= 2**31 - 1:
            raise ValueError("embed_seed must be an integer from 0 to 2147483647")
        if max_heavy_atoms is not None and (type(max_heavy_atoms) is not int or max_heavy_atoms < 1):
            raise ValueError("max_heavy_atoms must be None or a positive integer")
        if backend not in BACKENDS:
            raise ValueError("backend must be 'auto', 'dockstring', or 'rdkit'")
        timeout = embedding_timeout_seconds
        try:
            valid = not isinstance(timeout, bool) and isinstance(timeout, Real) and math.isfinite(timeout) and timeout > 0
        except OverflowError:  # an integer too large for a float
            valid = False
        if not valid:
            raise ValueError("embedding_timeout_seconds must be a finite number greater than zero")
        timeout = float(timeout)
        if check_embedding:
            _require_bounded_embedding()
        self.check_embedding, self.embed_seed, self.max_heavy_atoms = check_embedding, embed_seed, max_heavy_atoms
        self.embedding_timeout_seconds = timeout
        self.requested_backend = backend
        self.fallback_reason: str | None = None
        self._cache: dict[str, DockabilityResult] = {}
        self._ops, version = self._resolve(backend)
        self.backend = self._ops.name
        self.signature = {
            "backend": "dockability_v1", "resolved_backend": self.backend, "check_embedding": check_embedding,
            "embed_seed": embed_seed, "max_heavy_atoms": max_heavy_atoms,
            "embedding_timeout_seconds": self.embedding_timeout_seconds, "dockstring": version,
            "rdkit": rdBase.rdkitVersion, "approximate": True, "skips": ["openbabel_protonation", "vina"],
            "source_sha256": hashlib.sha256(normalized_source_bytes(__file__)).hexdigest()}

    def _resolve(self, backend):
        if backend == "rdkit":
            return _MirrorOps(self.embedding_timeout_seconds), None
        try:
            try:
                utils, errors = _import_dockstring()
            except Exception as exc:  # noqa: BLE001 - a broken install (not just a missing one) must not crash construction
                raise _UnusableDockstring(f"dockstring could not be imported ({type(exc).__name__})") from exc
            ops = _DockstringOps(utils, errors, self.embedding_timeout_seconds)
            self._ops = ops  # the probe runs through the same code path as real checks
            try:
                probe = self._evaluate(_PROBE_SMILES)
            except Exception as exc:  # noqa: BLE001 - a helper with a different interface is "unusable", not a crash
                raise _UnusableDockstring(f"dockstring helpers failed on a probe molecule ({type(exc).__name__})") from exc
            if probe:
                raise _UnusableDockstring("dockstring helpers rejected a plain probe molecule: " + "+".join(probe))
            return ops, _dockstring_version(utils)
        except (ImportError, _UnusableDockstring) as exc:
            if backend == "dockstring":
                raise DockstringUnavailable(f"dockstring backend unavailable: {exc}") from exc
            self.fallback_reason = str(exc)
            return _MirrorOps(self.embedding_timeout_seconds), None

    def check(self, smiles) -> DockabilityResult:
        key = smiles if isinstance(smiles, str) else None
        if key is not None and key in self._cache:
            return self._cache[key]
        reasons = self._evaluate(smiles)
        result = DockabilityResult(not reasons, reasons)
        if key is not None and len(self._cache) < _CACHE_LIMIT:
            self._cache[key] = result
        return result

    def _evaluate(self, smiles):
        # dockstring.utils.sanitize_mol leaves RDKit's info log switched on for the whole process, and BlockLogs
        # does not undo a level that a callee enables inside it. Without restoring the state ourselves, every later
        # RDKit call (including the controller's own screening) would print progress lines like "Running Uncharger".
        before = _log_state()
        try:
            with rdBase.BlockLogs():
                return self._evaluate_unguarded(smiles)
        finally:
            _restore_log_state(before)

    def _evaluate_unguarded(self, smiles):
        ops = self._ops
        if not isinstance(smiles, str) or not smiles.strip():
            return (UNPARSEABLE_SMILES,)
        with rdBase.BlockLogs():
            parsed = Chem.MolFromSmiles(smiles)
        if parsed is None or not parsed.GetNumAtoms():
            return (UNPARSEABLE_SMILES,)
        # The controller's docking worker hands DOCKSTRING the canonical isomeric SMILES.
        canonical = Chem.MolToSmiles(parsed, canonical=True, isomericSmiles=True)
        try:
            mol = ops.sanitize_mol(ops.smiles_to_mol(canonical))
        except Exception:  # noqa: BLE001 - anything DOCKSTRING's own parsing/uncharging rejects, it cannot process
            return (UNPARSEABLE_SMILES,)
        reasons = []
        try:
            ops.check_mol(mol)
        except _SanityError:
            # Classify with RDKit; the real check_mol only says that something failed.
            reasons.extend(_sanity_reasons(mol) or [SANITY_CHECK_FAILED])
        if self.max_heavy_atoms is not None and mol.GetNumHeavyAtoms() > self.max_heavy_atoms:
            reasons.append(TOO_MANY_HEAVY_ATOMS)
        if reasons or not self.check_embedding:
            return tuple(reasons)
        try:
            embedded = ops.embed_mol(mol, self.embed_seed)
        except _EmbeddingTimeout:
            return (EMBEDDING_TIMEOUT,)
        except Exception:  # noqa: BLE001 - any embedding failure would fail DOCKSTRING too; interrupts still propagate
            return (EMBEDDING_FAILED,)
        try:
            ops.refine_mol_with_ff(embedded)
        except _OptimizationError:
            return (FORCE_FIELD_OPTIMIZATION_FAILED,) if _has_force_field(embedded) else (NO_FORCE_FIELD_PARAMETERS,)
        except Exception:  # noqa: BLE001 - same policy as embedding
            return (EMBEDDING_FAILED,)
        return ()
