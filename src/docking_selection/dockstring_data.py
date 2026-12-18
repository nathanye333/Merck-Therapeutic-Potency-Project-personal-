"""The DOCKSTRING dataset as a source of seeds, score thresholds, and calibration data.

The dataset (260,148 molecules, Vina scores for 58 targets) is the project's only source of
*known* F2 docking scores. This module parses it directly instead of calling
``dockstring.dataset.load_dataset``, which downloads silently and builds nested dicts for all
58 targets. Only the one requested target column is kept, and nothing is ever downloaded
unless ``download_dataset(confirm=True)`` is called on purpose.

Honest limits, repeated in every signature and report this module produces:

* Dataset scores were produced with dockstring's defaults (``seed=974528263``, ``pH=7.4``)
  and older RDKit/OpenBabel. This project docks with its own seed and newer libraries, so a
  local score will not reproduce the dataset score exactly. Dataset scores are an approximate
  reference on the same kcal/mol scale, never ground truth for a local result.
* Scores are Vina docking scores (computational proxies), never experimental potency.
  Direction is *minimize*: more negative is better.
* The file's InChIKey column is *not* RDKit's default (standard) key. DOCKSTRING's own tutorial data
  (``tutorials/data/ABL1_sample.tar.xz``, 1000 real dataset keys) carries the non-standard flag ``N``
  on every key (``...-UHFFFAOYNA-N``), and RDKit's ``-FixedH`` key reproduces about 98% of them from
  the molecules' structures (979 of 1000, with the molecules rebuilt from their docked poses, so
  stereo-rich ones can differ) where the standard key reproduces none, because it carries ``S``.
  Identity matching therefore accepts either variant (see ``DockstringDataset.lookup``); it is not
  an exact reproduction of the generator that wrote the file, and ``key_agreement`` measures how
  well it works on the actual file.

``dockstring`` itself is imported lazily and only to locate or describe the dataset, so this
module imports on any platform.
"""
from __future__ import annotations

import csv
import hashlib
import importlib
import json
import math
import numbers
import os
import random
import re
import shutil
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

import numpy as np
from rdkit import Chem, DataStructs, rdBase
from rdkit.Chem import Descriptors

from .fingerprints import Fingerprinter, max_similarity, require_finite
from .reference_set import ReferenceSet

# Fallback only; the installed library's own constant is preferred (see ``_dataset_url``).
DATASET_URL = "https://figshare.com/ndownloader/files/35948138"

DATASET_UNITS = "kcal/mol"
DATASET_DIRECTION = "minimize"
DATASET_GENERATED_WITH = "dockstring default seed 974528263, pH 7.4; older RDKit/OpenBabel"
DEFAULT_PERCENTILE_FRACTIONS = (0.001, 0.01, 0.05, 0.10, 0.25, 0.5)

_CONNECTIVITY_LENGTH = 14  # first InChIKey block: formula + connectivity + H layout, no stereo/charge
_FLAG_INDEX = 23           # "S" = standard InChI, "N" = non-standard (the DOCKSTRING file's keys carry "N")
# 14-char block, "-", 8-char layer hash, flag, version "A", "-", protonation character
_KEY_PATTERN = re.compile(r"[A-Z]{14}-[A-Z]{8}[SN]A-[A-Z]")
_FIXEDH_OPTIONS = "-FixedH"
_WITHIN_TOLERANCE = 1e-9   # so that a deviation of exactly 0.5 counts as "within 0.5" despite float noise


class DatasetUnavailable(RuntimeError):
    """The dataset file, the dockstring library, or the requested target column is missing or unusable.

    "Unusable" covers a file that exists but cannot be parsed as a tab-separated DOCKSTRING table
    (not UTF-8, an oversized field, ...), so callers need only one exception type for "no dataset".
    """


def _install_hint():
    return "install DOCKSTRING (pip install dockstring==0.3.4 openbabel-wheel) or pass the dataset path explicitly"


def _dataset_url():
    """The library's own URL when importable (it is the one the maintainers keep current), else the constant."""
    try:
        url = getattr(importlib.import_module("dockstring.dataset"), "DATASET_URL", DATASET_URL)
    except ImportError:
        return DATASET_URL
    # Only ever fetch over https, whatever a library constant says.
    return url if isinstance(url, str) and url.startswith("https://") else DATASET_URL


def default_dataset_path() -> Path:
    """Where DOCKSTRING expects the dataset (``dockstring.utils.get_dataset_path()``).

    The file is not shipped with the package. Raises ``DatasetUnavailable`` when dockstring is
    not importable, because the location is then unknown; pass an explicit path instead.
    """
    try:
        utils = importlib.import_module("dockstring.utils")
    except ImportError as exc:
        raise DatasetUnavailable(f"dockstring is not importable, so the default dataset location is unknown; "
                                 f"{_install_hint()}") from exc
    return Path(utils.get_dataset_path())


def _read_header(line):
    return [name.strip() for name in line.rstrip("\r\n").split("\t")]


def download_dataset(path: Path | None = None, *, confirm: bool = False) -> Path:
    """Download the dataset from figshare to ``path`` (default: ``default_dataset_path()``).

    Explicit opt-in only (``confirm=True``); nothing in this package calls it implicitly. The
    file is written to a temporary neighbour, checked for a DOCKSTRING-style header (so an HTML
    error page is never saved as the dataset), and then moved into place atomically.
    """
    if confirm is not True:
        raise ValueError("Downloading the DOCKSTRING dataset requires confirm=True")
    target = Path(path) if path is not None else default_dataset_path()
    url = _dataset_url()
    target.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".part")
    try:
        with os.fdopen(descriptor, "wb") as out, urllib.request.urlopen(url, timeout=60) as response:
            shutil.copyfileobj(response, out)
        with open(temporary, "r", encoding="utf-8-sig", newline="") as check:
            names = [name.lower() for name in _read_header(check.readline())]
        if "smiles" not in names or "inchikey" not in names:
            raise DatasetUnavailable("downloaded file does not look like the DOCKSTRING dataset (unexpected header)")
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target


@dataclass(frozen=True, slots=True)
class DatasetEntry:
    """One dataset molecule: its InChIKey, the file's own SMILES, and its docking score."""
    inchikey: str
    smiles: str
    score: float

    def to_dict(self):
        return {"inchikey": self.inchikey, "smiles": self.smiles, "score": float(self.score)}


