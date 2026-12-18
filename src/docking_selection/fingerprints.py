"""Fingerprint, scaffold, and score-direction helpers shared by the selection modules.

Plain RDKit and NumPy only, so this imports on any platform and never touches the
controller or DOCKSTRING.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Sequence

from rdkit import Chem, DataStructs, rdBase
from rdkit.Chem import rdFingerprintGenerator
from rdkit.Chem.Scaffolds import MurckoScaffold

DIRECTIONS = ("minimize", "maximize")
MAX_SMILES_LENGTH = 2000  # same limit as the controller's chemistry screen


@dataclass(frozen=True)
class FingerprintSpec:
    """Morgan fingerprint settings. Defaults match the controller's ``RDKitChemistry``."""
    radius: int = 2
    bits: int = 2048
    include_chirality: bool = True

    def __post_init__(self):
        if type(self.radius) is not int or not 0 <= self.radius <= 6:
            raise ValueError("Fingerprint radius must be an integer from 0 to 6")
        if type(self.bits) is not int or not 64 <= self.bits <= 16384:
            raise ValueError("Fingerprint bits must be an integer from 64 to 16384")
        if type(self.include_chirality) is not bool:
            raise ValueError("include_chirality must be a boolean")

    @classmethod
    def from_settings(cls, settings):
        """Build from the controller's ``chemistry.settings`` dict (radius, bits, include_chirality)."""
        if settings is None:
            return cls()
        return cls(radius=settings["radius"], bits=settings["bits"],
                   include_chirality=settings["include_chirality"])

    def to_dict(self):
        return asdict(self)


class Fingerprinter:
    """Parse SMILES and produce fingerprints/scaffolds under one fixed ``FingerprintSpec``."""

    def __init__(self, spec: FingerprintSpec | None = None, cache_size: int = 4096):
        self.spec = spec or FingerprintSpec()
        self.cache_size = cache_size
        self._generator = rdFingerprintGenerator.GetMorganGenerator(
            radius=self.spec.radius, fpSize=self.spec.bits,
            includeChirality=self.spec.include_chirality)
        self._cache: dict[str, object] = {}

    def mol(self, smiles):
        """Parse ``smiles`` or raise ValueError with a fixed, non-sensitive message.

        Strings over ``MAX_SMILES_LENGTH`` are refused before RDKit sees them (the controller's own screen
        uses the same limit); a pathologically long string can crash the RDKit process outright.
        """
        if not isinstance(smiles, str) or not smiles.strip() or len(smiles) > MAX_SMILES_LENGTH:
            raise ValueError("invalid_smiles_field")
        with rdBase.BlockLogs():
            mol = Chem.MolFromSmiles(smiles)
        if mol is None or not mol.GetNumHeavyAtoms():
            raise ValueError("unparseable_or_empty_smiles")
        return mol

    def canonical(self, smiles):
        """Canonical isomeric SMILES, the same convention the controller uses for molecule IDs."""
        return Chem.MolToSmiles(self.mol(smiles), canonical=True, isomericSmiles=True)

    def fingerprint(self, smiles):
        fp = self._cache.get(smiles)
        if fp is None:
            fp = self._generator.GetFingerprint(self.mol(smiles))
            if len(self._cache) < self.cache_size:
                self._cache[smiles] = fp
        return fp

    def fingerprint_mol(self, mol):
        """Fingerprint an already-parsed molecule (uncached; used for bulk loading)."""
        return self._generator.GetFingerprint(mol)

    def scaffold(self, smiles, generic=False):
        """Bemis-Murcko scaffold SMILES without stereo; ``""`` for acyclic molecules.

        ``generic=True`` collapses every atom to carbon and every bond to single, which groups
        scaffolds by shape so that heteroatom swaps do not count as new chemotypes.
        Keep the original scaffold if RDKit cannot sanitize the all-carbon form.
        """
        core = MurckoScaffold.GetScaffoldForMol(self.mol(smiles))
        if core is None or core.GetNumAtoms() == 0:
            return ""
        if generic:
            try:
                core = MurckoScaffold.MakeScaffoldGeneric(core)
            except Chem.AtomValenceException:
                pass
        return Chem.MolToSmiles(core, isomericSmiles=False)

    def signature(self):
        return self.spec.to_dict()


def tanimoto(a, b):
    return float(DataStructs.TanimotoSimilarity(a, b))


def max_similarity(fp, fps: Sequence):
    """Largest Tanimoto similarity between ``fp`` and ``fps``; 0.0 when ``fps`` is empty."""
    if not len(fps):
        return 0.0
    return float(max(DataStructs.BulkTanimotoSimilarity(fp, list(fps))))


def internal_diversity(fps: Sequence):
    """Mean pairwise Tanimoto *distance* (1 - similarity); None for fewer than two molecules."""
    count = len(fps)
    if count < 2:
        return None
    total = 0.0
    for index in range(1, count):
        total += sum(1.0 - s for s in DataStructs.BulkTanimotoSimilarity(fps[index], list(fps[:index])))
    return total / (count * (count - 1) / 2)


def check_direction(direction):
    if direction not in DIRECTIONS:
        raise ValueError("direction must be 'minimize' or 'maximize'")
    return direction


def goodness(score, direction):
    """Map a score to a value where larger is always better, whatever the direction."""
    check_direction(direction)
    return -float(score) if direction == "minimize" else float(score)


def improvement(new_score, baseline_score, direction):
    """Signed improvement of ``new_score`` over ``baseline_score``; positive means better."""
    return goodness(new_score, direction) - goodness(baseline_score, direction)


def rank_normalize(values: Sequence[float]):
    """Rank-normalize larger-is-better values to [0, 1] with average ranks for ties.

    The best value maps to 1 and the worst to 0. A single value maps to 1.0. Rank-based
    scaling keeps one outlier prediction from compressing every other candidate's score.
    """
    count = len(values)
    if count == 0:
        return []
    if count == 1:
        return [1.0]
    order = sorted(range(count), key=lambda i: values[i])
    ranks = [0.0] * count
    position = 0
    while position < count:
        end = position
        while end + 1 < count and values[order[end + 1]] == values[order[position]]:
            end += 1
        average = (position + end) / 2.0
        for k in range(position, end + 1):
            ranks[order[k]] = average
        position = end + 1
    return [r / (count - 1) for r in ranks]


def require_finite(value, name):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    return float(value)
