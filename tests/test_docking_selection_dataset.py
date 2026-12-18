"""DOCKSTRING dataset parsing, identity lookup, statistics, seed portfolios, and calibration.

All data here is synthetic: real drug-like molecules (so RDKit behaves realistically) in the true
DOCKSTRING TSV layout, with invented, evenly spaced scores. Nothing needs dockstring, Open Babel,
Vina, or the network.
"""
from __future__ import annotations

import csv
import io
import json
import math
import sys
import types
import urllib.error
from pathlib import Path

import numpy as np
import pytest
from rdkit import Chem, DataStructs, rdBase
from rdkit.Chem import Descriptors

import docking_selection.dockstring_data as dd
from docking_selection.dockstring_data import (
    DATASET_URL, DatasetEntry, DatasetHit, DatasetUnavailable, DockstringDataset, compare_scores,
    default_dataset_path, default_seed_filter, download_dataset, select_seed_portfolio, verify_against_dataset)
from docking_selection.fingerprints import FingerprintSpec, Fingerprinter, max_similarity

FP = Fingerprinter()

# (name, SMILES) from best to worst. Synthetic score of entry i is -12.0 + 0.25 * i kcal/mol, exactly
# representable in binary, so every statistic below can be computed by hand. "bad_*" molecules are
# real molecules that default_seed_filter must reject; the comment says why.
MOLECULES = [
    ("q_3OMe", "COc1cccc(Nc2ncnc3ccccc23)c1"),
    ("q_4OMe", "COc1ccc(Nc2ncnc3ccccc23)cc1"),                      # Tanimoto 0.72 to q_3OMe, same scaffold
    ("ibuprofen", "CC(C)Cc1ccc(C(C)C(=O)O)cc1"),
    ("bad_imatinib", "Cc1ccc(NC(=O)c2ccc(CN3CCN(C)CC3)cc2)cc1Nc1nccc(-c2cccnc2)n1"),  # 37 heavy atoms
    ("q_3Cl", "Clc1cccc(Nc2ncnc3ccccc23)c1"),                       # Tanimoto 0.64 to q_3OMe
    ("lidocaine", "CCN(CC)CC(=O)Nc1c(C)cccc1C"),                    # same generic scaffold as ibuprofen
    ("acyclic_a", "CCOC(=O)C(C)(C)NC(=O)C(C)(C)NC(=O)C(C)(C)C"),    # acyclic: no scaffold
    ("sildenafil", "CCCc1nn(C)c2c(=O)[nH]c(-c3cc(S(=O)(=O)N4CCN(C)CC4)ccc3OCC)nc12"),
    ("acyclic_b", "COC(=O)C(C)(C)NC(=O)C(C)(C)NC(=O)OC(C)(C)C"),    # acyclic; Tanimoto 0.44 to acyclic_a
    ("celecoxib", "Cc1ccc(-c2cc(C(F)(F)F)nn2-c2ccc(S(N)(=O)=O)cc2)cc1"),
    ("bad_radical", "CC1(C)CC(OC(=O)c2ccccc2)CC(C)(C)N1[O]"),       # nitroxide radical
    ("loratadine", "CCOC(=O)N1CCC(=C2c3ccc(Cl)cc3CCc3cccnc32)CC1"),
    ("haloperidol", "O=C(CCCN1CCC(O)(c2ccc(Cl)cc2)CC1)c1ccc(F)cc1"),
    ("naproxen", "COc1ccc2cc(C(C)C(=O)O)ccc2c1"),
    ("diazepam", "CN1C(=O)CN=C(c2ccccc2)c2cc(Cl)ccc21"),
    ("bad_salt", "CC(=O)Nc1ccc(OC)cc1C(=O)O.Cl"),                   # two fragments
    ("warfarin", "CC(=O)CC(c1ccccc1)c1c(O)c2ccccc2oc1=O"),
    ("propranolol", "CC(C)NC[C@H](O)COc1cccc2ccccc12"),             # S enantiomer, stereo kept in the file
    ("nifedipine", "COC(=O)C1=C(C)NC(C)=C(C(=O)OC)C1c1ccccc1[N+](=O)[O-]"),
    ("fluoxetine", "CNCCC(Oc1ccc(C(F)(F)F)cc1)c1ccccc1"),
    ("sertraline", "CNC1CCC(c2ccc(Cl)c(Cl)c2)c2ccccc21"),           # stereo-free in the file
    ("bad_rot", "CCCCCCCCCCCCOc1ccc(C(=O)O)cc1"),                   # 13 rotatable bonds
    ("ciprofloxacin", "O=C(O)c1cn(C2CC2)c2cc(N3CCNCC3)c(F)cc2c1=O"),
    ("trimethoprim", "COc1cc(Cc2cnc(N)nc2N)cc(OC)c1OC"),
    ("carbamazepine", "NC(=O)N1c2ccccc2C=Cc2ccccc21"),
    ("phenytoin", "O=C1NC(=O)C(c2ccccc2)(c2ccccc2)N1"),
    ("ondansetron", "Cc1nccn1CC1CCc2c(c3ccccc3n2C)C1=O"),
    ("bad_silicon", "C[Si](C)(C)c1ccc(C(=O)Nc2ccccc2)cc1"),         # element not allowed
    ("indomethacin", "COc1ccc2c(c1)c(CC(=O)O)c(C)n2C(=O)c1ccc(Cl)cc1"),
    ("diclofenac", "OC(=O)Cc1ccccc1Nc1c(Cl)cccc1Cl"),
    ("ketoprofen", "CC(C(=O)O)c1cccc(C(=O)c2ccccc2)c1"),
    ("imipramine", "CN(C)CCCN1c2ccccc2CCc2ccccc21"),
    ("atenolol", "CC(C)NCC(O)COc1ccc(CC(N)=O)cc1"),
    ("bad_deuterium", "[2H]C([2H])([2H])c1ccc(C(=O)Nc2ccccc2)cc1"),  # explicit (isotopic) hydrogen atoms
    ("tolbutamide", "CCCCNC(=O)NS(=O)(=O)c1ccc(C)cc1"),
    ("pioglitazone", "CCc1ccc(CCOc2ccc(CC3SC(=O)NC3=O)cc2)nc1"),
    ("clozapine", "CN1CCN(C2=Nc3cc(Cl)ccc3Nc3ccccc32)CC1"),
    ("q_3F", "Fc1cccc(Nc2ncnc3ccccc23)c1"),
    ("bad_light", "CC(=O)Nc1ccc(O)cc1"),                            # molecular weight 151
    ("bad_caffeine", "Cn1cnc2c1c(=O)n(C)c(=O)n2C"),                 # molecular weight 194
]
N = len(MOLECULES)
assert N == 40
NAMES = [name for name, _ in MOLECULES]
SMILES = dict(MOLECULES)
ACCEPTED = [name for name in NAMES if not name.startswith("bad_")]


def score_of(index):
    return -12.0 + 0.25 * index


def noncanonical(smiles):
    """A parseable, non-canonical Kekule string, like the strings in the real dataset file."""
    mol = Chem.MolFromSmiles(smiles)
    Chem.Kekulize(mol, clearAromaticFlags=True)
    return Chem.MolToSmiles(mol, kekuleSmiles=True, canonical=False)


def inchikey(smiles):
    key = Chem.MolToInchiKey(Chem.MolFromSmiles(smiles))
    assert key
    return key


def fixedh_key(smiles):
    """The non-standard key the real DOCKSTRING file uses (see ``docking_selection.dockstring_data``)."""
    key = Chem.MolToInchiKey(Chem.MolFromSmiles(smiles), options="-FixedH")
    assert key
    return key


def file_smiles(index):
    """The SMILES written to the file: canonical for even rows, Kekule/non-canonical for odd rows."""
    smiles = MOLECULES[index][1]
    if NAMES[index] in {"propranolol", "sertraline"}:  # keep the stereo variants exactly as defined above
        return smiles
    return noncanonical(smiles) if index % 2 else Chem.MolToSmiles(Chem.MolFromSmiles(smiles))


# File order is a fixed scramble of the best-first order, so sorting is really exercised.
FILE_ORDER = sorted(range(N), key=lambda i: (i * 17) % 41)
TARGETS = ("F2", "F10", "DRD2")
ASPIRIN = "CC(=O)Oc1ccccc1C(=O)O"
CAFFEINE_FREE_EXTRA = "CCOc1ccc2nc(S(N)(=O)=O)sc2c1"  # ethoxzolamide: appears only in unscored rows


def build_dataset_file(path, *, order=None, header=None, columns=TARGETS, with_unscored=True):
    """Write a synthetic DOCKSTRING-layout TSV and return its path.

    F10 is F2 + 1.5 (so reading the wrong column is detectable) and DRD2 is blank. Four rows have
    no usable F2 score (blank, NaN, text, missing cell) and a final blank line follows the data.
    """
    order = FILE_ORDER if order is None else order
    lines = ["\t".join(header or (["inchikey", "smiles"] + list(columns)))]
    for position, index in enumerate(order):
        smiles = file_smiles(index)
        f2 = repr(score_of(index))
        lines.append("\t".join([inchikey(MOLECULES[index][1]), smiles, f2, repr(score_of(index) + 1.5), ""]))
        if with_unscored and position == 5:
            lines.append("\t".join([inchikey(ASPIRIN), ASPIRIN, "", "-6.1", ""]))          # blank F2
            lines.append("\t".join([inchikey(CAFFEINE_FREE_EXTRA), CAFFEINE_FREE_EXTRA, "NaN", "-6.2", ""]))
        if with_unscored and position == 20:
            lines.append("\t".join(["AAAAAAAAAAAAAA-BBBBBBBBBB-N", "CCO", "abc", "-3.0", ""]))  # unparseable F2
            lines.append("\t".join(["CCCCCCCCCCCCCC-DDDDDDDDDD-N", "CCCO"]))                    # missing cells
    path.write_text("\n".join(lines) + "\n\n", encoding="utf-8")
    return path


@pytest.fixture(scope="module")
def tsv(tmp_path_factory):
    return build_dataset_file(tmp_path_factory.mktemp("dockstring") / "dockstring-dataset.tsv")


@pytest.fixture(scope="module")
def dataset(tsv):
    return DockstringDataset.load(tsv, "F2")


def canonical(name):
    return FP.canonical(SMILES[name])


# --- parsing -----------------------------------------------------------------------------------------


def test_load_keeps_scored_rows_in_file_order_and_counts_skipped(dataset, tsv):
    assert len(dataset) == N and dataset.skipped == 4
    assert dataset.target == "F2" and dataset.path == tsv and dataset.max_rows is None
    assert [e.score for e in dataset.entries] == [score_of(i) for i in FILE_ORDER]
    first = dataset.entries[0]
    assert isinstance(first, DatasetEntry) and first.inchikey == inchikey(MOLECULES[FILE_ORDER[0]][1])
    assert first.smiles == file_smiles(FILE_ORDER[0])
    # Entries are immutable value objects with JSON-safe dicts.
    with pytest.raises(AttributeError):
        first.score = 0.0
    assert json.dumps(first.to_dict(), allow_nan=False)


def test_load_reads_the_requested_column_only(tsv):
    f10 = DockstringDataset.load(tsv, "F10")
    # F10 = F2 + 1.5 on the 40 molecules, and the three rows with no usable F2 do carry an F10 value
    # (blank-F2 row after file position 5, NaN-F2 row, and the text-F2 row after position 20).
    expected = []
    for position, index in enumerate(FILE_ORDER):
        expected.append(score_of(index) + 1.5)
        if position == 5:
            expected += [-6.1, -6.2]
        if position == 20:
            expected += [-3.0]
    assert [e.score for e in f10.entries] == expected
    assert f10.skipped == 1  # only the row with a missing F10 cell
    with pytest.raises(DatasetUnavailable, match="no usable"):
        DockstringDataset.load(tsv, "DRD2")  # the column exists but is entirely blank