@dataclass(frozen=True, slots=True)
class DatasetHit:
    """A ``lookup`` result. ``match`` says how trustworthy the identification is.

    ``exact``: the file's InChIKey equals the query's key in either convention (RDKit's standard
    key or its ``-FixedH`` key, ignoring only the standard/non-standard flag character).
    ``connectivity``: only the first block agrees, i.e. the same constitution but a different
    stereo/charge/isotope layer, so the score belongs to a close relative rather than to the
    queried molecule.
    """
    inchikey: str
    smiles: str
    score: float
    match: str

    def to_dict(self):
        return {"inchikey": self.inchikey, "smiles": self.smiles, "score": float(self.score), "match": self.match}


def _check_count(value, name, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"{name} must be an integer >= {minimum}")
    return value


def _check_fraction(value, name):
    if isinstance(value, bool) or not isinstance(value, numbers.Real) or not math.isfinite(value) \
            or not 0.0 < value <= 1.0:
        raise ValueError(f"{name} must be a number in (0, 1]")
    return float(value)


def _parse(smiles):
    """RDKit molecule or None; never raises and never logs for bad input."""
    if not isinstance(smiles, str) or not smiles.strip():
        return None
    with rdBase.BlockLogs():
        mol = Chem.MolFromSmiles(smiles)
    if mol is None or not mol.GetNumHeavyAtoms():
        return None
    return mol


def _inchikey_of(smiles):
    """RDKit's default (standard, ``S``-flag) InChIKey of ``smiles``, or None."""
    variants = _inchikey_variants(smiles)
    return variants[0] if variants else None


def _inchikey_variants(smiles):
    """``(standard_key, fixedh_key_or_None)`` for ``smiles``, or None when it cannot be parsed.

    The two differ in more than the flag character whenever InChI finds mobile hydrogens (carboxylic
    acids, amides, NH-heterocycles: about half of drug-like molecules): the ``-FixedH`` key then
    hashes an extra ``/f`` layer, so its second block shares nothing with the standard one, and
    for a stereocentre in such a molecule the stereo hash changes as well. Without mobile hydrogens
    or stereo they are identical except for ``S`` versus ``N`` (``...-UHFFFAOYSA-N`` and
    ``...-UHFFFAOYNA-N``). The first block is the same in both.
    """
    mol = _parse(smiles)
    if mol is None:
        return None
    with rdBase.BlockLogs():
        standard = Chem.MolToInchiKey(mol)
        if not standard:
            return None
        fixed = Chem.MolToInchiKey(mol, options=_FIXEDH_OPTIONS)
    return standard, fixed or None


def _flag_masked(key):
    """``key`` with the standard/non-standard flag character blanked, so ``S`` and ``N`` keys compare equal.

    The result for a well-formed key (``_KEY_PATTERN``, upper case) is the key minus its flag character,
    which always starts with a letter. Anything else (a corrupt or foreign key) is returned prefixed
    with ``"!"``: it can then match only an identical corrupt key and can never collide with a
    well-formed key's masked form, whatever characters the corrupt key contains.
    """
    if _KEY_PATTERN.fullmatch(key):
        return key[:_FLAG_INDEX] + key[_FLAG_INDEX + 1:]
    return "!" + key


def _parse_score(raw):
    """Finite float, or None for a blank, NaN, infinite, or unparseable cell."""
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _locate_columns(header, target):
    names = [name.strip() for name in header]
    lowered = [name.lower() for name in names]
    # Header names win; positions 0 and 1 are the documented layout and the fallback.
    key_index = lowered.index("inchikey") if "inchikey" in lowered else 0
    smiles_index = lowered.index("smiles") if "smiles" in lowered else 1
    if len(names) < 3 or key_index == smiles_index:
        raise DatasetUnavailable("DOCKSTRING dataset header must have an InChIKey column, a SMILES column, "
                                 "and at least one target column")
    if target not in names:
        raise DatasetUnavailable(f"target column {target!r} not found in the dataset header "
                                 f"({len(names) - 2} target columns present)")
    target_index = names.index(target)
    if target_index in (key_index, smiles_index):
        raise DatasetUnavailable(f"target {target!r} collides with an identifier column")
    return key_index, smiles_index, target_index


