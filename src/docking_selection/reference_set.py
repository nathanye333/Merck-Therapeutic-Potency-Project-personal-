"""A set of known molecules used to judge novelty.

Novelty here means what the README declares: exact standardized-SMILES membership in the
supplied reference, plus a graded fingerprint measure (1 - nearest-neighbor Tanimoto). It is
never a claim of novelty against the wider chemical literature.

(This file is not called ``reference.py`` because the repository's .gitignore ignores that name.)
"""
from __future__ import annotations

import hashlib
from typing import Iterable

import numpy as np
from rdkit import Chem, DataStructs

from .fingerprints import Fingerprinter


class ReferenceSet:
    """Canonical SMILES plus fingerprints, with nearest-neighbor and novelty queries."""

    def __init__(self, smiles: Iterable[str] = (), *, fingerprinter: Fingerprinter | None = None,
                 label: str = "reference"):
        self.fingerprinter = fingerprinter or Fingerprinter()
        self.label = label
        self._members: set[str] = set()
        self._ordered: list[str] = []
        self._fps: list = []
        self.skipped_invalid = 0
        self._digest: str | None = None
        self.extend(smiles)

    def extend(self, smiles: Iterable[str]) -> int:
        """Add molecules (invalid ones are counted and skipped); return how many were new."""
        added = 0
        for item in smiles:
            try:
                mol = self.fingerprinter.mol(item)  # parsed once: canonical form and fingerprint share it
            except ValueError:
                self.skipped_invalid += 1
                continue
            canonical = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
            if canonical in self._members:
                continue
            self._members.add(canonical)
            self._ordered.append(canonical)
            self._fps.append(self.fingerprinter.fingerprint_mol(mol))
            added += 1
        if added:
            self._digest = None
        return added

    def __len__(self):
        return len(self._ordered)

    def __contains__(self, smiles):
        try:
            return self.fingerprinter.canonical(smiles) in self._members
        except ValueError:
            return False

    def nearest(self, smiles):
        """Return ``(similarity, reference_smiles)`` of the closest member; ``(0.0, None)`` if empty."""
        if not self._fps:
            return 0.0, None
        sims = np.asarray(DataStructs.BulkTanimotoSimilarity(self.fingerprinter.fingerprint(smiles), self._fps))
        index = int(sims.argmax())
        return float(sims[index]), self._ordered[index]

    def max_similarity(self, smiles):
        return self.nearest(smiles)[0]

    def novelty(self, smiles):
        """Graded novelty in [0, 1]: 1 minus the nearest-neighbor Tanimoto similarity."""
        return min(1.0, max(0.0, 1.0 - self.max_similarity(smiles)))

    def is_novel(self, smiles, max_similarity: float | None = None):
        """True when the molecule is not an exact member (and, optionally, not too similar to one)."""
        if smiles in self:
            return False
        return max_similarity is None or self.max_similarity(smiles) < max_similarity

    @property
    def digest(self):
        """SHA-256 over the sorted canonical members; stable across insertion order."""
        if self._digest is None:
            self._digest = hashlib.sha256("\n".join(sorted(self._members)).encode()).hexdigest()
        return self._digest

    def signature(self):
        return {"label": self.label, "size": len(self), "sha256": self.digest,
                "fingerprint": self.fingerprinter.signature(), "skipped_invalid": self.skipped_invalid}