def test_load_target_missing_file_and_empty_file(tsv, tmp_path):
    with pytest.raises(DatasetUnavailable, match="F99"):
        DockstringDataset.load(tsv, "F99")
    with pytest.raises(DatasetUnavailable, match="not found"):
        DockstringDataset.load(tmp_path / "nope.tsv")
    empty = tmp_path / "empty.tsv"
    empty.write_text("")
    with pytest.raises(DatasetUnavailable, match="empty"):
        DockstringDataset.load(empty)
    for bad_target in ("", "  ", None, 5):
        with pytest.raises(ValueError):
            DockstringDataset.load(tsv, bad_target)


def test_load_max_rows_keeps_first_scored_rows_in_file_order(tsv):
    small = DockstringDataset.load(tsv, "F2", max_rows=7)
    assert len(small) == 7 and small.max_rows == 7
    assert [e.score for e in small.entries] == [score_of(i) for i in FILE_ORDER[:7]]
    # The blank and NaN rows come right after file position 5, so they were examined and counted.
    assert small.skipped == 2
    assert small.signature()["max_rows"] == 7
    for bad in (0, -1, 2.0, True):
        with pytest.raises(ValueError):
            DockstringDataset.load(tsv, "F2", max_rows=bad)


def test_load_finds_columns_by_header_name_not_position(tmp_path):
    # Swapped identifier columns, mixed case, target not in the usual place.
    rows = ["SMILES\tInChIKey\tOTHER\tF2", f"{SMILES['ibuprofen']}\t{inchikey(SMILES['ibuprofen'])}\t-1.0\t-9.5"]
    path = tmp_path / "swapped.tsv"
    path.write_text("\n".join(rows) + "\n")
    loaded = DockstringDataset.load(path, "F2")
    assert loaded.entries == (DatasetEntry(inchikey(SMILES["ibuprofen"]), SMILES["ibuprofen"], -9.5),)


def test_load_falls_back_to_positions_when_identifier_headers_are_unrecognized(tmp_path):
    rows = ["key\tsmi\tF2", f"{inchikey(SMILES['ibuprofen'])}\t{SMILES['ibuprofen']}\t-9.5"]
    path = tmp_path / "positional.tsv"
    path.write_text("\n".join(rows) + "\n")
    loaded = DockstringDataset.load(path, "F2")
    assert loaded.entries[0].smiles == SMILES["ibuprofen"] and loaded.entries[0].score == -9.5
    # The target is still located by exact name only.
    with pytest.raises(DatasetUnavailable):
        DockstringDataset.load(path, "f2")


def test_load_rejects_degenerate_headers_and_unusable_targets(tmp_path):
    only_ids = tmp_path / "ids.tsv"
    only_ids.write_text("inchikey\tsmiles\nAAAA\tCCO\n")
    with pytest.raises(DatasetUnavailable):
        DockstringDataset.load(only_ids, "smiles")
    collide = tmp_path / "collide.tsv"
    collide.write_text("inchikey\tsmiles\tF2\nAAAA\tCCO\t-1.0\n")
    with pytest.raises(DatasetUnavailable, match="collides"):
        DockstringDataset.load(collide, "inchikey")
    inf_only = tmp_path / "inf.tsv"
    inf_only.write_text("inchikey\tsmiles\tF2\nAAAA\tCCO\tinf\nBBBB\tCCN\t-inf\nCCCC\tCCC\tnan\n")
    with pytest.raises(DatasetUnavailable, match="no usable"):
        DockstringDataset.load(inf_only, "F2")


def test_load_handles_bom_crlf_and_stray_quotes(tmp_path):
    text = ("﻿inchikey\tsmiles\tF2\r\n"
            f"{inchikey(SMILES['ibuprofen'])}\t{SMILES['ibuprofen']}\t-9.5\r\n"
            f"{inchikey(SMILES['naproxen'])}\t\"{SMILES['naproxen']}\t-8.5\r\n"  # stray quote must not eat later rows
            f"{inchikey(SMILES['atenolol'])}\t{SMILES['atenolol']}\t-7.5\r\n")
    path = tmp_path / "odd.tsv"
    path.write_bytes(text.encode("utf-8"))
    loaded = DockstringDataset.load(path, "F2")
    assert [e.score for e in loaded.entries] == [-9.5, -8.5, -7.5]


def test_file_hash_signature_and_default_path(tsv, dataset, monkeypatch):
    import hashlib
    assert dataset.file_sha256 == hashlib.sha256(tsv.read_bytes()).hexdigest()
    assert dataset.file_sha256 is dataset.file_sha256  # cached
    signature = dataset.signature()
    assert signature == {"backend": "dockstring_dataset_tsv", "target": "F2", "rows": N, "skipped": 4, "max_rows": None,
                         "file_sha256": dataset.file_sha256, "units": "kcal/mol", "direction": "minimize",
                         "generated_with": "dockstring default seed 974528263, pH 7.4; older RDKit/OpenBabel"}
    assert json.dumps(signature, allow_nan=False)
    # path=None goes through default_dataset_path().
    fake_utils = types.ModuleType("dockstring.utils")
    fake_utils.get_dataset_path = lambda: tsv
    monkeypatch.setitem(sys.modules, "dockstring", types.ModuleType("dockstring"))
    monkeypatch.setitem(sys.modules, "dockstring.utils", fake_utils)
    assert len(DockstringDataset.load()) == N


def test_empty_dataset_cannot_be_constructed(tmp_path):
    with pytest.raises(ValueError):
        DockstringDataset([], target="F2", path=tmp_path / "x.tsv")


# --- identity lookup ---------------------------------------------------------------------------------


def test_lookup_exact_across_smiles_spellings(dataset):
    # The file holds a Kekule spelling of naproxen (odd row); the query is a different spelling.
    hit = dataset.lookup("OC(=O)C(C)c1ccc2cc(OC)ccc2c1")
    assert isinstance(hit, DatasetHit) and hit.match == "exact"
    assert hit.score == score_of(NAMES.index("naproxen")) and hit.inchikey == inchikey(SMILES["naproxen"])
    assert hit.smiles == file_smiles(NAMES.index("naproxen"))
    assert dataset.lookup(file_smiles(0)).match == "exact"  # the file's own string looks itself up
    assert json.dumps(hit.to_dict(), allow_nan=False)


def test_lookup_connectivity_only_when_stereo_differs(dataset):
    # File: stereo-free sertraline. Query: a specific stereoisomer -> same constitution, different InChIKey.
    query = "CN[C@H]1CC[C@@H](c2ccc(Cl)c(Cl)c2)c2ccccc21"
    hit = dataset.lookup(query)
    assert hit.match == "connectivity" and hit.score == score_of(NAMES.index("sertraline"))
    assert hit.inchikey != inchikey(query) and hit.inchikey[:14] == inchikey(query)[:14]
    # File: (S)-propranolol. Query: the R enantiomer -> connectivity; the S enantiomer -> exact.
    assert dataset.lookup("CC(C)NC[C@@H](O)COc1cccc2ccccc12").match == "connectivity"
    assert dataset.lookup("CC(C)NC[C@H](O)COc1cccc2ccccc12").match == "exact"


def test_lookup_misses_and_bad_queries(dataset):
    assert dataset.lookup(ASPIRIN) is None            # blank F2 score: not part of the F2 dataset
    assert dataset.lookup("CCCCCCCCCCCCCCCCCCCC") is None
    for bad in ["", "   ", "not_a_smiles", None, 7, "[Xx]"]:
        assert dataset.lookup(bad) is None


def test_lowercase_inchikeys_in_the_file_still_identify_molecules(tmp_path):
    # Some tools write InChIKeys in lowercase; RDKit's are uppercase, so matching must ignore case on both paths.
    naproxen, sertraline, ibuprofen = SMILES["naproxen"], SMILES["sertraline"], SMILES["ibuprofen"]
    other_stereo_block = inchikey(ibuprofen)[:14] + "-ZZZZZZZZZZ-N"  # first block right, second block wrong
    lines = ["inchikey\tsmiles\tF2", f"{inchikey(naproxen).lower()}\t{naproxen}\t-8.0",
             f"{inchikey(sertraline).lower()}\t{sertraline}\t-9.0", f"{other_stereo_block.lower()}\t{ibuprofen}\t-7.0"]
    path = tmp_path / "lowercase.tsv"
    path.write_text("\n".join(lines) + "\n")
    loaded = DockstringDataset.load(path)

    hit = loaded.lookup(naproxen)
    assert (hit.match, hit.score) == ("exact", -8.0)
    assert hit.inchikey == inchikey(naproxen).lower()  # the file's own spelling is reported unchanged
    stereoisomer = loaded.lookup("CN[C@H]1CC[C@@H](c2ccc(Cl)c(Cl)c2)c2ccccc21")
    assert (stereoisomer.match, stereoisomer.score) == ("connectivity", -9.0)
    wrong_block = loaded.lookup(ibuprofen)
    assert (wrong_block.match, wrong_block.score) == ("connectivity", -7.0)
    assert loaded.key_agreement(sample=10) == {"sampled": 3, "unparseable": 0, "exact_matches": 2,
                                               "connectivity_only_matches": 1, "mismatches": 0, "exact_fraction": 2 / 3,
                                               "key_flavor": "standard"}


def test_lookup_prefers_exact_and_picks_best_connectivity_score_deterministically(tmp_path):
    # Three stereo variants of one constitution with different scores; the query matches none exactly.
    variants = {"CC(C)NC[C@H](O)COc1cccc2ccccc12": -7.0, "CC(C)NC[C@@H](O)COc1cccc2ccccc12": -9.0,
                "CC(C)NCC(O)COc1cccc2ccccc12": -8.0}
    lines = ["inchikey\tsmiles\tF2"] + [f"{inchikey(s)}\t{s}\t{v}" for s, v in variants.items()]
    path = tmp_path / "variants.tsv"
    path.write_text("\n".join(lines) + "\n")
    loaded = DockstringDataset.load(path)
    exact = loaded.lookup("CC(C)NC[C@H](O)COc1cccc2ccccc12")
    assert (exact.match, exact.score) == ("exact", -7.0)  # exact beats a better-scoring relative
    # A 13C-labelled copy is in none of the three exactly (isotopes live in the second InChIKey block) but shares
    # their first block, so the best-scoring relative is returned and flagged as connectivity-only.
    labelled = loaded.lookup("[13CH3]C(C)NC[C@H](O)COc1cccc2ccccc12")
    assert (labelled.match, labelled.score) == ("connectivity", -9.0)
    assert labelled.smiles == "CC(C)NC[C@@H](O)COc1cccc2ccccc12"
    # Duplicate full keys keep the better score.
    duplicate = tmp_path / "dup.tsv"
    duplicate.write_text("inchikey\tsmiles\tF2\n" + f"{inchikey(ASPIRIN)}\t{ASPIRIN}\t-5.0\n" +
                         f"{inchikey(ASPIRIN)}\tOC(=O)c1ccccc1OC(C)=O\t-6.5\n")
    assert DockstringDataset.load(duplicate).lookup(ASPIRIN).score == -6.5