class DockstringDataset:
    """Scores of one target from the DOCKSTRING dataset, with identity lookup and score statistics.

    Normally built with ``DockstringDataset.load``. Entries keep file order; every statistic
    treats lower scores as better (``direction == "minimize"``), which is a property of the
    dataset, not a choice.
    """

    def __init__(self, entries: Sequence[DatasetEntry], *, target: str, path: Path, skipped: int = 0,
                 max_rows: int | None = None):
        self._entries = tuple(entries)
        if not self._entries:
            raise ValueError("A dataset must contain at least one entry")
        self.target = target
        self.path = Path(path)
        self.skipped = skipped
        self.max_rows = max_rows
        self._sorted_scores = np.sort(np.array([e.score for e in self._entries], dtype=float))
        self._best_first: list[int] | None = None
        self._exact: dict[str, int] | None = None
        self._connectivity: dict[str, int] | None = None
        self._sha256: str | None = None

    @classmethod
    def load(cls, path=None, target="F2", *, max_rows=None) -> DockstringDataset:
        """Stream the TSV and keep rows with a finite score for ``target``.

        Blank, NaN, infinite, and unparseable score cells (and rows lacking an InChIKey or SMILES)
        are skipped and counted in ``skipped``; entirely blank lines are ignored. Columns are found
        by header name (``inchikey``/``smiles`` case-insensitively, the target exactly) with
        positions 0 and 1 as the fallback for the first two. ``max_rows`` stops reading once that
        many scored entries are kept (for tests and smoke runs); ``skipped`` then counts only the
        rows examined. Raises ``DatasetUnavailable`` for a missing file, a missing target column,
        a target with no usable scores, or a file that cannot be parsed at all (``csv.Error``, e.g. a
        field over the csv module's size limit, or bytes that are not UTF-8), so a corrupt download
        is a one-line error rather than a traceback.
        """
        if not isinstance(target, str) or not target.strip():
            raise ValueError("target must be a non-empty string")
        if max_rows is not None:
            _check_count(max_rows, "max_rows", 1)
        source = Path(path) if path is not None else default_dataset_path()
        if not source.is_file():
            raise DatasetUnavailable(f"DOCKSTRING dataset file not found: {source}")
        entries: list[DatasetEntry] = []
        skipped = 0
        reader = None
        try:
            with source.open("r", encoding="utf-8-sig", newline="") as handle:
                # QUOTE_NONE: SMILES never contain quotes, and a stray quote must not swallow later rows.
                reader = csv.reader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)
                header = next(reader, None)
                if header is None:
                    raise DatasetUnavailable(f"DOCKSTRING dataset file is empty: {source}")
                key_index, smiles_index, target_index = _locate_columns(header, target)

                def cell(row, index):
                    return row[index].strip() if index < len(row) else ""

                for row in reader:
                    if not row:
                        continue
                    key, smiles, score = (cell(row, key_index), cell(row, smiles_index),
                                          _parse_score(cell(row, target_index)))
                    if not key or not smiles or score is None:
                        skipped += 1
                        continue
                    entries.append(DatasetEntry(key, smiles, score))
                    if max_rows is not None and len(entries) >= max_rows:
                        break
        except csv.Error as exc:
            line = f" near line {reader.line_num}" if reader is not None else ""
            raise DatasetUnavailable(f"DOCKSTRING dataset file is malformed ({exc}){line}: {source}") from exc
        except UnicodeDecodeError as exc:  # a ValueError, but with no hint of which file or why
            raise DatasetUnavailable(f"DOCKSTRING dataset file is not valid UTF-8 text ({exc.reason} at byte "
                                     f"{exc.start}): {source}") from exc
        if not entries:
            raise DatasetUnavailable(f"no usable {target} scores in {source}")
        return cls(entries, target=target, path=source, skipped=skipped, max_rows=max_rows)

    def __len__(self):
        return len(self._entries)

    @property
    def entries(self) -> tuple[DatasetEntry, ...]:
        return self._entries

    @property
    def file_sha256(self) -> str:
        """SHA-256 of the whole source file (computed on first use, then cached)."""
        if self._sha256 is None:
            digest = hashlib.sha256()
            with self.path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(chunk)
            self._sha256 = digest.hexdigest()
        return self._sha256

    def signature(self) -> dict:
        """Identity of the data behind any seed, threshold, or comparison derived from it."""
        return {"backend": "dockstring_dataset_tsv", "target": self.target, "rows": len(self),
                "skipped": self.skipped, "max_rows": self.max_rows, "file_sha256": self.file_sha256,
                "units": DATASET_UNITS, "direction": DATASET_DIRECTION, "generated_with": DATASET_GENERATED_WITH}

    # --- ordering and score statistics -----------------------------------------------------

    def iter_best(self):
        """Entries best score first (ties by InChIKey, then file order). Cheap to stop early."""
        if self._best_first is None:
            entries = self._entries
            self._best_first = sorted(range(len(entries)), key=lambda i: (entries[i].score, entries[i].inchikey))
        for index in self._best_first:
            yield self._entries[index]

    def top_fraction(self, score) -> float:
        """Fraction of dataset molecules scoring as well as or better than ``score`` (``<=``).

        A value in (0, 1]; small means elite. A score better than every dataset molecule is
        reported as ``1/len(dataset)``, the resolution of the dataset, rather than 0.
        """
        score = require_finite(score, "score")
        count = int(np.searchsorted(self._sorted_scores, score, side="right"))
        return max(count, 1) / len(self)

    def threshold_for_top_fraction(self, fraction) -> float:
        """The k-th best score, ``k = ceil(fraction * n)``: at least ``fraction`` of the dataset scores ``<=`` it.

        An actual dataset score, not an interpolation, so ``top_fraction(threshold) >= fraction``
        always holds and the value is exactly reproducible. This is numpy's ``inverted_cdf``
        quantile except at float-noise boundaries, where it deliberately differs: ``fraction * n`` is
        rounded to 9 places before the ceiling, so 0.07 of 100 molecules is the 7th best score
        (``0.07 * 100`` is 7.000000000000001 in binary floating point, which would ask for the 8th,
        and numpy returns the 8th). The decimal fraction the caller wrote decides how many molecules
        count as "top", not its binary approximation.
        """
        fraction = _check_fraction(fraction, "fraction")
        n = len(self)
        k = min(n, max(1, math.ceil(round(fraction * n, 9))))
        return float(self._sorted_scores[k - 1])

    def percentiles(self, fractions: Sequence[float] = DEFAULT_PERCENTILE_FRACTIONS) -> dict:
        """``{"0.01": score, ...}``: the score at each top fraction, keyed by the fraction's text."""
        return {format(float(f), "g"): self.threshold_for_top_fraction(f) for f in fractions}

    def top(self, n, *, accept: Callable[[str], bool] | None = None) -> list[DatasetEntry]:
        """The ``n`` best entries, optionally only those whose SMILES ``accept`` approves.

        ``accept`` is applied lazily, best first, so only as much of the dataset as needed is scanned.
        """
        n = _check_count(n, "n")
        found: list[DatasetEntry] = []
        if n == 0:
            return found
        for entry in self.iter_best():
            if accept is not None and not accept(entry.smiles):
                continue
            found.append(entry)
            if len(found) == n:
                break
        return found

    def reference_set(self, fingerprinter: Fingerprinter | None = None, *, top_n=None, label=None) -> ReferenceSet:
        """Known molecules for novelty queries: all of them, or only the ``top_n`` best.

        **Cost.** Each molecule is parsed, canonicalized, and fingerprinted. Measured on one Windows
        machine (Python 3.13, RDKit 2026.03): 0.25 ms per molecule on a 40,000-row synthetic file with 19
        heavy atoms on average, 0.43 ms on one with 31, and 0.62 ms on the 1000 real dataset molecules in
        DOCKSTRING's tutorial sample (25 on average), because cost grows with size and real molecules are
        harder than synthetic ones. Extrapolated to all 260,148 molecules that is about 65 to 165 seconds,
        so plan on 1 to 3 minutes. That is an estimate: the full file was not available to time, and
        other hardware can be slower. ``top_n`` bounds the cost.
        """
        if top_n is not None:
            _check_count(top_n, "top_n", 1)
        entries = self._entries if top_n is None else self.top(top_n)
        return ReferenceSet((e.smiles for e in entries), fingerprinter=fingerprinter,
                            label=label or f"dockstring_{self.target}")

    def neighbor_index(self, fingerprinter: Fingerprinter | None = None, *, top_n=None) -> NeighborIndex:
        """Fingerprint dataset molecules for "similar molecules" queries (see ``NeighborIndex.query``).

        All entries, or only the ``top_n`` best-scoring ones (a better-scoring neighbor is the more
        useful inspiration, and it bounds the cost). Measured on the 31-heavy-atom synthetic file
        described in ``reference_set``: 0.4 ms per molecule to build (the same work as ``reference_set``
        plus a sort and a dict) and about 800 bytes per molecule of memory; a query costs about 0.4
        to 0.55 microseconds per indexed molecule (one bulk Tanimoto comparison), i.e. 15 to 22 ms at
        40,000 molecules. Extrapolated to all 260,148 molecules: roughly 1.5 to 3 minutes, 200 MB and
        0.1 to 0.15 s per query (estimates, not measured at that size). The scores returned are the
        dataset's: approximate, from a different seed and an older toolchain than this project's docking.
        """
        if top_n is not None:
            _check_count(top_n, "top_n", 1)
        entries = self._entries if top_n is None else self.top(top_n)
        return NeighborIndex(entries, fingerprinter, target=self.target, top_n=top_n)

    # --- identity -------------------------------------------------------------------------

    def _indexes(self):
        """Key indexes, built once. Duplicated keys keep the best score (then InChIKey, then file order).

        The exact index is keyed on the flag-masked key, so an ``S`` key and an ``N`` key that agree
        everywhere else are one entry (the same molecule, written under two conventions).
        """
        if self._exact is None:
            exact: dict[str, int] = {}
            connectivity: dict[str, int] = {}
            entries = self._entries
            for index, entry in enumerate(entries):
                key = entry.inchikey.upper()
                for table, name in ((exact, _flag_masked(key)), (connectivity, key[:_CONNECTIVITY_LENGTH])):
                    held = table.get(name)
                    if held is None or (entry.score, entry.inchikey) < (entries[held].score, entries[held].inchikey):
                        table[name] = index
            self._exact, self._connectivity = exact, connectivity
        return self._exact, self._connectivity

    def lookup(self, smiles) -> DatasetHit | None:
        """Find a molecule by RDKit InChIKey: an exact full-key match, else a connectivity-only match.

        Dataset SMILES are non-canonical and often lack stereochemistry, so SMILES strings cannot be
        compared directly. ``None`` when nothing matches or ``smiles`` cannot be parsed. Callers that
        need the *same* molecule must check ``hit.match == "exact"``.

        **Which key is compared.** The real file's keys carry the non-standard flag (``N``), so RDKit's
        default key (``S``) never equals them. Two query keys are therefore computed, RDKit's default
        and its ``-FixedH`` key, and an entry is an exact match when its key equals either one, or
        equals either one after blanking the standard/non-standard flag character. Everything the
        old rule matched is still matched (it is the standard key, flag included); a file keyed
        with ``-FixedH`` keys now matches too, and so does a file keyed with standard keys. When
        both variants hit different entries the better score wins (ties by InChIKey).

        **What can still degrade to "connectivity".** The match is only as good as RDKit's ability to
        reproduce the key generator that wrote the file. ``-FixedH`` hashes an extra mobile-hydrogen
        layer, and for a stereo molecule with mobile hydrogens it changes the stereo hash too, so a
        file written by a different InChI configuration can leave such molecules on the first block
        only. A stereoisomer of a file entry, or a stereo query against a stereo-free entry, is
        always "connectivity" (correctly: it is a different molecule). Run ``key_agreement`` on the
        real file to see which situation applies.
        """
        variants = _inchikey_variants(smiles)
        if variants is None:
            return None
        exact, connectivity = self._indexes()
        entries = self._entries
        probes = dict.fromkeys(_flag_masked(key) for key in variants if key)
        found = [exact[probe] for probe in probes if probe in exact]
        match = "exact"
        if not found:
            blocks = dict.fromkeys(key[:_CONNECTIVITY_LENGTH] for key in variants if key)
            found = [connectivity[block] for block in blocks if block in connectivity]
            match = "connectivity"
        if not found:
            return None
        entry = entries[min(found, key=lambda i: (entries[i].score, entries[i].inchikey, i))]
        return DatasetHit(entry.inchikey, entry.smiles, entry.score, match)

    def key_agreement(self, sample=200, rng_seed=0) -> dict:
        """Check the assumption behind ``lookup``: the file's InChIKey is RDKit's InChIKey of its SMILES.

        Recomputes both key variants (see ``lookup``) for a seeded random sample of rows. A row is an
        exact match under the same tolerant rule ``lookup`` uses, so the counts say what ``lookup`` will
        do on this file. ``exact_fraction`` is ``exact_matches / (sampled - unparseable)`` and is None
        when nothing could be parsed. A low value means identity lookups against this file are
        unreliable (a key generator RDKit does not reproduce, or a differently standardized file).

        ``key_flavor`` names the convention the exact matches support: ``"standard"`` (RDKit's default
        key, up to the flag character), ``"fixedh"`` (the ``-FixedH`` key, which is what the real
        DOCKSTRING file uses), ``"mixed"`` (both occur), or ``"none"`` (nothing matched exactly). A row
        whose two variants coincide (no mobile hydrogens, no stereo) cannot tell them apart, so its own
        flag decides: ``N`` counts for ``"fixedh"``, ``S`` for ``"standard"``.
        """
        sample = _check_count(sample, "sample")
        if type(rng_seed) is not int:
            raise ValueError("rng_seed must be an integer")
        rng = random.Random(rng_seed)
        indices = sorted(rng.sample(range(len(self)), min(sample, len(self))))
        unparseable = exact = connectivity_only = mismatches = 0
        flavors: set[str] = set()
        for index in indices:
            entry = self._entries[index]
            variants = _inchikey_variants(entry.smiles)
            if variants is None:
                unparseable += 1
                continue
            standard, fixed = variants
            file_key = entry.inchikey.upper()
            masked = _flag_masked(file_key)
            standard_hit = masked == _flag_masked(standard)
            fixed_hit = fixed is not None and masked == _flag_masked(fixed)
            if standard_hit or fixed_hit:
                exact += 1
                if standard_hit != fixed_hit:
                    flavors.add("standard" if standard_hit else "fixedh")
                else:  # the variants coincide for this molecule; only the file's own flag can say which it is
                    flavors.add("fixedh" if file_key[_FLAG_INDEX] == "N" else "standard")
            elif file_key[:_CONNECTIVITY_LENGTH] == standard[:_CONNECTIVITY_LENGTH]:
                connectivity_only += 1
            else:
                mismatches += 1
        parsed = len(indices) - unparseable
        key_flavor = "none" if not flavors else "mixed" if len(flavors) > 1 else next(iter(flavors))
        return {"sampled": len(indices), "unparseable": unparseable, "exact_matches": exact,
                "connectivity_only_matches": connectivity_only, "mismatches": mismatches,
                "exact_fraction": exact / parsed if parsed else None, "key_flavor": key_flavor}


class NeighborIndex:
    """Dataset molecules with fingerprints, for "similar molecules, and what they scored" queries.

    This is what lets a Proposer see known neighbors "for inspiration": ``query`` returns records in
    the Designer's ``Neighbor`` shape (``smiles``, ``dock``, ``source``, ``tanimoto``). ``dock`` is the
    *dataset* score for the neighbor, produced with DOCKSTRING's default seed and an older toolchain,
    so it is an approximate reference on the same kcal/mol scale, not a local docking result.

    Molecules are keyed by canonical isomeric SMILES: two dataset rows that canonicalize alike are one
    molecule (the better score is kept, counted in ``duplicates``), and rows RDKit cannot parse are
    skipped and counted in ``skipped_invalid``. Rows are held best score first (ties by SMILES) so that
    a stable sort by similarity yields the documented order without a second pass.
    """

    def __init__(self, entries: Sequence[DatasetEntry], fingerprinter: Fingerprinter | None = None, *,
                 target: str, top_n: int | None = None):
        self.fingerprinter = fingerprinter or Fingerprinter()
        self.target = target
        self.top_n = top_n
        self.source = f"dockstring_dataset_{target}"
        self.skipped_invalid = 0
        self.duplicates = 0
        held: dict[str, int] = {}
        scores: list[float] = []
        smiles: list[str] = []
        fps: list = []
        for entry in entries:
            try:
                mol = self.fingerprinter.mol(entry.smiles)
            except ValueError:
                self.skipped_invalid += 1
                continue
            canonical = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
            position = held.get(canonical)
            if position is not None:  # same molecule, same fingerprint: keep only the better score
                self.duplicates += 1
                scores[position] = min(scores[position], entry.score)
                continue
            held[canonical] = len(smiles)
            smiles.append(canonical)
            scores.append(float(entry.score))
            fps.append(self.fingerprinter.fingerprint_mol(mol))
        order = sorted(range(len(smiles)), key=lambda i: (scores[i], smiles[i]))
        self._smiles = [smiles[i] for i in order]
        self._scores = np.array([scores[i] for i in order], dtype=float)
        self._fps = [fps[i] for i in order]
        self._position = {text: index for index, text in enumerate(self._smiles)}

    def __len__(self):
        return len(self._smiles)

    def query(self, smiles, k=5, *, min_similarity=0.0, exclude_exact=True) -> list[dict]:
        """The ``k`` indexed molecules most similar to ``smiles`` (Morgan Tanimoto), as ``Neighbor`` dicts.

        Each dict has exactly ``smiles`` (canonical isomeric SMILES of the neighbor), ``dock`` (its
        dataset score, float), ``source`` (``dockstring_dataset_<target>``) and ``tanimoto`` (float).
        Order: highest similarity first, then better (lower) score, then SMILES, so the result is
        deterministic. ``min_similarity`` is inclusive and may leave fewer than ``k`` (or none).
        ``exclude_exact`` (default True) drops the entry whose canonical SMILES is the query's own, so
        a molecule is never offered as its own inspiration. Raises ``ValueError`` for a ``k`` that is
        not an integer >= 1, a ``min_similarity`` outside [0, 1], a non-bool ``exclude_exact``, or a
        ``smiles`` RDKit cannot parse.
        """
        k = _check_count(k, "k", 1)
        if isinstance(min_similarity, bool) or not isinstance(min_similarity, numbers.Real) \
                or not math.isfinite(min_similarity) or not 0.0 <= min_similarity <= 1.0:
            raise ValueError("min_similarity must be a number in [0, 1]")
        if type(exclude_exact) is not bool:
            raise ValueError("exclude_exact must be a boolean")
        try:
            mol = self.fingerprinter.mol(smiles)
        except ValueError as exc:
            raise ValueError("query is not a parseable SMILES") from exc
        if not self._fps:
            return []
        similarities = np.asarray(DataStructs.BulkTanimotoSimilarity(self.fingerprinter.fingerprint_mol(mol),
                                                                     self._fps), dtype=float)
        eligible = similarities >= min_similarity
        if exclude_exact:
            own = self._position.get(Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True))
            if own is not None:
                eligible[own] = False
        candidates = np.flatnonzero(eligible)
        if len(candidates) > k:  # cheap cut first: keep everything at or above the k-th largest similarity (ties too)
            values = similarities[candidates]
            candidates = candidates[values >= np.partition(values, len(values) - k)[len(values) - k]]
        # Rows are already best-score-first, so a stable sort on similarity alone settles every tie.
        chosen = candidates[np.argsort(-similarities[candidates], kind="stable")[:k]]
        return [{"smiles": self._smiles[i], "dock": float(self._scores[i]), "source": self.source,
                 "tanimoto": float(similarities[i])} for i in chosen]

    def signature(self) -> dict:
        """Identity of the index, for provenance next to anything built from its neighbors."""
        return {"source": self.source, "size": len(self), "top_n": self.top_n, "duplicates": self.duplicates,
                "skipped_invalid": self.skipped_invalid, "fingerprint": self.fingerprinter.signature(),
                "units": DATASET_UNITS, "direction": DATASET_DIRECTION, "generated_with": DATASET_GENERATED_WITH}