def test_key_agreement_is_perfect_for_consistent_files_and_detects_corruption(dataset, tmp_path):
    result = dataset.key_agreement(sample=15, rng_seed=3)
    assert result == {"sampled": 15, "unparseable": 0, "exact_matches": 15, "connectivity_only_matches": 0,
                      "mismatches": 0, "exact_fraction": 1.0, "key_flavor": "standard"}
    assert dataset.key_agreement(sample=1000)["sampled"] == N  # sample larger than the dataset: everything
    assert dataset.key_agreement(sample=15, rng_seed=3) == result  # deterministic
    # Corrupt a file: one row with another molecule's key, one with only the stereo block changed, one unparseable SMILES.
    good = inchikey(SMILES["ibuprofen"])
    lines = ["inchikey\tsmiles\tF2",
             f"{good}\t{SMILES['ibuprofen']}\t-1.0",
             f"{inchikey(SMILES['naproxen'])}\t{SMILES['ibuprofen']}\t-2.0",
             f"{good[:14]}-ZZZZZZZZZZ-N\t{SMILES['ibuprofen']}\t-3.0",
             f"{good}\tnot_a_smiles\t-4.0"]
    path = tmp_path / "corrupt.tsv"
    path.write_text("\n".join(lines) + "\n")
    corrupt = DockstringDataset.load(path).key_agreement(sample=10)
    assert corrupt == {"sampled": 4, "unparseable": 1, "exact_matches": 1, "connectivity_only_matches": 1,
                       "mismatches": 1, "exact_fraction": 1 / 3, "key_flavor": "standard"}
    only_bad = tmp_path / "only_bad.tsv"
    only_bad.write_text(f"inchikey\tsmiles\tF2\n{good}\tnot_a_smiles\t-4.0\n")
    nothing_parsed = DockstringDataset.load(only_bad).key_agreement()
    assert nothing_parsed["exact_fraction"] is None and nothing_parsed["key_flavor"] == "none"
    with pytest.raises(ValueError):
        dataset.key_agreement(sample=-1)
    with pytest.raises(ValueError):
        dataset.key_agreement(rng_seed="0")


# --- InChIKey conventions: the real file's keys are not RDKit's default ------------------------------------
#
# DOCKSTRING's own tutorial data (tutorials/data/ABL1_sample.tar.xz in dockstring 0.3.4) holds 1000 real dataset
# keys, and every one carries the non-standard flag ("...-UHFFFAOYNA-N"). RDKit's -FixedH key reproduces them; its
# default key (flag "S") never does. These tests pin that premise with RDKit itself, so no hash below was typed in
# except the four real ones marked as such, and then check that lookup and key_agreement accept both conventions
# without accepting anything the old rule rejected for a good reason.

MOBILE_H = [name for name in ACCEPTED if inchikey(SMILES[name])[15:23] != fixedh_key(SMILES[name])[15:23]]
PLAIN = [name for name in ACCEPTED if name not in MOBILE_H]

# (SMILES, key as written in the real dataset file). The first key is quoted in dockstring's tutorial notebook; the
# others are keys from the same sample. The SMILES were rebuilt from the sample's docked poses (neutralized, stereo
# dropped), and RDKit's -FixedH key of each reproduces the file key. Theophylline's differs from the standard key in
# the whole second block, not just the flag, because of its mobile hydrogen.
REAL_DATASET_KEYS = [
    ("O=C1C(=O)C(c2ccc(O)c(O)c2)Oc2cc(O)cc(O)c21", "UMVWYQXKBPJMOF-UHFFFAOYNA-N"),
    ("Cn1c(=O)c2[nH]cnc2n(C)c1=O", "ZFXYFBGIUFBOJW-FZOZFQFYNA-N"),
    ("NS(=O)(=O)c1ccc(C(=O)O)cc1", "UCAGLBKTLXCODC-ZLUQDFOANA-N"),
    ("CC(=O)Nc1nnc(S(N)(=O)=O)s1", "BZKPWHYZMXOIDC-WQDBGGICNA-N"),
]