def default_seed_filter(*, min_mw=200.0, max_mw=500.0, max_heavy_atoms=36, max_rotatable_bonds=8,
                        allowed_atomic_numbers=(6, 7, 8, 9, 15, 16, 17, 35, 53)) -> Callable[[str], bool]:
    """Predicate for molecules that make good seeds: drug-like and certain to dock.

    Defaults mirror the controller's chemistry limits and element set, so a seed is not rejected by
    the screening the molecules it inspires must pass. Requires a single fragment, no radicals,
    only allowed elements (hydrogen is never allowed: DOCKSTRING rejects explicit H atoms), and
    molecular weight, heavy-atom, and rotatable-bond limits. It does not require assigned
    stereochemistry, because most dataset SMILES lack it. Unparseable input is simply False.
    """
    for name, value in (("min_mw", min_mw), ("max_mw", max_mw)):
        if isinstance(value, bool) or not isinstance(value, numbers.Real) or not math.isfinite(value) or value < 0:
            raise ValueError(f"{name} must be a finite number >= 0")
    if min_mw > max_mw:
        raise ValueError("min_mw must not exceed max_mw")
    _check_count(max_heavy_atoms, "max_heavy_atoms")
    _check_count(max_rotatable_bonds, "max_rotatable_bonds")
    allowed = frozenset(allowed_atomic_numbers)
    if not allowed or any(type(z) is not int or z < 1 for z in allowed):
        raise ValueError("allowed_atomic_numbers must be a non-empty collection of atomic numbers")
    if 1 in allowed:
        raise ValueError("allowed_atomic_numbers must not include hydrogen")

    def accept(smiles) -> bool:
        mol = _parse(smiles)
        if mol is None or len(Chem.GetMolFrags(mol)) != 1 or Descriptors.NumRadicalElectrons(mol):
            return False
        if any(atom.GetAtomicNum() not in allowed for atom in mol.GetAtoms()):
            return False
        if mol.GetNumHeavyAtoms() > max_heavy_atoms or not min_mw <= Descriptors.MolWt(mol) <= max_mw:
            return False
        return Descriptors.NumRotatableBonds(mol) <= max_rotatable_bonds

    return accept


class _Pooled:
    """A pool molecule with its fingerprint and (lazily computed) scaffolds."""
    __slots__ = ("entry", "canonical", "fp", "_fingerprinter", "_generic", "_scaffold")

    def __init__(self, entry, canonical, fp, fingerprinter):
        self.entry, self.canonical, self.fp, self._fingerprinter = entry, canonical, fp, fingerprinter
        self._generic = self._scaffold = None

    @property
    def generic(self):
        if self._generic is None:
            self._generic = self._fingerprinter.scaffold(self.canonical, generic=True)
        return self._generic

    @property
    def scaffold(self):
        if self._scaffold is None:
            self._scaffold = self._fingerprinter.scaffold(self.canonical)
        return self._scaffold


def _build_pool(dataset, fingerprinter, accept, fraction, max_pool):
    """Best-scoring accepted molecules within the top ``fraction`` (at most ``max_pool``), best first."""
    threshold = dataset.threshold_for_top_fraction(fraction)
    pool, unparseable = [], 0
    for entry in dataset.iter_best():
        if entry.score > threshold or len(pool) >= max_pool:
            break
        if not accept(entry.smiles):
            continue
        try:
            mol = fingerprinter.mol(entry.smiles)
        except ValueError:  # a custom `accept` may approve what RDKit cannot read; it cannot be fingerprinted
            unparseable += 1
            continue
        canonical = Chem.MolToSmiles(mol, canonical=True, isomericSmiles=True)
        pool.append(_Pooled(entry, canonical, fingerprinter.fingerprint_mol(mol), fingerprinter))
    return pool, threshold, unparseable


def _memoized(predicate):
    """Cache a SMILES predicate: the elite and diverse pools scan the same best-scoring prefix twice."""
    cache: dict[str, bool] = {}

    def accept(smiles):
        if smiles not in cache:
            cache[smiles] = bool(predicate(smiles))
        return cache[smiles]

    return accept


def _seed_record(item, role, dataset):
    return {"smiles": item.canonical, "inchikey": item.entry.inchikey, "score": float(item.entry.score),
            "score_source": "dockstring_dataset", "top_fraction": dataset.top_fraction(item.entry.score),
            "scaffold": item.scaffold, "generic_scaffold": item.generic, "role": role}