def keyed_dataset(path, key_of, names=ACCEPTED, header="inchikey\tsmiles\tF2"):
    """A one-target file holding ``names`` with the keys ``key_of(name)`` and the usual spellings and scores."""
    rows = []
    for name in names:
        index = NAMES.index(name)
        rows.append(f"{key_of(name)}\t{file_smiles(index)}\t{score_of(index)!r}")
    path.write_text(header + "\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return DockstringDataset.load(path)


def legacy_match(dataset, smiles):
    """The lookup rule before the -FixedH tolerance: RDKit's default key only, full key then first block."""
    with rdBase.BlockLogs():
        mol = Chem.MolFromSmiles(smiles)
        key = Chem.MolToInchiKey(mol) if mol is not None else ""
    if not key:
        return None
    ranked = sorted(range(len(dataset)), key=lambda i: (dataset.entries[i].score, dataset.entries[i].inchikey, i))
    for match, same in (("exact", lambda k: k.upper() == key), ("connectivity", lambda k: k.upper()[:14] == key[:14])):
        for i in ranked:
            if same(dataset.entries[i].inchikey):
                return match, dataset.entries[i].smiles
    return None


def legacy_agreement(dataset, sample=1000):
    """Counts the old ``key_agreement`` produced (every row when ``sample`` exceeds the dataset)."""
    counts = {"exact_matches": 0, "connectivity_only_matches": 0, "mismatches": 0, "unparseable": 0}
    for entry in dataset.entries[:sample]:
        mol = Chem.MolFromSmiles(entry.smiles)
        key = Chem.MolToInchiKey(mol) if mol is not None else ""
        if not key:
            counts["unparseable"] += 1
        elif key == entry.inchikey.upper():
            counts["exact_matches"] += 1
        elif key[:14] == entry.inchikey.upper()[:14]:
            counts["connectivity_only_matches"] += 1
        else:
            counts["mismatches"] += 1
    return counts


def test_standard_and_fixedh_keys_differ_by_more_than_the_flag_when_hydrogens_are_mobile():
    assert len(MOBILE_H) >= 10 and len(PLAIN) >= 10  # both situations are really exercised below
    for name in ACCEPTED:
        standard, fixed = inchikey(SMILES[name]), fixedh_key(SMILES[name])
        assert standard[:14] == fixed[:14] and standard[23] == "S" and fixed[23] == "N"
        assert dd._inchikey_variants(SMILES[name]) == (standard, fixed)
        if name in PLAIN:
            assert standard[:23] == fixed[:23] and standard[24:] == fixed[24:]  # only the flag differs
        else:
            assert standard[15:23] != fixed[15:23]  # the /f layer changes the hash, so flag masking alone cannot match
    assert dd._inchikey_variants("not_a_smiles") is None and dd._inchikey_variants(None) is None
    assert dd._inchikey_of(SMILES["ibuprofen"]) == inchikey(SMILES["ibuprofen"])  # the old helper is unchanged


def test_real_dataset_keys_are_the_fixedh_keys_and_were_never_matched_before(tmp_path):
    # The real keys, exactly as the real file spells them (all carry the flag N).
    rows = [(key, noncanonical(smiles), -8.0 - index) for index, (smiles, key) in enumerate(REAL_DATASET_KEYS)]
    path = tmp_path / "real_keys.tsv"
    path.write_text("inchikey\tsmiles\tF2\n" + "\n".join("\t".join(map(str, row)) for row in rows) + "\n")
    loaded = DockstringDataset.load(path)
    for index, (smiles, key) in enumerate(REAL_DATASET_KEYS):
        assert key[23] == "N" and fixedh_key(smiles) == key       # the premise: -FixedH reproduces the real key
        assert inchikey(smiles) != key                            # and the default key does not
        assert legacy_match(loaded, smiles) == ("connectivity", noncanonical(smiles))  # the old rule: never exact
        hit = loaded.lookup(smiles)
        assert (hit.match, hit.score, hit.inchikey) == ("exact", -8.0 - index, key)
    assert inchikey(REAL_DATASET_KEYS[1][0])[15:23] != REAL_DATASET_KEYS[1][1][15:23]  # theophylline: not just the flag
    result = loaded.key_agreement()
    assert (result["exact_matches"], result["exact_fraction"], result["key_flavor"]) == (4, 1.0, "fixedh")
    assert legacy_agreement(loaded)["exact_matches"] == 0


@pytest.mark.parametrize("convention", ["standard", "fixedh", "mixed", "lowercase_fixedh", "standard_hash_n_flag"])
def test_lookup_is_exact_whichever_key_convention_the_file_uses(tmp_path, convention):
    mobile_position = {name: position for position, name in enumerate(MOBILE_H)}

    def standard(name):
        return inchikey(SMILES[name])

    def key_of(name):
        if convention == "standard":
            return standard(name)
        if convention == "fixedh":
            return fixedh_key(SMILES[name])
        if convention == "lowercase_fixedh":
            return fixedh_key(SMILES[name]).lower()
        if convention == "standard_hash_n_flag":  # standard layers, but written with the non-standard flag
            return standard(name)[:23] + "N" + standard(name)[24:]
        # mixed: molecules with mobile hydrogens alternate conventions, the rest are -FixedH
        return standard(name) if mobile_position.get(name, 1) % 2 == 0 else fixedh_key(SMILES[name])

    loaded = keyed_dataset(tmp_path / f"{convention}.tsv", key_of)
    for name in ACCEPTED:
        index = NAMES.index(name)
        for query in (canonical(name), file_smiles(index)):  # different spellings of the same molecule
            hit = loaded.lookup(query)
            assert hit is not None and hit.match == "exact", (convention, name)
            assert hit.score == score_of(index) and hit.smiles == file_smiles(index)
    agreement = loaded.key_agreement(sample=1000)
    assert agreement["exact_matches"] == len(ACCEPTED) and agreement["exact_fraction"] == 1.0
    assert agreement["connectivity_only_matches"] == agreement["mismatches"] == agreement["unparseable"] == 0
    expected_flavor = {"standard": "standard", "fixedh": "fixedh", "lowercase_fixedh": "fixedh", "mixed": "mixed",
                       # standard layers are the evidence for molecules with mobile hydrogens, but the flag N is the
                       # only evidence for the others, so the file honestly reads as mixed
                       "standard_hash_n_flag": "mixed"}[convention]
    assert agreement["key_flavor"] == expected_flavor


def test_the_old_rule_is_a_strict_subset_of_the_tolerant_one(tmp_path):
    # One file with every kind of row: standard keys (some lowercase), -FixedH keys, right first block but wrong second
    # block, and keys that are not InChIKeys at all. Queries are every test molecule plus stereo and constitution changes.
    kinds = {}

    def key_of(name):
        kind = kinds.setdefault(name, len(kinds) % 5)
        return [inchikey(SMILES[name]), fixedh_key(SMILES[name]), inchikey(SMILES[name])[:14] + "-ZZZZZZZZZZ-N",
                "NOTAKEY", inchikey(SMILES[name]).lower()][kind]

    loaded = keyed_dataset(tmp_path / "bag.tsv", key_of)
    queries = [canonical(name) for name in ACCEPTED] + [
        "CC(C)NC[C@@H](O)COc1cccc2ccccc12", "CN[C@H]1CC[C@@H](c2ccc(Cl)c(Cl)c2)c2ccccc21",
        "CC(C)Cc1ccc([C@H](C)C(=O)O)cc1", ASPIRIN, "CCCCCCCCCCCCCCCCCCCC", "not_a_smiles"]
    upgraded = 0
    for query in queries:
        old, new = legacy_match(loaded, query), loaded.lookup(query)
        if old is None:
            assert new is None, query                      # nothing is matched that the old rule did not see at all
        elif old[0] == "exact":
            assert (new.match, new.smiles) == old, query   # every old exact match is kept, same entry
        else:
            assert new is not None and new.match in {"exact", "connectivity"}, query
            if new.match == "exact":
                upgraded += 1
            else:
                assert new.smiles == old[1], query         # an unchanged connectivity match keeps its entry
    named_fixedh = [name for name in ACCEPTED if kinds[name] == 1]
    assert upgraded >= len(named_fixedh) > 5               # the -FixedH rows are the gain, and there are some
    # key_agreement: the same bookkeeping, with exact_matches only ever gaining at connectivity's expense.
    old_counts, new_counts = legacy_agreement(loaded), loaded.key_agreement(sample=1000)
    assert new_counts["exact_matches"] == old_counts["exact_matches"] + len(named_fixedh)
    assert new_counts["connectivity_only_matches"] == old_counts["connectivity_only_matches"] - len(named_fixedh)
    assert new_counts["mismatches"] == old_counts["mismatches"] and new_counts["unparseable"] == old_counts["unparseable"]


def test_a_standard_keyed_file_behaves_exactly_as_before(dataset):
    # The synthetic fixture file is keyed with RDKit's default keys, the case the old rule handled; nothing may move.
    queries = [canonical(name) for name in NAMES] + [file_smiles(i) for i in range(N)] + [
        "CC(C)NC[C@@H](O)COc1cccc2ccccc12", "CN[C@H]1CC[C@@H](c2ccc(Cl)c(Cl)c2)c2ccccc21", ASPIRIN, "CCCCCCCCCCCC"]
    for query in queries:
        old, new = legacy_match(dataset, query), dataset.lookup(query)
        assert (None if new is None else (new.match, new.smiles)) == old, query
    counts = dataset.key_agreement(sample=1000)
    assert {k: counts[k] for k in legacy_agreement(dataset)} == legacy_agreement(dataset)


def test_stereo_molecules_with_mobile_hydrogens_match_in_either_convention_and_otherwise_stay_connectivity(tmp_path):
    s_form = "CC(C)Cc1ccc([C@H](C)C(=O)O)cc1"
    r_form = "CC(C)Cc1ccc([C@@H](C)C(=O)O)cc1"
    flat = "CC(C)Cc1ccc(C(C)C(=O)O)cc1"
    standard, fixed = inchikey(s_form), fixedh_key(s_form)
    # The premise, computed: for this stereo molecule -FixedH changes the stereo hash, not only the flag.
    assert standard[:14] == fixed[:14] and standard[15:23] != fixed[15:23]
    assert len({inchikey(s_form)[15:23], inchikey(r_form)[15:23], inchikey(flat)[15:23]}) == 3
    for convention, key_of in (("standard", inchikey), ("fixedh", fixedh_key)):
        with_s = DockstringDataset.load(_write(tmp_path / f"s_{convention}.tsv", key_of(s_form), s_form, -9.0))
        assert (with_s.lookup(s_form).match, with_s.lookup(noncanonical(s_form)).match) == ("exact", "exact")
        # The other enantiomer and the stereo-free form are different molecules: only the constitution agrees.
        for other in (r_form, flat):
            hit = with_s.lookup(other)
            assert (hit.match, hit.score) == ("connectivity", -9.0), (convention, other)
        with_flat = DockstringDataset.load(_write(tmp_path / f"flat_{convention}.tsv", key_of(flat), flat, -8.0))
        assert with_flat.lookup(noncanonical(flat)).match == "exact"
        assert with_flat.lookup(s_form).match == "connectivity"  # a stereo query against a stereo-free entry
    # A file key from some other generator, equal to neither RDKit variant, can only reach the first block. This is the
    # honest limit: RDKit has to reproduce the generator, and key_agreement is how the user finds out whether it does.
    foreign = DockstringDataset.load(_write(tmp_path / "foreign.tsv", f"{standard[:14]}-QQQQQQQQNA-N", s_form, -9.0))
    assert foreign.lookup(s_form).match == "connectivity"
    result = foreign.key_agreement()
    assert (result["exact_matches"], result["connectivity_only_matches"], result["key_flavor"]) == (0, 1, "none")


def _write(path, key, smiles, score):
    path.write_text(f"inchikey\tsmiles\tF2\n{key}\t{smiles}\t{score}\n", encoding="utf-8")
    return path


def test_corrupt_and_foreign_keys_are_never_exact_matches(tmp_path):
    ibuprofen = SMILES["ibuprofen"]
    standard, fixed = inchikey(ibuprofen), fixedh_key(ibuprofen)
    # Every row below has ibuprofen's first block, so each can at best be a connectivity match, and every one of them
    # is a spelling a sloppy masking rule could mistake for the molecule's own key.
    keys = [standard[:23] + "?" + standard[24:],        # a literal wildcard where the flag goes
            standard[:23] + "X" + standard[24:],        # a flag that is neither S nor N
            standard[:23] + standard[24:],              # the masked form itself, one character short
            "!" + standard[:23] + standard[24:],        # the spelling a corrupt key is stored under internally
            standard + "A", standard[:20], fixed[:14] + "-ZZZZZZZZNA-N", "garbage"]
    path = tmp_path / "corrupt.tsv"
    path.write_text("inchikey\tsmiles\tF2\n" + "\n".join(f"{key}\t{ibuprofen}\t{-5.0 - i}" for i, key in enumerate(keys)) + "\n")
    loaded = DockstringDataset.load(path)
    hit = loaded.lookup(ibuprofen)
    assert hit.match == "connectivity"          # never exact; the first block still finds a relative
    assert dd._flag_masked(standard) != dd._flag_masked(keys[0])
    result = loaded.key_agreement(sample=100)
    assert result["exact_matches"] == 0 and result["exact_fraction"] == 0.0 and result["key_flavor"] == "none"
    assert result["connectivity_only_matches"] + result["mismatches"] == len(keys)


def test_key_flavor_names_the_convention_the_exact_matches_support(tmp_path):
    mobile = [n for n in MOBILE_H][:4]
    assert keyed_dataset(tmp_path / "s.tsv", lambda n: inchikey(SMILES[n]), mobile).key_agreement()["key_flavor"] == "standard"
    assert keyed_dataset(tmp_path / "f.tsv", lambda n: fixedh_key(SMILES[n]), mobile).key_agreement()["key_flavor"] == "fixedh"
    flip = iter(range(100))
    mixed = keyed_dataset(tmp_path / "m.tsv", lambda n: (inchikey if next(flip) % 2 else fixedh_key)(SMILES[n]), mobile)
    assert mixed.key_agreement()["key_flavor"] == "mixed"
    garbage = keyed_dataset(tmp_path / "g.tsv", lambda n: "NOTAKEY-" + n, mobile)
    assert garbage.key_agreement() == {"sampled": 4, "unparseable": 0, "exact_matches": 0, "connectivity_only_matches": 0,
                                       "mismatches": 4, "exact_fraction": 0.0, "key_flavor": "none"}
    # Molecules whose two variants coincide cannot tell the conventions apart; their own flag decides.
    plain = PLAIN[:3]
    assert keyed_dataset(tmp_path / "ps.tsv", lambda n: inchikey(SMILES[n]), plain).key_agreement()["key_flavor"] == "standard"
    assert keyed_dataset(tmp_path / "pf.tsv", lambda n: fixedh_key(SMILES[n]), plain).key_agreement()["key_flavor"] == "fixedh"


def test_both_variants_hitting_different_entries_return_the_better_score(tmp_path):
    # A file that writes one molecule under both conventions (two rows, different scores).
    name = MOBILE_H[0]
    smiles = SMILES[name]
    path = tmp_path / "both.tsv"
    path.write_text(f"inchikey\tsmiles\tF2\n{inchikey(smiles)}\t{smiles}\t-7.0\n{fixedh_key(smiles)}\t{smiles}\t-9.5\n")
    assert DockstringDataset.load(path).lookup(smiles).score == -9.5
    path.write_text(f"inchikey\tsmiles\tF2\n{inchikey(smiles)}\t{smiles}\t-9.5\n{fixedh_key(smiles)}\t{smiles}\t-7.0\n")
    assert DockstringDataset.load(path).lookup(smiles).score == -9.5


# --- malformed files are one-line errors, not tracebacks ------------------------------------------------


def test_load_reports_csv_errors_as_dataset_unavailable(tmp_path):
    # A field beyond the csv module's size limit (131072 characters) makes csv.reader raise csv.Error mid-file.
    path = tmp_path / "huge_field.tsv"
    path.write_text("inchikey\tsmiles\tF2\nAAAA\tCCO\t-1.0\nBBBB\t" + "C" * 200_000 + "\t-2.0\n", encoding="utf-8")
    with pytest.raises(DatasetUnavailable, match="malformed") as caught:
        DockstringDataset.load(path)
    message = str(caught.value)
    assert "field larger than field limit" in message and "huge_field.tsv" in message and "\n" not in message
    assert isinstance(caught.value.__cause__, csv.Error)
    # Rows before the damage are not enough to hide it, but max_rows stops reading before reaching it.
    assert len(DockstringDataset.load(path, "F2", max_rows=1)) == 1


def test_load_reports_non_utf8_files_as_dataset_unavailable(tmp_path):
    path = tmp_path / "latin1.tsv"
    path.write_bytes("inchikey\tsmiles\tF2\nAAAA\tCOc1ccc(\xe9)cc1\t-1.0\n".encode("latin-1"))
    with pytest.raises(DatasetUnavailable, match="not valid UTF-8") as caught:
        DockstringDataset.load(path)
    assert "latin1.tsv" in str(caught.value) and isinstance(caught.value.__cause__, UnicodeDecodeError)
    binary = tmp_path / "binary.tsv"
    binary.write_bytes(bytes(range(128, 256)) * 4)
    with pytest.raises(DatasetUnavailable):
        DockstringDataset.load(binary)


def test_reference_and_neighbor_timing_claims_are_stated_as_estimates():
    for method in (DockstringDataset.reference_set, DockstringDataset.neighbor_index):
        doc = " ".join(method.__doc__.split())
        assert "on the order of a minute" not in doc
        assert "estimate" in doc and "260,148" in doc and "3 minutes" in doc


# --- score statistics --------------------------------------------------------------------------------


def test_top_fraction_counts_scores_as_good_or_better(dataset):
    assert dataset.top_fraction(score_of(3)) == 4 / 40            # -11.25: the 4 best are <= it
    assert dataset.top_fraction(score_of(3) - 0.01) == 3 / 40
    assert dataset.top_fraction(score_of(3) + 0.01) == 4 / 40
    assert dataset.top_fraction(score_of(N - 1)) == 1.0
    assert dataset.top_fraction(5.0) == 1.0
    assert dataset.top_fraction(score_of(0)) == 1 / 40
    # Better than every dataset molecule: reported at the dataset's resolution, never 0.
    assert dataset.top_fraction(-20.0) == 1 / 40
    for bad in (math.nan, math.inf, None, "x", True):
        with pytest.raises(ValueError):
            dataset.top_fraction(bad)


def test_threshold_for_top_fraction_is_the_kth_best_score(dataset):
    assert dataset.threshold_for_top_fraction(0.1) == score_of(3)      # 0.1 * 40 = 4 exactly: the 4th best
    assert dataset.threshold_for_top_fraction(0.3) == score_of(11)     # 0.3 * 40 = 12 exactly: the 12th best
    assert dataset.threshold_for_top_fraction(0.01) == score_of(0)     # ceil(0.4) = 1
    assert dataset.threshold_for_top_fraction(0.026) == score_of(1)    # ceil(1.04) = 2
    assert dataset.threshold_for_top_fraction(1.0) == score_of(N - 1)
    assert isinstance(dataset.threshold_for_top_fraction(0.5), float)
    # At least the requested fraction scores at or below the threshold, and one less would not suffice.
    for fraction in (0.01, 0.05, 0.1, 0.25, 0.3, 0.333, 0.5, 0.9, 1.0):
        threshold = dataset.threshold_for_top_fraction(fraction)
        assert dataset.top_fraction(threshold) >= fraction
        assert dataset.top_fraction(threshold - 0.01) < fraction or fraction <= 1 / N
    for bad in (0, 0.0, -0.1, 1.5, math.nan, None, True):
        with pytest.raises(ValueError):
            dataset.threshold_for_top_fraction(bad)


def _ranked_dataset(n):
    """n synthetic molecules whose k-th best score is exactly -n + (k - 1), so thresholds are known by inspection."""
    entries = [DatasetEntry(f"SYNTHETICKEY{i:04d}", "C", -float(n) + i) for i in range(n)]
    return DockstringDataset(entries, target="F2", path=Path("synthetic.tsv"))


def test_threshold_ignores_float_noise_in_fraction_times_n():
    # 0.07 * 100 is 7.000000000000001 in binary floating point, so a bare ceil would ask for the 8th molecule (numpy's
    # inverted_cdf quantile does return the 8th). The decimal fraction written means 7 of 100, and this module
    # deliberately returns the 7th best score.
    ranked = _ranked_dataset(100)

    def kth(k):
        return -100.0 + (k - 1)

    for fraction, k in ((0.07, 7), (0.14, 14), (0.28, 28), (0.55, 55)):
        assert fraction * 100 > k                                   # the noise is really there
        assert ranked.threshold_for_top_fraction(fraction) == kth(k)
        assert ranked.top_fraction(kth(k)) >= fraction              # and at least `fraction` still scores <= it
    assert ranked.percentiles((0.07,)) == {"0.07": kth(7)}
    # A fraction that is truly above the integer still rounds up to the next molecule.
    assert ranked.threshold_for_top_fraction(0.071) == kth(8)
    assert ranked.threshold_for_top_fraction(0.0701) == kth(8)


def test_threshold_matches_integer_arithmetic_for_every_three_digit_fraction():
    # fraction = t / 1000 is the nearest double to a decimal with three digits, so k = ceil(t * n / 1000) in integers is
    # the unambiguous answer; the sweep includes every fraction whose float product with n carries noise.
    for n in (100, 37):
        ranked = _ranked_dataset(n)
        for thousandths in range(1, 1001):
            fraction = thousandths / 1000
            k = -(-(thousandths * n) // 1000)
            assert ranked.threshold_for_top_fraction(fraction) == -float(n) + (k - 1), (n, thousandths)
            assert ranked.top_fraction(ranked.threshold_for_top_fraction(fraction)) >= fraction, (n, thousandths)


def test_percentiles_are_hand_computed_with_string_keys(dataset):
    assert dataset.percentiles() == {
        "0.001": score_of(0), "0.01": score_of(0), "0.05": score_of(1),   # ceil(0.04)=1, ceil(0.4)=1, ceil(2.0)=2
        "0.1": score_of(3), "0.25": score_of(9), "0.5": score_of(19)}      # 4th, 10th, 20th best
    assert list(dataset.percentiles()) == ["0.001", "0.01", "0.05", "0.1", "0.25", "0.5"]
    assert dataset.percentiles((0.2, 1.0)) == {"0.2": score_of(7), "1": score_of(N - 1)}
    assert json.dumps(dataset.percentiles(), allow_nan=False)


def test_top_orders_best_first_and_applies_accept_lazily(dataset):
    assert [e.score for e in dataset.top(3)] == [score_of(0), score_of(1), score_of(2)]
    assert dataset.top(0) == []
    assert len(dataset.top(1000)) == N
    seen = []

    def accept(smiles):
        seen.append(smiles)
        return default_seed_filter()(smiles)

    top = dataset.top(5, accept=accept)
    assert [e.score for e in top] == [score_of(i) for i in (0, 1, 2, 4, 5)]  # bad_imatinib (index 3) skipped
    assert len(seen) == 6                                                    # scanning stopped as soon as 5 were found
    only_bad = dataset.top(3, accept=lambda s: False)
    assert only_bad == []
    for bad in (-1, 1.5, True, "3"):
        with pytest.raises(ValueError):
            dataset.top(bad)


def test_ties_are_broken_by_inchikey(tmp_path):
    rows = [(inchikey(SMILES[n]), SMILES[n], -9.0) for n in ("ibuprofen", "naproxen", "atenolol")]
    path = tmp_path / "ties.tsv"
    path.write_text("inchikey\tsmiles\tF2\n" + "\n".join("\t".join(map(str, r)) for r in rows) + "\n")
    loaded = DockstringDataset.load(path)
    assert [e.inchikey for e in loaded.top(3)] == sorted(r[0] for r in rows)
    assert [e.inchikey for e in loaded.iter_best()] == sorted(r[0] for r in rows)
    assert loaded.top_fraction(-9.0) == 1.0 and loaded.threshold_for_top_fraction(0.34) == -9.0


def test_reference_set_contains_all_or_the_best_molecules(dataset):
    everything = dataset.reference_set()
    assert len(everything) == N and everything.label == "dockstring_F2"
    assert canonical("naproxen") in everything and ASPIRIN not in everything
    best = dataset.reference_set(top_n=3, label="elite_f2")
    assert len(best) == 3 and best.label == "elite_f2"
    assert all(canonical(n) in best for n in ("q_3OMe", "q_4OMe", "ibuprofen"))
    assert canonical("q_3Cl") not in best
    assert best.novelty(SMILES["q_3Cl"]) == pytest.approx(1 - best.max_similarity(SMILES["q_3Cl"]))
    custom = Fingerprinter(FingerprintSpec(radius=1, bits=512))
    assert dataset.reference_set(custom, top_n=2).fingerprinter is custom
    with pytest.raises(ValueError):
        dataset.reference_set(top_n=0)


# --- seed filter -------------------------------------------------------------------------------------


def test_default_seed_filter_accepts_druglike_and_rejects_each_violation():
    accept = default_seed_filter()
    for name in ACCEPTED:
        assert accept(SMILES[name]), name
    for name in NAMES:
        if name.startswith("bad_"):
            assert not accept(SMILES[name]), name
    for bad in ["", "   ", "not_a_smiles", None, 5, "[Xx]"]:
        assert accept(bad) is False
    assert accept(noncanonical(SMILES["warfarin"]))  # spelling does not matter


def test_each_filter_limit_is_the_reason_for_its_rejection():
    # Relaxing exactly one limit must admit exactly the molecule that limit rejected.
    assert default_seed_filter(max_heavy_atoms=37)(SMILES["bad_imatinib"])
    assert default_seed_filter(max_rotatable_bonds=13)(SMILES["bad_rot"])
    assert default_seed_filter(min_mw=150.0)(SMILES["bad_light"])
    assert default_seed_filter(min_mw=190.0)(SMILES["bad_caffeine"])
    assert not default_seed_filter(min_mw=190.0)(SMILES["bad_light"])
    assert default_seed_filter(allowed_atomic_numbers=(6, 7, 8, 9, 14, 16))(SMILES["bad_silicon"])
    assert default_seed_filter(max_mw=250.0)(SMILES["ibuprofen"]) and not default_seed_filter(max_mw=250.0)(SMILES["q_3OMe"])
    # Salts, radicals and explicit hydrogens have no knob: they are never acceptable.
    relaxed = default_seed_filter(min_mw=0, max_mw=1e6, max_heavy_atoms=100, max_rotatable_bonds=100)
    assert not relaxed(SMILES["bad_salt"]) and not relaxed(SMILES["bad_radical"]) and not relaxed(SMILES["bad_deuterium"])
    assert relaxed(SMILES["ibuprofen"])
    # Boundaries are inclusive.
    assert default_seed_filter(max_heavy_atoms=15)(SMILES["ibuprofen"])
    assert not default_seed_filter(max_heavy_atoms=14)(SMILES["ibuprofen"])
    # Unassigned stereocenters are fine (dataset SMILES mostly lack stereochemistry).
    assert default_seed_filter(min_mw=0)("CC(O)CC(=O)NC1CCCCC1C(=O)O")
    assert default_seed_filter()(SMILES["sertraline"]) and default_seed_filter()(SMILES["warfarin"])


def test_molecular_weight_bounds_are_inclusive():
    # Use the molecule's own computed weight as the bound: equal is accepted, one ulp outside is not.
    smiles = SMILES["ibuprofen"]
    weight = Descriptors.MolWt(Chem.MolFromSmiles(smiles))
    above, below = float(np.nextafter(weight, math.inf)), float(np.nextafter(weight, 0.0))
    assert default_seed_filter(min_mw=weight, max_mw=weight)(smiles)
    assert default_seed_filter(min_mw=weight)(smiles) and default_seed_filter(max_mw=weight)(smiles)
    assert not default_seed_filter(min_mw=above, max_mw=above + 1.0)(smiles)   # weight is one ulp under the minimum
    assert not default_seed_filter(min_mw=below - 1.0, max_mw=below)(smiles)   # weight is one ulp over the maximum


def test_default_seed_filter_validates_its_arguments():
    for kwargs in [{"min_mw": 600.0}, {"min_mw": -1}, {"max_mw": math.nan}, {"min_mw": True}, {"max_heavy_atoms": -1},
                   {"max_heavy_atoms": 3.5}, {"max_rotatable_bonds": True}, {"allowed_atomic_numbers": ()},
                   {"allowed_atomic_numbers": (1, 6)}, {"allowed_atomic_numbers": ("C",)}, {"allowed_atomic_numbers": (0,)}]:
        with pytest.raises(ValueError):
            default_seed_filter(**kwargs)


# --- seed portfolio ----------------------------------------------------------------------------------


def _admissible_pool(dataset, fraction, accept):
    """Independent re-derivation of a seed pool: sorted scores, k-th best threshold, accepted molecules only."""
    scores = sorted(e.score for e in dataset.entries)
    threshold = scores[math.ceil(round(fraction * len(scores), 9)) - 1]
    ranked = sorted(dataset.entries, key=lambda e: (e.score, e.inchikey))
    return [e for e in ranked if e.score <= threshold and accept(e.smiles)]


def _sim(a, b):
    return DataStructs.TanimotoSimilarity(FP.fingerprint(a), FP.fingerprint(b))


def _brute_force(dataset, *, n_elite, n_diverse, top_fraction, diverse_fraction, elite_cap, diverse_cap):
    accept = default_seed_filter()
    pool_a = [FP.canonical(e.smiles) for e in _admissible_pool(dataset, top_fraction, accept)]
    scaffold = lambda s: FP.scaffold(s, generic=True)  # noqa: E731
    elites, used = [], set()
    for smiles in pool_a:
        if len(elites) == n_elite:
            break
        if any(_sim(smiles, e) > elite_cap for e in elites):
            continue
        if scaffold(smiles) and scaffold(smiles) in used:
            continue
        elites.append(smiles)
        used.add(scaffold(smiles))
    pool_b = [(e, FP.canonical(e.smiles)) for e in _admissible_pool(dataset, diverse_fraction, accept)]
    pool_b = [(e, s) for e, s in pool_b if s not in elites]
    diverse = []
    while len(diverse) < n_diverse:
        chosen = elites + diverse
        best = None
        for rank, (entry, smiles) in enumerate(pool_b):
            if smiles in diverse or (scaffold(smiles) and scaffold(smiles) in used):
                continue
            nearest = max((_sim(smiles, c) for c in chosen), default=0.0)
            if nearest > diverse_cap:
                continue
            if best is None or round(nearest, 12) < best[0]:
                best = (round(nearest, 12), rank, smiles)
        if best is None:
            break
        diverse.append(best[2])
        used.add(scaffold(best[2]))
    return elites, diverse


def test_elite_seeds_are_the_best_admissible_molecules(dataset):
    portfolio = select_seed_portfolio(dataset, n_elite=3, n_diverse=0, top_fraction=0.3)
    elites = portfolio["roles"]["elite"]
    # Hand derivation (top 30% = 12 best; imatinib-like and radical rows are filtered out): q_3OMe is the best;
    # q_4OMe (0.72) and q_3Cl (0.64) are too similar to it and share its scaffold; ibuprofen is next;
    # lidocaine shares ibuprofen's generic scaffold; acyclic_a is acyclic so no scaffold can block it.
    assert [s["smiles"] for s in elites] == [canonical("q_3OMe"), canonical("ibuprofen"), canonical("acyclic_a")]
    assert [s["score"] for s in elites] == [score_of(0), score_of(2), score_of(6)]
    assert portfolio["roles"]["diverse"] == []
    for seed, name in zip(elites, ("q_3OMe", "ibuprofen", "acyclic_a")):
        assert seed["role"] == "elite" and seed["score_source"] == "dockstring_dataset"
        assert seed["inchikey"] == inchikey(SMILES[name])
        assert seed["top_fraction"] == dataset.top_fraction(seed["score"])
        assert seed["scaffold"] == FP.scaffold(SMILES[name]) and seed["generic_scaffold"] == FP.scaffold(SMILES[name], True)
    assert elites[2]["scaffold"] == "" and elites[2]["generic_scaffold"] == ""
    assert elites[0]["top_fraction"] == 1 / 40 and elites[1]["top_fraction"] == 3 / 40


def test_acyclic_molecules_are_never_blocked_by_scaffold(dataset):
    portfolio = select_seed_portfolio(dataset, n_elite=5, n_diverse=0, top_fraction=0.3)
    names = [s["smiles"] for s in portfolio["roles"]["elite"]]
    assert canonical("acyclic_a") in names and canonical("acyclic_b") in names  # two acyclic elites coexist
    assert _sim(SMILES["acyclic_a"], SMILES["acyclic_b"]) <= 0.6
    assert portfolio["warnings"] == []


def test_scaffold_rule_keeps_out_an_analog_the_similarity_cap_would_allow(dataset):
    # q_3Cl is at Tanimoto 0.64 from q_3OMe, so a 0.65 cap admits it by similarity, but it shares q_3OMe's scaffold.
    portfolio = select_seed_portfolio(dataset, n_elite=3, n_diverse=0, top_fraction=0.3, elite_max_similarity=0.65)
    smiles = [s["smiles"] for s in portfolio["roles"]["elite"]]
    assert canonical("q_3Cl") not in smiles and canonical("q_4OMe") not in smiles
    assert smiles == [canonical("q_3OMe"), canonical("ibuprofen"), canonical("acyclic_a")]


def test_diverse_seeds_never_share_a_generic_scaffold_with_an_elite_or_each_other(dataset):
    # Only these five molecules are admitted. ibuprofen is the best of them, so it is the elite (top 7.5% = 3 of 40).
    # lidocaine has ibuprofen's generic scaffold (a lone six-membered ring); trimethoprim and diclofenac share a
    # different one (two rings joined by a one-atom linker); carbamazepine has its own.
    names = ("ibuprofen", "lidocaine", "trimethoprim", "diclofenac", "carbamazepine")
    allowed = {canonical(name) for name in names}
    generic = {name: FP.scaffold(SMILES[name], generic=True) for name in names}
    assert generic["lidocaine"] == generic["ibuprofen"] and generic["trimethoprim"] == generic["diclofenac"]
    assert len({generic["ibuprofen"], generic["trimethoprim"], generic["carbamazepine"]}) == 3
    # Every pair is far below the 0.4 diverse cap, so the similarity rule excludes nobody: only scaffolds can.
    assert max(_sim(SMILES[a], SMILES[b]) for a in names for b in names if a != b) < 0.3

    portfolio = select_seed_portfolio(dataset, n_elite=1, n_diverse=4, top_fraction=0.075, diverse_fraction=1.0,
                                      accept=lambda s: FP.canonical(s) in allowed)
    assert [s["smiles"] for s in portfolio["roles"]["elite"]] == [canonical("ibuprofen")]
    # MaxMin: trimethoprim is farthest from the elite (0.09; carbamazepine 0.14, diclofenac 0.17); diclofenac is then
    # blocked by trimethoprim's scaffold and lidocaine by the elite's, leaving carbamazepine.
    assert [s["smiles"] for s in portfolio["roles"]["diverse"]] == [canonical("trimethoprim"), canonical("carbamazepine")]
    assert len(portfolio["warnings"]) == 1 and "only 2 of 4 requested diverse seeds" in portfolio["warnings"][0]


def test_one_molecule_listed_twice_is_never_picked_twice(tmp_path):
    # No similarity or scaffold rule can stop the second copy: at a cap of 1.0 its similarity of 1.0 passes, and an
    # acyclic molecule has no scaffold to collide on. Only the duplicate guard keeps it out.
    original = SMILES["acyclic_a"]
    respelled = "CC(C)(C)C(=O)NC(C)(C)C(=O)NC(C)(C)C(=O)OCC"
    assert FP.canonical(original) == FP.canonical(respelled) and FP.scaffold(original, generic=True) == ""
    rows = [(inchikey(original), original, -12.0), (inchikey(original), respelled, -11.5),
            (inchikey(SMILES["acyclic_b"]), SMILES["acyclic_b"], -11.0)]
    path = tmp_path / "twice.tsv"
    path.write_text("inchikey\tsmiles\tF2\n" + "\n".join("\t".join(map(str, row)) for row in rows) + "\n")
    twice = DockstringDataset.load(path)

    elites = select_seed_portfolio(twice, n_elite=3, n_diverse=0, top_fraction=1.0, elite_max_similarity=1.0)
    assert [s["smiles"] for s in elites["roles"]["elite"]] == [canonical("acyclic_a"), canonical("acyclic_b")]
    assert "only 2 of 3 requested elite seeds" in elites["warnings"][0]
    diverse = select_seed_portfolio(twice, n_elite=0, n_diverse=3, diverse_fraction=1.0, diverse_max_similarity=1.0)
    assert [s["smiles"] for s in diverse["roles"]["diverse"]] == [canonical("acyclic_a"), canonical("acyclic_b")]
    assert "only 2 of 3 requested diverse seeds" in diverse["warnings"][0]
    # A molecule already chosen as an elite is not offered again as a diverse seed either.
    both = select_seed_portfolio(twice, n_elite=1, n_diverse=2, top_fraction=1.0, diverse_fraction=1.0,
                                 elite_max_similarity=1.0, diverse_max_similarity=1.0)
    assert [s["smiles"] for s in both["roles"]["elite"] + both["roles"]["diverse"]] == [
        canonical("acyclic_a"), canonical("acyclic_b")]


def test_elite_similarity_cap_is_inclusive_at_the_boundary(dataset):
    # ibuprofen is the second elite at a 0.6 cap; set the cap to exactly its similarity to q_3OMe, then just below.
    similarity = max_similarity(FP.fingerprint(SMILES["q_3OMe"]), [FP.fingerprint(SMILES["ibuprofen"])])
    assert 0 < similarity < 0.6

    def elites(cap):
        portfolio = select_seed_portfolio(dataset, n_elite=2, n_diverse=0, top_fraction=0.3, elite_max_similarity=cap)
        return [s["smiles"] for s in portfolio["roles"]["elite"]]

    assert elites(similarity) == [canonical("q_3OMe"), canonical("ibuprofen")]           # equal is allowed
    assert canonical("ibuprofen") not in elites(float(np.nextafter(similarity, 0.0)))    # strictly above is rejected


def test_diverse_similarity_cap_is_inclusive_at_the_boundary(dataset):
    portfolio = select_seed_portfolio(dataset, n_elite=1, n_diverse=1, top_fraction=0.3, diverse_fraction=1.0,
                                      diverse_max_similarity=1.0)
    elite, pick = portfolio["roles"]["elite"][0]["smiles"], portfolio["roles"]["diverse"][0]["smiles"]
    nearest = max_similarity(FP.fingerprint(pick), [FP.fingerprint(elite)])  # the smallest similarity on offer

    def diverse(cap):
        result = select_seed_portfolio(dataset, n_elite=1, n_diverse=1, top_fraction=0.3, diverse_fraction=1.0,
                                       diverse_max_similarity=cap)
        return [s["smiles"] for s in result["roles"]["diverse"]], result["warnings"]

    assert diverse(nearest) == ([pick], [])
    seeds, warnings = diverse(float(np.nextafter(nearest, 0.0)))
    assert seeds == [] and len(warnings) == 1 and "requested diverse seeds" in warnings[0]


def test_portfolio_matches_an_independent_brute_force(dataset):
    for params in [dict(n_elite=3, n_diverse=4, top_fraction=0.3, diverse_fraction=0.9, elite_cap=0.6, diverse_cap=0.4),
                   dict(n_elite=2, n_diverse=6, top_fraction=0.2, diverse_fraction=1.0, elite_cap=0.5, diverse_cap=0.3),
                   dict(n_elite=0, n_diverse=5, top_fraction=0.5, diverse_fraction=0.6, elite_cap=0.6, diverse_cap=0.5)]:
        portfolio = select_seed_portfolio(
            dataset, n_elite=params["n_elite"], n_diverse=params["n_diverse"], top_fraction=params["top_fraction"],
            diverse_fraction=params["diverse_fraction"], elite_max_similarity=params["elite_cap"],
            diverse_max_similarity=params["diverse_cap"])
        elites, diverse = _brute_force(dataset, **params)
        assert [s["smiles"] for s in portfolio["roles"]["elite"]] == elites
        assert [s["smiles"] for s in portfolio["roles"]["diverse"]] == diverse
        assert len(portfolio["roles"]["diverse"]) > 0


def test_constraints_hold_among_all_returned_seeds(dataset):
    portfolio = select_seed_portfolio(dataset, n_elite=3, n_diverse=5, top_fraction=0.3, diverse_fraction=1.0)
    elites, diverse = portfolio["roles"]["elite"], portfolio["roles"]["diverse"]
    assert len(elites) == 3 and len(diverse) >= 3
    for i, a in enumerate(elites):
        for b in elites[:i]:
            assert _sim(a["smiles"], b["smiles"]) <= 0.6
    chosen = []
    for seed in elites + diverse:
        if seed["role"] == "diverse":
            assert max(_sim(seed["smiles"], c) for c in chosen) <= 0.4
        chosen.append(seed["smiles"])
    generic = [s["generic_scaffold"] for s in elites + diverse if s["generic_scaffold"]]
    assert len(generic) == len(set(generic))
    smiles = [s["smiles"] for s in elites + diverse]
    assert len(smiles) == len(set(smiles))
    accept = default_seed_filter()
    assert all(accept(s) for s in smiles)
    # Seeds never include rejected molecules even though they score well (bad_imatinib is the 4th best).
    assert canonical("q_3OMe") == smiles[0]


def test_first_diverse_seed_is_farthest_from_elites_with_ties_to_better_score(dataset):
    portfolio = select_seed_portfolio(dataset, n_elite=1, n_diverse=1, top_fraction=0.3, diverse_fraction=1.0,
                                      diverse_max_similarity=1.0)
    elite = portfolio["roles"]["elite"][0]["smiles"]
    pick = portfolio["roles"]["diverse"][0]["smiles"]
    admissible = [FP.canonical(e.smiles) for e in _admissible_pool(dataset, 1.0, default_seed_filter())]
    lowest = min(_sim(c, elite) for c in admissible if c != elite and FP.scaffold(c, True) != FP.scaffold(elite, True))
    assert _sim(pick, elite) == pytest.approx(lowest)
    tied = [c for c in admissible if c != elite and FP.scaffold(c, True) != FP.scaffold(elite, True)
            and round(_sim(c, elite), 12) == round(lowest, 12)]
    assert pick == tied[0]  # admissible is best-first, so the first tied molecule is the better-scoring one


def test_portfolio_without_elites_starts_diverse_walk_from_the_best_molecule(dataset):
    portfolio = select_seed_portfolio(dataset, n_elite=0, n_diverse=2, diverse_fraction=0.5)
    assert portfolio["roles"]["elite"] == []
    assert portfolio["roles"]["diverse"][0]["smiles"] == canonical("q_3OMe")  # empty chosen set: all tie, best score wins
    assert portfolio["warnings"] == []


def test_portfolio_is_deterministic_and_independent_of_file_order(dataset, tmp_path):
    first = select_seed_portfolio(dataset, n_elite=3, n_diverse=4, top_fraction=0.3, diverse_fraction=0.9)
    assert select_seed_portfolio(dataset, n_elite=3, n_diverse=4, top_fraction=0.3, diverse_fraction=0.9) == first
    reordered = DockstringDataset.load(build_dataset_file(tmp_path / "reversed.tsv", order=FILE_ORDER[::-1]))
    second = select_seed_portfolio(reordered, n_elite=3, n_diverse=4, top_fraction=0.3, diverse_fraction=0.9)
    assert second["roles"] == first["roles"]
    assert second["dataset"]["file_sha256"] != first["dataset"]["file_sha256"]  # only the provenance differs
    assert json.dumps(first, allow_nan=False, sort_keys=True)


def test_portfolio_report_shape_and_pools(dataset):
    portfolio = select_seed_portfolio(dataset, n_elite=2, n_diverse=2, top_fraction=0.3, diverse_fraction=0.5)
    assert set(portfolio) == {"schema_version", "target", "roles", "parameters", "pools", "dataset", "warnings"}
    assert portfolio["schema_version"] == 1 and portfolio["target"] == "F2"
    assert portfolio["dataset"] == dataset.signature()
    assert portfolio["parameters"] == {
        "n_elite": 2, "n_diverse": 2, "top_fraction": 0.3, "diverse_fraction": 0.5, "max_pool": 2000,
        "elite_max_similarity": 0.6, "diverse_max_similarity": 0.4, "accept": "default_seed_filter",
        "fingerprint": FP.signature()}
    # Pool thresholds are the k-th best dataset scores; the pools hold only accepted molecules at or below them.
    assert portfolio["pools"]["elite"] == {"score_threshold": score_of(11), "size": 10}      # 12 best minus 2 rejected
    assert portfolio["pools"]["diverse"] == {"score_threshold": score_of(19), "size": 17}    # 20 best minus 3 rejected
    custom = select_seed_portfolio(dataset, n_elite=1, n_diverse=0, accept=lambda s: True)
    assert custom["parameters"]["accept"] == "custom"


def test_max_pool_bounds_the_candidate_pools(dataset):
    portfolio = select_seed_portfolio(dataset, n_elite=3, n_diverse=0, top_fraction=1.0, max_pool=2)
    assert portfolio["pools"]["elite"]["size"] == 2
    assert [s["smiles"] for s in portfolio["roles"]["elite"]] == [canonical("q_3OMe")]  # q_4OMe is the 2nd of the pool
    assert len(portfolio["warnings"]) == 1 and "only 1 of 3" in portfolio["warnings"][0]


def test_fewer_seeds_than_requested_returns_what_exists_with_a_warning(dataset):
    portfolio = select_seed_portfolio(dataset, n_elite=8, n_diverse=0, top_fraction=0.3)
    # Pool of 10; the similarity/scaffold rules leave fewer than 8. Thresholds are not relaxed to fill the quota.
    elites = portfolio["roles"]["elite"]
    assert 1 <= len(elites) < 8
    assert len(portfolio["warnings"]) == 1
    assert portfolio["warnings"][0].startswith(f"only {len(elites)} of 8 requested elite seeds")
    strict = select_seed_portfolio(dataset, n_elite=0, n_diverse=5, diverse_fraction=1.0, diverse_max_similarity=0.01)
    assert len(strict["roles"]["diverse"]) < 5
    assert any("requested diverse seeds" in w for w in strict["warnings"])
    # A custom filter that accepts nothing yields no seeds, not an error.
    empty = select_seed_portfolio(dataset, n_elite=2, n_diverse=2, accept=lambda s: False)
    assert empty["roles"] == {"elite": [], "diverse": []} and len(empty["warnings"]) == 2


def test_custom_filter_approving_unparseable_input_is_reported_not_crashed(tmp_path):
    lines = ["inchikey\tsmiles\tF2", "AAAAAAAAAAAAAA-BBBBBBBBBB-N\tnot_a_smiles\t-12.0",
             f"{inchikey(SMILES['ibuprofen'])}\t{SMILES['ibuprofen']}\t-11.0"]
    path = tmp_path / "broken.tsv"
    path.write_text("\n".join(lines) + "\n")
    portfolio = select_seed_portfolio(DockstringDataset.load(path), n_elite=1, n_diverse=0, top_fraction=1.0,
                                      accept=lambda s: True)
    assert [s["smiles"] for s in portfolio["roles"]["elite"]] == [canonical("ibuprofen")]
    assert any("could not be parsed" in w for w in portfolio["warnings"])


def test_portfolio_argument_validation(dataset):
    bad_arguments = [{"n_elite": -1}, {"n_diverse": -1}, {"n_elite": True}, {"n_diverse": 2.0}, {"top_fraction": 0},
                     {"top_fraction": 1.01}, {"diverse_fraction": 0.0}, {"diverse_fraction": math.nan},
                     {"elite_max_similarity": 0}, {"elite_max_similarity": 1.5}, {"diverse_max_similarity": -0.1},
                     {"diverse_max_similarity": True}, {"max_pool": 0}, {"max_pool": 1.5}]
    for kwargs in bad_arguments:
        with pytest.raises(ValueError):
            select_seed_portfolio(dataset, **kwargs)
    # Zero seeds is a legal request.
    assert select_seed_portfolio(dataset, n_elite=0, n_diverse=0)["roles"] == {"elite": [], "diverse": []}


def test_portfolio_uses_the_supplied_fingerprinter(dataset):
    coarse = Fingerprinter(FingerprintSpec(radius=1, bits=128))
    portfolio = select_seed_portfolio(dataset, coarse, n_elite=2, n_diverse=0, top_fraction=0.3)
    assert portfolio["parameters"]["fingerprint"] == coarse.signature()


# --- compare_scores ----------------------------------------------------------------------------------


def test_compare_scores_hand_computed():
    local = [-9.0, -8.0, -10.0, -7.5]
    reference = [-9.5, -8.0, -9.0, -7.0]
    stats = compare_scores(local, reference)
    # deviations local - reference: +0.5, 0, -1.0, -0.5
    assert stats["n"] == 4
    assert stats["mae"] == pytest.approx(0.5)
    assert stats["bias"] == pytest.approx(-0.25)
    assert stats["rmse"] == pytest.approx(math.sqrt(0.375))
    assert stats["max_abs_deviation"] == 1.0
    assert stats["within_0_5"] == 0.75 and stats["within_1_0"] == 1.0   # |0.5| counts as within 0.5
    # r2 = 1 - SS_res / SS_tot, SS_tot around the reference mean -8.375: 3.6875; SS_res = 1.5
    assert stats["r2"] == pytest.approx(1 - 1.5 / 3.6875)
    assert stats["pearson"] == pytest.approx(float(np.corrcoef(local, reference)[0, 1]), abs=1e-12)
    # Ranks: local [1,2,0,3], reference [0,2,1,3] -> sum d^2 = 2 -> rho = 1 - 6*2 / (4 * 15) = 0.8
    assert stats["spearman"] == pytest.approx(0.8)
    assert json.dumps(stats, allow_nan=False)


def test_compare_scores_perfect_agreement_and_bias_sign():
    perfect = compare_scores([-9.0, -8.0, -7.0], [-9.0, -8.0, -7.0])
    assert perfect["mae"] == perfect["rmse"] == perfect["bias"] == perfect["max_abs_deviation"] == 0.0
    assert perfect["pearson"] == perfect["spearman"] == perfect["r2"] == 1.0 and perfect["within_0_5"] == 1.0
    # Local scores uniformly more negative (more favorable) than the reference: negative bias.
    shifted = compare_scores([-10.0, -9.0, -8.0], [-9.0, -8.0, -7.0])
    assert shifted["bias"] == -1.0 and shifted["mae"] == 1.0 and shifted["pearson"] == pytest.approx(1.0)
    assert shifted["r2"] == pytest.approx(1 - 3.0 / 2.0)  # a constant offset still ruins r2: SS_res 3, SS_tot 2
    assert shifted["within_1_0"] == 1.0 and shifted["within_0_5"] == 0.0


def test_compare_scores_counts_float_noise_as_exactly_on_the_bound():
    # -7.8 - -8.3 is 0.5000000000000009 and -7.8 - -8.8 is 1.0000000000000009 in binary floating point, although both
    # are exactly 0.5 and 1.0 in decimal; a deviation "of exactly 0.5" must count as within 0.5.
    local = [-7.8, -7.8, -7.3, -9.0]
    reference = [-8.3, -8.8, -8.3, -9.0]
    assert abs(local[0] - reference[0]) > 0.5 and abs(local[1] - reference[1]) > 1.0
    assert abs(local[2] - reference[2]) > 1.0
    stats = compare_scores(local, reference)
    assert stats["within_0_5"] == 0.5     # only the 0.5 and the 0 deviations
    assert stats["within_1_0"] == 1.0     # the three noisy values land on the bound and still count
    # The slack is for noise only: a deviation that really exceeds the bound is not counted.
    beyond = compare_scores([-8.0, -8.0], [-8.50001, -9.00001])
    assert beyond["within_0_5"] == 0.0 and beyond["within_1_0"] == 0.5


def test_compare_scores_ties_and_degenerate_inputs():
    tied = compare_scores([1.0, 1.0, 2.0], [1.0, 2.0, 3.0])
    # Average ranks local [0.5, 0.5, 2], reference [0, 1, 2]: covariance 1.5, variances 1.5 and 2.
    assert tied["spearman"] == pytest.approx(1.5 / math.sqrt(3.0))
    constant = compare_scores([-9.0, -8.0, -7.0], [-8.0, -8.0, -8.0])
    assert constant["pearson"] is None and constant["spearman"] is None and constant["r2"] is None
    assert constant["mae"] == pytest.approx(2 / 3)
    flat_local = compare_scores([-8.0, -8.0, -8.0], [-9.0, -8.0, -7.0])
    assert flat_local["pearson"] is None and flat_local["spearman"] is None and flat_local["r2"] is not None
    two = compare_scores([-9.0, -8.0], [-9.5, -7.0])
    assert two["n"] == 2 and two["mae"] == 0.75
    assert two["pearson"] is None and two["spearman"] is None and two["r2"] is None
    empty = compare_scores([], [])
    assert empty["n"] == 0 and all(v is None for k, v in empty.items() if k != "n")
    assert json.dumps(empty, allow_nan=False)
    assert compare_scores(np.array([-9.0, -8.0, -7.0]), (-9.0, -8.5, -7.0))["n"] == 3  # arrays and tuples are fine


def test_compare_scores_rejects_bad_input():
    with pytest.raises(ValueError, match="same length"):
        compare_scores([-9.0, -8.0], [-9.0])
    for bad in ([math.nan], [math.inf], [True], ["-9"], [None]):
        with pytest.raises(ValueError):
            compare_scores(bad, [-9.0])
        with pytest.raises(ValueError):
            compare_scores([-9.0], bad)
    for bad in ("-9.0", 5, None):
        with pytest.raises(ValueError):
            compare_scores(bad, [-9.0])


# --- verify_against_dataset --------------------------------------------------------------------------


class FakeDocker:
    """Docks by looking the molecule up in the dataset and adding a fixed offset: no DOCKSTRING needed."""

    def __init__(self, dataset, offset=0.5, fail=lambda call: False, signature=None):
        self.dataset, self.offset, self.fail = dataset, offset, fail
        self.signature = signature if signature is not None else {"backend": "fake_docker", "target": "F2"}
        self.calls = []

    def dock(self, canonical_smiles, workdir):
        self.calls.append((canonical_smiles, workdir))
        assert workdir.is_dir()
        if self.fail(len(self.calls)):
            raise RuntimeError("worker crashed")
        score = self.dataset.lookup(canonical_smiles).score + self.offset
        return {"measurement": {"score": score, "endpoint": "F2_docking_score", "units": "kcal/mol",
                                "direction": "minimize"}, "artifacts": {}}


def test_verify_reproduces_a_constant_offset_exactly(dataset, tmp_path):
    docker = FakeDocker(dataset, offset=0.5)
    result = verify_against_dataset(docker, dataset, n=8, rng_seed=1, workdir=tmp_path / "work")
    assert (result["n_requested"], result["n_docked"], result["n_failed"]) == (8, 8, 0)
    assert result["failures"] == [] and result["rng_seed"] == 1
    stats = result["stats"]
    assert stats["n"] == 8 and stats["bias"] == pytest.approx(0.5) and stats["mae"] == pytest.approx(0.5)
    assert stats["within_0_5"] == 1.0 and stats["pearson"] == pytest.approx(1.0)
    for pair in result["pairs"]:
        assert pair["local_score"] == pytest.approx(pair["dataset_score"] + 0.5)
        assert dataset.lookup(pair["smiles"]).inchikey == pair["inchikey"]
    # Only accepted molecules are docked, canonical SMILES are passed, and each gets its own existing directory.
    accept = default_seed_filter()
    assert all(accept(smiles) and smiles == FP.canonical(smiles) for smiles, _ in docker.calls)
    assert len({str(workdir) for _, workdir in docker.calls}) == 8
    assert all(workdir.parent == tmp_path / "work" for _, workdir in docker.calls)
    assert result["docker_signature"] == {"backend": "fake_docker", "target": "F2"}
    assert result["dataset"] == dataset.signature()
    assert "8 of 8" in result["interpretation"] and "seed 974528263" in result["interpretation"]
    assert json.dumps(result, allow_nan=False)


def test_verify_sampling_is_deterministic_and_seed_dependent(dataset, tmp_path):
    def sample(seed, folder):
        result = verify_against_dataset(FakeDocker(dataset), dataset, n=6, rng_seed=seed, workdir=tmp_path / folder)
        return [p["smiles"] for p in result["pairs"]]

    assert sample(0, "a") == sample(0, "b")
    assert sample(0, "c") != sample(1, "d")
    assert len(set(sample(2, "e"))) == 6  # sampled without replacement


def test_verify_records_failures_without_raising(dataset, tmp_path):
    docker = FakeDocker(dataset, fail=lambda call: call % 2 == 0)
    result = verify_against_dataset(docker, dataset, n=6, workdir=tmp_path)
    assert (result["n_requested"], result["n_docked"], result["n_failed"]) == (6, 3, 3)
    assert [f["error_type"] for f in result["failures"]] == ["RuntimeError"] * 3
    assert all(set(f) == {"smiles", "error_type"} for f in result["failures"])  # no message text leaks through
    assert result["stats"]["n"] == 3
    assert "3 of 6" in result["interpretation"] and "3 failed" in result["interpretation"]


def test_verify_when_every_docking_fails(dataset, tmp_path):
    result = verify_against_dataset(FakeDocker(dataset, fail=lambda call: True), dataset, n=4, workdir=tmp_path)
    assert (result["n_docked"], result["n_failed"], result["stats"], result["pairs"]) == (0, 4, None, [])
    assert "No sampled dataset molecule could be docked" in result["interpretation"]
    assert json.dumps(result, allow_nan=False)


def test_verify_does_not_swallow_interrupts(dataset, tmp_path):
    class Interrupted(FakeDocker):
        def dock(self, canonical_smiles, workdir):
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        verify_against_dataset(Interrupted(dataset), dataset, n=2, workdir=tmp_path)


def test_verify_rejects_incompatible_measurements(dataset, tmp_path):
    class Odd(FakeDocker):
        def dock(self, canonical_smiles, workdir):
            call = len(self.calls)
            self.calls.append(canonical_smiles)
            base = {"score": -9.0, "endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize"}
            return {"measurement": [{**base, "units": "pIC50"}, {**base, "direction": "maximize"},
                                    {**base, "endpoint": "F10_docking_score"}, {**base, "score": math.nan},
                                    {**base, "score": True}, "garbage", base][call]}

    result = verify_against_dataset(Odd(dataset), dataset, n=7, workdir=tmp_path)
    assert result["n_docked"] == 1 and result["n_failed"] == 6
    assert {f["error_type"] for f in result["failures"]} == {"IncompatibleMeasurement"}


@pytest.mark.parametrize("omitted", ["endpoint", "units", "direction"])
def test_verify_treats_a_measurement_missing_endpoint_units_or_direction_as_a_failure(dataset, tmp_path, omitted):
    # A bare number says nothing about what it measures, so it must not be compared with a dataset score. Each of the
    # three fields is required on its own: the molecule docked with a complete measurement is the control.
    complete = {"score": -9.0, "endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize"}

    class Sloppy(FakeDocker):
        def dock(self, canonical_smiles, workdir):
            self.calls.append(canonical_smiles)
            measurement = dict(complete)
            if len(self.calls) % 2 == 0:  # every second molecule is missing the field
                del measurement[omitted]
            return {"measurement": measurement}

    result = verify_against_dataset(Sloppy(dataset), dataset, n=6, workdir=tmp_path)
    assert (result["n_docked"], result["n_failed"]) == (3, 3)
    assert [f["error_type"] for f in result["failures"]] == ["IncompatibleMeasurement"] * 3
    assert all(set(f) == {"smiles", "error_type"} for f in result["failures"])
    # Nothing but complete measurements reached the statistics.
    assert len(result["pairs"]) == 3 and all(pair["local_score"] == -9.0 for pair in result["pairs"])
    # Present-but-empty is no better than absent.
    class Blank(FakeDocker):
        def dock(self, canonical_smiles, workdir):
            return {"measurement": {**complete, omitted: ""}}

    blank = verify_against_dataset(Blank(dataset), dataset, n=2, workdir=tmp_path / "blank")
    assert (blank["n_docked"], blank["n_failed"]) == (0, 2)


def test_verify_refuses_a_docker_for_another_target(dataset, tmp_path):
    docker = FakeDocker(dataset, signature={"backend": "fake", "target": "F10"})
    with pytest.raises(ValueError, match="target"):
        verify_against_dataset(docker, dataset, n=2, workdir=tmp_path)
    assert docker.calls == []
    # A docker that declares nothing cannot be checked and is allowed.
    assert verify_against_dataset(FakeDocker(dataset, signature={}), dataset, n=2, workdir=tmp_path)["n_docked"] == 2


def test_verify_signature_is_made_json_safe(dataset, tmp_path):
    bad = FakeDocker(dataset, signature={"nan": math.nan})
    result = verify_against_dataset(bad, dataset, n=1, workdir=tmp_path / "a")
    assert result["docker_signature"] == {"error": "signature_not_json_serializable"}
    json.dumps(result, allow_nan=False)

    class Bare:  # a docker with no signature attribute at all (its measurements still state what they are)
        def dock(self, canonical_smiles, workdir):
            return {"measurement": {"score": -9.0, "endpoint": "F2_docking_score", "units": "kcal/mol",
                                    "direction": "minimize"}}

    result = verify_against_dataset(Bare(), dataset, n=1, workdir=tmp_path / "b")
    assert result["docker_signature"] is None and result["n_docked"] == 1


def test_verify_with_fewer_accepted_molecules_than_requested(dataset, tmp_path):
    only_three = lambda s: s in {file_smiles(i) for i in (0, 2, 4)}  # noqa: E731
    result = verify_against_dataset(FakeDocker(dataset), dataset, n=10, workdir=tmp_path, accept=only_three)
    assert (result["n_requested"], result["n_docked"]) == (10, 3)
    assert "Only 3 accepted dataset molecules were available" in result["interpretation"]


def test_verify_argument_validation(dataset, tmp_path):
    for kwargs in [{"n": 0}, {"n": -1}, {"n": 1.5}, {"n": True}, {"rng_seed": "0"}, {"rng_seed": 1.0}]:
        with pytest.raises(ValueError):
            verify_against_dataset(FakeDocker(dataset), dataset, workdir=tmp_path, **kwargs)


def test_interpretation_labels_agreement_honestly(dataset, tmp_path):
    close = verify_against_dataset(FakeDocker(dataset, offset=0.1), dataset, n=4, workdir=tmp_path / "a")
    weak = verify_against_dataset(FakeDocker(dataset, offset=-2.0), dataset, n=4, workdir=tmp_path / "b")
    assert "close agreement" in close["interpretation"] and "weak agreement" in weak["interpretation"]
    assert "bias -2.00" in weak["interpretation"] and "not a statistical test" in weak["interpretation"]
    tiny = verify_against_dataset(FakeDocker(dataset), dataset, n=2, workdir=tmp_path / "c")
    assert "Too few docked molecules" in tiny["interpretation"]


# --- default_dataset_path / download_dataset -----------------------------------------------------------


def test_default_dataset_path_requires_dockstring(monkeypatch):
    monkeypatch.setitem(sys.modules, "dockstring", None)
    monkeypatch.setitem(sys.modules, "dockstring.utils", None)
    with pytest.raises(DatasetUnavailable, match="pass the dataset path explicitly"):
        default_dataset_path()
    with pytest.raises(DatasetUnavailable):
        DockstringDataset.load()


def test_default_dataset_path_uses_dockstrings_own_location(monkeypatch, tmp_path):
    fake_utils = types.ModuleType("dockstring.utils")
    fake_utils.get_dataset_path = lambda: tmp_path / "resources" / "dataset" / "dockstring-dataset.tsv"
    monkeypatch.setitem(sys.modules, "dockstring", types.ModuleType("dockstring"))
    monkeypatch.setitem(sys.modules, "dockstring.utils", fake_utils)
    assert default_dataset_path() == tmp_path / "resources" / "dataset" / "dockstring-dataset.tsv"
    with pytest.raises(DatasetUnavailable, match="not found"):  # located but absent: still no implicit download
        DockstringDataset.load()


def _forbid_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(dd.urllib.request, "urlopen", refuse)


def test_download_requires_explicit_confirmation(monkeypatch, tmp_path):
    _forbid_network(monkeypatch)
    for kwargs in [{}, {"confirm": False}, {"confirm": 1}, {"confirm": "yes"}, {"confirm": None}]:
        with pytest.raises(ValueError, match="confirm=True"):
            download_dataset(tmp_path / "x.tsv", **kwargs)
    assert list(tmp_path.iterdir()) == []


def test_download_writes_atomically_after_checking_the_header(monkeypatch, tmp_path, tsv):
    requested = []
    payload = tsv.read_bytes()

    def fake_urlopen(url, timeout=None):
        requested.append(url)
        return io.BytesIO(payload)

    monkeypatch.setattr(dd.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setitem(sys.modules, "dockstring", None)
    monkeypatch.setitem(sys.modules, "dockstring.dataset", None)
    target = tmp_path / "nested" / "dockstring-dataset.tsv"
    assert download_dataset(target, confirm=True) == target
    assert target.read_bytes() == payload and requested == [DATASET_URL]
    assert [p.name for p in target.parent.iterdir()] == ["dockstring-dataset.tsv"]  # no temp file left behind


def test_download_prefers_the_library_url_but_only_over_https(monkeypatch, tmp_path, tsv):
    requested = []

    monkeypatch.setattr(dd.urllib.request, "urlopen", lambda url, timeout=None: requested.append(url) or io.BytesIO(tsv.read_bytes()))
    fake = types.ModuleType("dockstring.dataset")
    monkeypatch.setitem(sys.modules, "dockstring", types.ModuleType("dockstring"))
    monkeypatch.setitem(sys.modules, "dockstring.dataset", fake)
    fake.DATASET_URL = "https://example.org/dockstring.tsv"
    download_dataset(tmp_path / "a.tsv", confirm=True)
    fake.DATASET_URL = "http://example.org/insecure.tsv"
    download_dataset(tmp_path / "b.tsv", confirm=True)
    fake.DATASET_URL = "file:///etc/passwd"
    download_dataset(tmp_path / "c.tsv", confirm=True)
    del fake.DATASET_URL
    download_dataset(tmp_path / "d.tsv", confirm=True)
    assert requested == ["https://example.org/dockstring.tsv", DATASET_URL, DATASET_URL, DATASET_URL]


def test_download_does_not_install_a_non_dataset_file(monkeypatch, tmp_path):
    monkeypatch.setattr(dd.urllib.request, "urlopen", lambda url, timeout=None: io.BytesIO(b"<html>Not Found</html>\n"))
    target = tmp_path / "dockstring-dataset.tsv"
    with pytest.raises(DatasetUnavailable, match="does not look like"):
        download_dataset(target, confirm=True)
    assert list(tmp_path.iterdir()) == []


def test_download_network_failure_propagates_and_leaves_nothing_behind(monkeypatch, tmp_path):
    def fail(url, timeout=None):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(dd.urllib.request, "urlopen", fail)
    monkeypatch.setitem(sys.modules, "dockstring", None)
    monkeypatch.setitem(sys.modules, "dockstring.dataset", None)
    target = tmp_path / "dockstring-dataset.tsv"
    target.write_text("existing")
    with pytest.raises(urllib.error.URLError):
        download_dataset(target, confirm=True)
    assert target.read_text() == "existing" and [p.name for p in tmp_path.iterdir()] == ["dockstring-dataset.tsv"]