def select_seed_portfolio(dataset, fingerprinter=None, *, n_elite=3, n_diverse=3, top_fraction=0.01,
                          diverse_fraction=0.10, accept=None, max_pool=2000, elite_max_similarity=0.60,
                          diverse_max_similarity=0.40) -> dict:
    """Pick handpicked-style seeds from the dataset: strong, mutually distinct elites plus diverse seeds.

    *Elite* seeds walk the best accepted molecules of the top ``top_fraction`` (best first) and
    keep one only if its Tanimoto similarity to every kept elite is ``<= elite_max_similarity``
    and its generic Bemis-Murcko scaffold is new (acyclic molecules have no scaffold and are never
    blocked by one). *Diverse* seeds come from the wider top ``diverse_fraction`` by greedy
    MaxMin: repeatedly take the molecule farthest from everything chosen so far, provided its
    nearest chosen neighbor is within ``diverse_max_similarity`` and its scaffold is new; ties go
    to the better score, then InChIKey. The result is deterministic. Thresholds are never relaxed:
    when fewer seeds satisfy them than requested, fewer are returned with an entry in ``warnings``.

    Seed scores are *dataset* scores (``score_source``), not local docking results.
    """
    n_elite = _check_count(n_elite, "n_elite")
    n_diverse = _check_count(n_diverse, "n_diverse")
    top_fraction = _check_fraction(top_fraction, "top_fraction")
    diverse_fraction = _check_fraction(diverse_fraction, "diverse_fraction")
    elite_max_similarity = _check_fraction(elite_max_similarity, "elite_max_similarity")
    diverse_max_similarity = _check_fraction(diverse_max_similarity, "diverse_max_similarity")
    max_pool = _check_count(max_pool, "max_pool", 1)
    fingerprinter = fingerprinter or Fingerprinter()
    predicate = _memoized(accept if accept is not None else default_seed_filter())
    warnings: list[str] = []

    elite_pool, elite_threshold, bad_elite = _build_pool(dataset, fingerprinter, predicate, top_fraction, max_pool)
    diverse_pool, diverse_threshold, bad_diverse = _build_pool(dataset, fingerprinter, predicate, diverse_fraction,
                                                               max_pool)

    elites: list[_Pooled] = []
    used_scaffolds: set[str] = set()
    chosen_canonical: set[str] = set()  # never pick one molecule twice, even if the similarity cap is 1.0
    for item in elite_pool:
        if len(elites) >= n_elite:
            break
        if item.canonical in chosen_canonical:
            continue
        if elites and max_similarity(item.fp, [e.fp for e in elites]) > elite_max_similarity:
            continue
        if item.generic and item.generic in used_scaffolds:
            continue
        elites.append(item)
        chosen_canonical.add(item.canonical)
        if item.generic:
            used_scaffolds.add(item.generic)

    candidates = [item for item in diverse_pool if item.canonical not in chosen_canonical]
    candidate_fps = [item.fp for item in candidates]
    chosen_fps = [e.fp for e in elites]
    # Highest similarity of each candidate to anything chosen so far; updated incrementally.
    nearest = np.array([max_similarity(fp, chosen_fps) for fp in candidate_fps], dtype=float)
    available = [True] * len(candidates)
    diverse: list[_Pooled] = []
    while len(diverse) < n_diverse:
        best = None
        for index, item in enumerate(candidates):
            if not available[index] or nearest[index] > diverse_max_similarity:
                continue
            if item.canonical in chosen_canonical or (item.generic and item.generic in used_scaffolds):
                continue
            # Candidates are in best-score order, so a strict "<" keeps the better-scoring one on ties.
            if best is None or round(float(nearest[index]), 12) < round(float(nearest[best]), 12):
                best = index
        if best is None:
            break
        picked = candidates[best]
        diverse.append(picked)
        available[best] = False
        chosen_canonical.add(picked.canonical)
        if picked.generic:
            used_scaffolds.add(picked.generic)
        nearest = np.maximum(nearest, np.asarray(DataStructs.BulkTanimotoSimilarity(picked.fp, candidate_fps),
                                                 dtype=float))

    for role, found, wanted, pool in (("elite", elites, n_elite, elite_pool), ("diverse", diverse, n_diverse,
                                                                              diverse_pool)):
        if len(found) < wanted:
            warnings.append(f"only {len(found)} of {wanted} requested {role} seeds satisfy the constraints "
                            f"({len(pool)} accepted molecules in the pool); thresholds were not relaxed")
    for role, count in (("elite", bad_elite), ("diverse", bad_diverse)):
        if count:
            warnings.append(f"{count} {role}-pool molecules approved by `accept` could not be parsed by RDKit "
                            f"and were skipped")

    return {
        "schema_version": 1,
        "target": dataset.target,
        "roles": {"elite": [_seed_record(item, "elite", dataset) for item in elites],
                  "diverse": [_seed_record(item, "diverse", dataset) for item in diverse]},
        "parameters": {"n_elite": n_elite, "n_diverse": n_diverse, "top_fraction": top_fraction,
                       "diverse_fraction": diverse_fraction, "max_pool": max_pool,
                       "elite_max_similarity": elite_max_similarity,
                       "diverse_max_similarity": diverse_max_similarity,
                       "accept": "default_seed_filter" if accept is None else "custom",
                       "fingerprint": fingerprinter.signature()},
        "pools": {"elite": {"score_threshold": elite_threshold, "size": len(elite_pool)},
                  "diverse": {"score_threshold": diverse_threshold, "size": len(diverse_pool)}},
        "dataset": dataset.signature(),
        "warnings": warnings,
    }


def _finite_floats(values, name):
    if isinstance(values, (str, bytes)):
        raise ValueError(f"{name} must be a sequence of numbers")
    try:
        items = list(values)
    except TypeError as exc:
        raise ValueError(f"{name} must be a sequence of numbers") from exc
    out = []
    for item in items:
        if isinstance(item, bool) or not isinstance(item, numbers.Real) or not math.isfinite(item):
            raise ValueError(f"{name} must contain only finite numbers")
        out.append(float(item))
    return out


def _average_ranks(values):
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    start = 0
    while start < len(order):
        end = start
        while end + 1 < len(order) and values[order[end + 1]] == values[order[start]]:
            end += 1
        for k in range(start, end + 1):
            ranks[order[k]] = (start + end) / 2.0
        start = end + 1
    return ranks


def _pearson(x, y):
    """Pearson correlation, or None when either series is constant (exactly)."""
    if max(x) == min(x) or max(y) == min(y):
        return None
    n = len(x)
    mx, my = math.fsum(x) / n, math.fsum(y) / n
    sxx = math.fsum((a - mx) ** 2 for a in x)
    syy = math.fsum((b - my) ** 2 for b in y)
    sxy = math.fsum((a - mx) * (b - my) for a, b in zip(x, y))
    return max(-1.0, min(1.0, sxy / math.sqrt(sxx * syy)))


def compare_scores(local: Sequence[float], reference: Sequence[float]) -> dict:
    """Agreement statistics between local scores and reference (dataset) scores of the same molecules.

    ``bias`` is mean(local - reference): negative means local scores are more favorable (lower)
    than the reference. ``r2`` is ``1 - SS_res / SS_tot`` with SS_tot taken around the reference
    mean, the definition used by dockstring's own ``tests/test_dataset_matching.py``; it can be
    negative. With fewer than 3 pairs, or a constant series, the correlations and ``r2`` are None
    (never NaN). ``within_*`` are fractions with ``|deviation| <=`` the bound (1e-9 slack for float noise).
    """
    a, b = _finite_floats(local, "local"), _finite_floats(reference, "reference")
    if len(a) != len(b):
        raise ValueError("local and reference must have the same length")
    n = len(a)
    result = {"n": n, "mae": None, "rmse": None, "bias": None, "max_abs_deviation": None, "pearson": None,
              "spearman": None, "r2": None, "within_0_5": None, "within_1_0": None}
    if n == 0:
        return result
    deviations = [x - y for x, y in zip(a, b)]
    absolute = [abs(d) for d in deviations]
    result.update(mae=math.fsum(absolute) / n,
                  rmse=math.sqrt(math.fsum(d * d for d in deviations) / n),
                  bias=math.fsum(deviations) / n,
                  max_abs_deviation=max(absolute),
                  within_0_5=sum(d <= 0.5 + _WITHIN_TOLERANCE for d in absolute) / n,
                  within_1_0=sum(d <= 1.0 + _WITHIN_TOLERANCE for d in absolute) / n)
    if n >= 3:
        result["pearson"] = _pearson(a, b)
        result["spearman"] = _pearson(_average_ranks(a), _average_ranks(b))
        if max(b) != min(b):
            mean_reference = math.fsum(b) / n
            total = math.fsum((y - mean_reference) ** 2 for y in b)
            result["r2"] = 1.0 - math.fsum(d * d for d in deviations) / total
    return result


def _interpret(n_requested, n_docked, n_failed, stats):
    if not n_docked:
        return ("No sampled dataset molecule could be docked on this machine, so nothing can be said about how "
                "closely local scores reproduce the dataset; check the docker setup and the failure list.")
    parts = [f"{n_docked} of {n_requested} sampled dataset molecules were docked locally ({n_failed} failed)."]
    mae = stats["mae"]
    label = "close" if mae <= 0.5 else "moderate" if mae <= 1.0 else "weak"
    parts.append(f"Mean absolute deviation from the dataset score is {mae:.2f} kcal/mol "
                 f"(bias {stats['bias']:+.2f}; negative means this machine scores molecules more favorably than "
                 f"the dataset), which is {label} agreement by a rule of thumb, not a statistical test.")
    if stats["spearman"] is None:
        parts.append("Too few docked molecules (or no variation) for a rank correlation.")
    else:
        parts.append(f"Rank correlation (Spearman) is {stats['spearman']:.2f}.")
    parts.append("The dataset was generated with seed 974528263, pH 7.4, and older RDKit/OpenBabel, so exact equality "
                 "is not expected; treat dataset scores as an approximate reference on the same kcal/mol scale.")
    return " ".join(parts)


def _json_safe_signature(value):
    """A JSON-round-tripped copy of an injected docker's signature (so reports never fail to serialize)."""
    try:
        return json.loads(json.dumps(value, allow_nan=False, sort_keys=True))
    except (TypeError, ValueError):
        return {"error": "signature_not_json_serializable"}


def verify_against_dataset(docker, dataset, *, n=20, rng_seed=0, workdir, accept=None, fingerprinter=None) -> dict:
    """Dock a deterministic sample of dataset molecules and compare with their dataset scores.

    ``docker`` is the same object the controller uses (``docker.dock(canonical_smiles, workdir)``
    returning ``{"measurement": {"score", ...}}``); it is injected so tests never need DOCKSTRING.
    The sample is the first ``n`` accepted entries of a seeded shuffle of the dataset (a uniform
    random subset of the accepted molecules, found without filtering the whole file). Each molecule
    is docked in its own subdirectory of ``workdir``. A docking exception (``Exception`` only) is
    recorded by type, counted, and not raised. A measurement must state its endpoint, units, and
    direction, and they must be the dataset's (``{target}_docking_score``, kcal/mol, minimize) with a
    finite score: one that omits any of the three, declares others, or has a bad score is recorded as
    ``IncompatibleMeasurement``, because a number whose meaning is unstated cannot be compared with a
    dataset score. A docker that declares a different ``target`` than the dataset raises ``ValueError``.
    """
    n = _check_count(n, "n", 1)
    if type(rng_seed) is not int:
        raise ValueError("rng_seed must be an integer")
    signature = getattr(docker, "signature", None)
    declared = signature.get("target") if isinstance(signature, dict) else None
    if declared is not None and declared != dataset.target:
        raise ValueError("Docker target does not match the dataset target")
    fingerprinter = fingerprinter or Fingerprinter()
    predicate = accept if accept is not None else default_seed_filter()
    workdir = Path(workdir)
    expected_endpoint = f"{dataset.target}_docking_score"

    order = list(range(len(dataset)))
    random.Random(rng_seed).shuffle(order)
    sample = []
    for index in order:
        entry = dataset.entries[index]
        if predicate(entry.smiles):
            sample.append(entry)
            if len(sample) == n:
                break

    pairs, failures = [], []
    for position, entry in enumerate(sample):
        try:
            canonical = fingerprinter.canonical(entry.smiles)
        except ValueError:
            failures.append({"smiles": entry.smiles, "error_type": "UnparseableSmiles"})
            continue
        folder = workdir / f"{position:04d}_{re.sub(r'[^A-Za-z0-9-]', '_', entry.inchikey)[:27]}"
        folder.mkdir(parents=True, exist_ok=True)
        try:
            measurement = docker.dock(canonical, folder)["measurement"]
        except Exception as exc:  # any docking failure is data here; only the error type is recorded
            failures.append({"smiles": canonical, "error_type": type(exc).__name__})
            continue
        score = measurement.get("score") if isinstance(measurement, dict) else None
        # No defaults: a missing endpoint, units, or direction is an unstated meaning, not agreement.
        compatible = (isinstance(measurement, dict)
                      and measurement.get("units") == DATASET_UNITS
                      and measurement.get("direction") == DATASET_DIRECTION
                      and measurement.get("endpoint") == expected_endpoint
                      and not isinstance(score, bool) and isinstance(score, numbers.Real) and math.isfinite(score))
        if not compatible:
            failures.append({"smiles": canonical, "error_type": "IncompatibleMeasurement"})
            continue
        pairs.append({"smiles": canonical, "inchikey": entry.inchikey, "dataset_score": float(entry.score),
                      "local_score": float(score)})

    stats = compare_scores([p["local_score"] for p in pairs], [p["dataset_score"] for p in pairs]) if pairs else None
    interpretation = _interpret(n, len(pairs), len(failures), stats)
    if len(sample) < n:
        interpretation += f" Only {len(sample)} accepted dataset molecules were available to sample."
    return {"n_requested": n, "n_docked": len(pairs), "n_failed": len(failures), "stats": stats,
            "pairs": pairs, "failures": failures, "docker_signature": _json_safe_signature(signature),
            "dataset": dataset.signature(), "rng_seed": rng_seed, "interpretation": interpretation}
