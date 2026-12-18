"""The read-only SQLite bridge, plus the analyze command and file output that sit on top of it."""
import argparse
import csv
import hashlib
import itertools
import json
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

from rdkit import DataStructs
import pytest

import docking_selection.bridge as bridge
from docking_selection.analysis import AnalysisConfig, analyze_round, write_round_analysis
from docking_selection.bridge import RunData, add_cli_arguments, open_readonly, read_run, run_cli
from docking_selection.fingerprints import Fingerprinter
from docking_selection.ranking import DockedRecord, EliteConfig

FP = Fingerprinter()

# Real molecules (the A_* pair are close analogs).
SEED_SMILES = "COc1ccc(cc1)C(=O)Nc1ccccc1"
SEED_B_SMILES = "CC(C)Cc1ccc(cc1)C(C)C(=O)O"
A = "COc1ccc(cc1)C(=O)Nc1ccc(Cl)cc1"
A_F = "COc1ccc(cc1)C(=O)Nc1ccc(F)cc1"
SULFONAMIDE = "Cc1ccc(cc1)S(=O)(=O)Nc1ccccc1"
CAFFEINE = "Cn1cnc2c1c(=O)n(C)c(=O)n2C"
INDOLE_ACID = "OC(=O)CCc1c[nH]c2ccccc12"
PHENANTHRENE = "c1ccc2c(c1)ccc1ccccc12"
SULFONYL_LACTAM = "O=C1CCCN1c1ccc(cc1)S(N)(=O)=O"
RUN_ID = "ledger_run"

# The controller's own schema, copied so the fixture is a true ledger.
DDL = """
CREATE TABLE IF NOT EXISTS run (id INTEGER PRIMARY KEY CHECK(id=1), manifest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rounds (
    id INTEGER PRIMARY KEY, config TEXT NOT NULL, status TEXT NOT NULL,
    started TEXT NOT NULL, updated TEXT NOT NULL, summary TEXT);
CREATE TABLE IF NOT EXISTS stages (
    round_id INTEGER NOT NULL, name TEXT NOT NULL, status TEXT NOT NULL,
    payload TEXT, updated TEXT NOT NULL, PRIMARY KEY(round_id,name));
CREATE TABLE IF NOT EXISTS molecules (
    id TEXT PRIMARY KEY, first_round INTEGER NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attempts (
    cache_key TEXT PRIMARY KEY, round_id INTEGER NOT NULL, candidate_id TEXT NOT NULL,
    status TEXT NOT NULL, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, round_id INTEGER NOT NULL,
    timestamp TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
"""


def enc(value):
    return json.dumps(value, sort_keys=True)


def canon(smiles):
    return FP.canonical(smiles)


def tanimoto(a, b):
    return DataStructs.TanimotoSimilarity(FP.fingerprint(a), FP.fingerprint(b))


def mol_id(smiles):
    """The controller's molecule_id convention, recomputed here so ids look real."""
    return "mol_" + hashlib.sha256(enc(canon(smiles)).encode()).hexdigest()[:24]


class Ledger:
    """Write a controller-shaped run ledger (WAL mode, Row factory, like ExperimentStore)."""

    def __init__(self, path):
        self.path = Path(path)
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(DDL)

    def manifest(self, *, predictor_synthetic=False, docker_synthetic=False, target="F2"):
        components = {name: {"backend": name} for name in ("generator", "chemistry", "selector")}
        components["predictor"] = {"backend": "p", "is_synthetic": predictor_synthetic}
        components["docker"] = {"backend": "d", "is_synthetic": docker_synthetic}
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO run VALUES (1,?)", (enc(
                {"schema_version": 1, "target": target, "docking_budget": 10, "components": components}),))

    def round(self, rid, status="completed", summary=None, **config):
        """``summary`` is stored as given when it is text (so a test can store broken JSON), else encoded."""
        body = {"run_id": RUN_ID, "round_id": rid, "target": "F2", "docking_budget": 10, "seeds": [], **config}
        stored = summary if summary is None or isinstance(summary, str) else enc(summary)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO rounds VALUES (?,?,?,?,?,?)",
                            (rid, enc(body), status, "t0", "t1", stored))

    def stage(self, rid, name, status, payload):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO stages VALUES (?,?,?,?,?)", (rid, name, status, enc(payload), "t"))

    def molecule(self, rid, row):
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO molecules VALUES (?,?,?)", (row["candidate_id"], rid, enc(row)))

    def attempt(self, rid, cid, smiles, status="completed", score=None, key=None, measurement="auto", **extra):
        if measurement == "auto":
            measurement = None if score is None else {
                "score": score, "endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize"}
        payload = {"candidate_id": cid, "canonical_smiles": canon(smiles), "round_id": rid, "status": status,
                   "measurement": measurement, "artifacts": {}, "started_at": "t0", **extra}
        if status == "failed":
            payload["error_type"] = "RuntimeError"
        with self.db:
            count = self.db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
            self.db.execute("INSERT INTO attempts VALUES (?,?,?,?,?)",
                            (key or f"key_{count + 1}", rid, cid, status, enc(payload)))
        return payload

    def close(self):
        self.db.close()


def screening_row(number, smiles, *, parent=None, status="eligible", eligible=True, reasons=()):
    canonical = canon(smiles)
    return {"proposal_id": f"proposal_{number:04d}", "proposal": {"smiles": smiles, "parent_id": parent,
                                                                 "hypothesis": "h"},
            "candidate_id": mol_id(smiles), "canonical_smiles": canonical, "eligible": eligible, "status": status,
            "reasons": list(reasons), "properties": {"MolWt": 300.0}}


def prediction(score):
    return {"score": score, "endpoint": "F2_docking_score", "units": "kcal/mol", "direction": "minimize"}


def designer(rid, seed_id, mode, smiles_list):
    return {"round_id": rid, "seed_id": seed_id, "mode": mode,
            "candidates": [{"smiles": canon(s), "parent_seed_id": seed_id, "mode": mode, "note": ""} for s in smiles_list],
            "meta": {}}


SEED_ID, SEED_B_ID = mol_id(SEED_SMILES), mol_id(SEED_B_SMILES)
P1, P2, P3, P5, P8 = (mol_id(s) for s in (A, SULFONAMIDE, CAFFEINE, INDOLE_ACID, PHENANTHRENE))
Q1, Q2 = mol_id(A_F), mol_id(SULFONYL_LACTAM)


def write_round_one(ledger):
    """Seeds, round 1 (a failed prediction, a failed docking, a duplicate, filtered/invalid proposals)."""
    ledger.manifest()
    ledger.round(1, "completed_with_errors")
    for sid, smiles in ((SEED_ID, SEED_SMILES), (SEED_B_ID, SEED_B_SMILES)):
        row = screening_row(0, smiles)
        ledger.molecule(0, {**row, "role": "seed"})
    rows = [
        screening_row(1, A, parent=SEED_ID),
        screening_row(2, SULFONAMIDE),
        screening_row(3, CAFFEINE),
        screening_row(4, A, parent=SEED_ID, status="duplicate", eligible=False, reasons=["duplicate_molecule"]),
        screening_row(5, INDOLE_ACID, status="filtered", eligible=False, reasons=["molecular_weight_outside_limits"]),
        {"proposal_id": "proposal_0006", "proposal": {"smiles": "not_a_molecule", "parent_id": None, "hypothesis": "h"},
         "candidate_id": None, "canonical_smiles": None, "eligible": False, "status": "invalid",
         "reasons": ["unparseable_or_empty_smiles"], "properties": {}},
        {"proposal_id": "proposal_0007", "proposal": "garbage", "candidate_id": None, "canonical_smiles": None,
         "eligible": False, "status": "invalid", "reasons": ["proposal_schema_invalid"], "properties": {}},
        screening_row(8, PHENANTHRENE, parent=SEED_ID),
    ]
    ledger.stage(1, "generation", "completed", {
        "proposals": [r["proposal"] for r in rows], "usage": {"api_calls": 3},
        "designer_responses": [designer(1, SEED_ID, "local", [A, PHENANTHRENE]),
                               designer(1, SEED_B_ID, "diverse", [SULFONAMIDE]),
                               designer(1, None, "explore", [CAFFEINE])]})
    ledger.stage(1, "screening", "completed", rows)
    for row in rows:
        if row["candidate_id"]:
            ledger.molecule(1, row)
    for cid, value in ((P1, -8.5), (P2, -9.0), (P8, -7.0)):
        ledger.stage(1, f"prediction:{cid}", "completed", prediction(value))
    ledger.stage(1, f"prediction:{P3}", "failed", {"error_type": "RuntimeError"})
    ledger.stage(1, "selection", "completed", [{"candidate_id": cid, "reason": f"reason {cid[-4:]}"}
                                               for cid in (P1, P2, P8)])
    ledger.stage(1, "selection_report", "completed", {"schema_version": 1, "backend": "portfolio_selector_v1",
                                                      "selected": [P1, P2, P8]})
    ledger.attempt(1, P1, A, score=-9.0)
    ledger.attempt(1, P2, SULFONAMIDE, score=-9.6)
    ledger.attempt(1, P8, PHENANTHRENE, status="failed")
    return rows


def write_round_two(ledger):
    ledger.round(2, "completed")
    rows = [screening_row(1, A_F, parent=P1), screening_row(2, SULFONYL_LACTAM),
            screening_row(3, CAFFEINE, status="duplicate", eligible=False, reasons=["duplicate_molecule"])]
    ledger.stage(2, "generation", "completed", {
        "proposals": [r["proposal"] for r in rows], "usage": {},
        "designer_responses": [designer(2, P1, "local", [A_F]), designer(2, None, "explore", [SULFONYL_LACTAM])]})
    ledger.stage(2, "screening", "completed", rows)
    for row in rows:
        if row["candidate_id"]:
            ledger.molecule(2, row)
    ledger.stage(2, f"prediction:{Q1}", "completed", prediction(-9.4))
    ledger.stage(2, f"prediction:{Q2}", "completed", prediction(-8.8))
    ledger.stage(2, "selection", "completed", [{"candidate_id": Q1, "reason": "q1"}, {"candidate_id": Q2, "reason": "q2"}])
    ledger.attempt(2, Q1, A_F, score=-9.8)
    ledger.attempt(2, Q2, SULFONYL_LACTAM, score=-9.1)
    return rows


def write_round_three_unfinished(ledger):
    ledger.round(3, "running")
    ledger.stage(3, "generation", "failed", {"error_type": "TimeoutError"})


@pytest.fixture
def run_dir(tmp_path):
    directory = tmp_path / RUN_ID
    directory.mkdir()
    ledger = Ledger(directory / "state.sqlite")
    write_round_one(ledger)
    write_round_two(ledger)
    write_round_three_unfinished(ledger)
    ledger.close()
    return directory


def test_read_run_rebuilds_rounds_rows_and_identity(run_dir):
    run = read_run(run_dir)
    assert isinstance(run, RunData)
    assert run.run_id == RUN_ID and run.target == "F2" and run.is_synthetic is False
    assert list(run.rounds) == [1, 2, 3]
    first = run.rounds[1]
    assert first["status"] == "completed_with_errors" and first["config"]["run_id"] == RUN_ID
    assert first["selection"] == [{"candidate_id": cid, "reason": f"reason {cid[-4:]}"} for cid in (P1, P2, P8)]
    assert first["selection_report"]["backend"] == "portfolio_selector_v1"
    assert [d["mode"] for d in first["generation"]["designer_responses"]] == ["local", "diverse", "explore"]
    rows = {r["proposal_id"]: r for r in first["rows"]}
    assert len(rows) == 8
    p1 = rows["proposal_0001"]
    assert p1["prediction"] == prediction(-8.5) and p1["prediction_status"] == "completed"
    assert p1["selected"] is True and p1["selection_reason"] == f"reason {P1[-4:]}"
    assert p1["docking"]["status"] == "completed" and p1["docking"]["measurement"]["score"] == -9.0
    assert p1["proposal"]["parent_id"] == SEED_ID and p1["eligible"] is True
    p3 = rows["proposal_0003"]
    assert p3["prediction"] is None and p3["prediction_status"] == "failed"
    assert p3["selected"] is False and p3["docking"] is None
    p8 = rows["proposal_0008"]
    assert p8["selected"] is True and p8["docking"]["status"] == "failed" and p8["docking"]["measurement"] is None
    assert p8["docking"]["error_type"] == "RuntimeError"
    assert rows["proposal_0002"]["prediction"] == prediction(-9.0)


def test_rows_for_duplicates_filtered_and_invalid_proposals(run_dir):
    rows = {r["proposal_id"]: r for r in read_run(run_dir).rounds[1]["rows"]}
    duplicate = rows["proposal_0004"]
    # The duplicate shares its molecule's id but must never carry the selection or the docking attempt.
    assert duplicate["candidate_id"] == P1 and duplicate["status"] == "duplicate"
    assert duplicate["selected"] is False and duplicate["docking"] is None and duplicate["selection_reason"] is None
    filtered = rows["proposal_0005"]
    assert filtered["status"] == "filtered" and filtered["prediction"] is None
    assert filtered["prediction_status"] == "not_requested" and filtered["selected"] is False
    invalid, garbage = rows["proposal_0006"], rows["proposal_0007"]
    assert invalid["candidate_id"] is None and invalid["prediction_status"] == "not_requested"
    assert garbage["proposal"] == "garbage" and garbage["selected"] is False and garbage["docking"] is None


def test_unfinished_round_is_tolerated(run_dir):
    third = read_run(run_dir).rounds[3]
    assert third["status"] == "running" and third["rows"] == []
    assert third["generation"] is None and third["selection"] is None and third["selection_report"] is None
    assert third["summary"] is None


def test_molecules_and_attempts_are_read_in_ledger_order(run_dir):
    run = read_run(run_dir)
    assert run.molecules[SEED_ID]["role"] == "seed" and run.molecules[SEED_B_ID]["role"] == "seed"
    assert run.molecules[SEED_ID]["canonical_smiles"] == canon(SEED_SMILES)
    assert "role" not in run.molecules[P1] and run.molecules[P1]["canonical_smiles"] == canon(A)
    assert set(run.molecules) == {SEED_ID, SEED_B_ID, P1, P2, P3, P5, P8, Q1, Q2}
    assert [(a["candidate_id"], a["round_id"], a["status"]) for a in run.attempts] == [
        (P1, 1, "completed"), (P2, 1, "completed"), (P8, 1, "failed"), (Q1, 2, "completed"), (Q2, 2, "completed")]


def test_records_join_attempts_with_provenance_and_predictions(run_dir):
    run = read_run(run_dir)
    assert [(r.round_id, r.candidate_id) for r in run.records] == sorted(
        [(1, P1), (1, P2), (2, Q1), (2, Q2)])  # the failed docking has no record
    by_id = {r.candidate_id: r for r in run.records}
    p1, p2, q1, q2 = by_id[P1], by_id[P2], by_id[Q1], by_id[Q2]
    assert (p1.mode, p1.seed_id, p1.parent_id, p1.score) == ("local", SEED_ID, SEED_ID, -9.0)
    assert (p2.mode, p2.seed_id, p2.parent_id, p2.score) == ("diverse", SEED_B_ID, None, -9.6)
    assert (q1.mode, q1.seed_id, q1.parent_id, q1.score) == ("local", P1, P1, -9.8)
    assert (q2.mode, q2.seed_id, q2.parent_id, q2.score) == ("explore", None, None, -9.1)
    assert (p1.predicted_score, p1.predicted_endpoint, p1.predicted_units, p1.predicted_direction) == (
        -8.5, "F2_docking_score", "kcal/mol", "minimize")
    assert q2.predicted_score == -8.8 and p1.smiles == canon(A) and p1.endpoint == "F2_docking_score"
    assert all(isinstance(r, DockedRecord) for r in run.records)


def test_every_source_type_gives_the_same_run(run_dir):
    expected = read_run(run_dir)
    assert read_run(str(run_dir)) == expected
    assert read_run(run_dir / "state.sqlite") == expected
    assert read_run(str(run_dir / "state.sqlite")) == expected
    with_rows = sqlite3.connect(run_dir / "state.sqlite")
    with_rows.row_factory = sqlite3.Row
    plain = sqlite3.connect(run_dir / "state.sqlite")
    try:
        assert read_run(with_rows) == expected  # what the controller's store.db looks like
        assert read_run(plain) == expected      # plain tuples work too
    finally:
        with_rows.close()
        plain.close()


def test_run_id_falls_back_to_the_directory_name_and_target_to_the_round_config(tmp_path):
    directory = tmp_path / "my_run"
    directory.mkdir()
    ledger = Ledger(directory / "state.sqlite")
    with ledger.db:
        ledger.db.execute("INSERT INTO rounds VALUES (1,?,?,?,?,NULL)", (enc({"target": "F10"}), "completed", "a", "b"))
    ledger.close()
    run = read_run(directory)
    assert run.run_id == "my_run" and run.target == "F10" and run.is_synthetic is False and run.rounds[1]["rows"] == []
    connection = sqlite3.connect(directory / "state.sqlite")
    try:
        assert read_run(connection).run_id is None  # a bare connection has no directory name to fall back on
    finally:
        connection.close()


def test_synthetic_flag_follows_predictor_or_docker_signature(tmp_path):
    def flag(**kwargs):
        ledger = Ledger(tmp_path / f"{len(list(tmp_path.iterdir()))}.sqlite")
        ledger.manifest(**kwargs)
        ledger.close()
        return read_run(ledger.path).is_synthetic
    assert flag() is False
    assert flag(predictor_synthetic=True) is True
    assert flag(docker_synthetic=True) is True


def test_missing_manifest_is_tolerated(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite")
    ledger.round(1)
    ledger.close()
    run = read_run(tmp_path / "state.sqlite")
    assert run.is_synthetic is False and run.target == "F2" and run.run_id == RUN_ID


def test_failed_or_partial_stages_are_not_trusted(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite")
    ledger.manifest()
    ledger.round(1)
    row = screening_row(1, A)
    ledger.stage(1, "generation", "failed", {"error_type": "ValueError"})
    ledger.stage(1, "screening", "running", [row])           # a stage still running: payload not trustworthy
    ledger.stage(1, "selection", "failed", {"error_type": "ValueError"})
    ledger.stage(1, "selection_report", "failed", {"error_type": "ValueError"})
    ledger.round(2)
    ledger.stage(2, "screening", "completed", [row, "not a row", 7])
    ledger.stage(2, f"prediction:{row['candidate_id']}", "running", {})
    ledger.stage(2, "selection", "completed", {"unexpected": "shape"})
    ledger.stage(2, "generation", "completed", ["not", "a", "dict"])
    ledger.close()
    run = read_run(tmp_path / "state.sqlite")
    first, second = run.rounds[1], run.rounds[2]
    assert first["rows"] == [] and first["generation"] is None and first["selection"] is None
    assert first["selection_report"] is None
    assert len(second["rows"]) == 1  # the non-dict entries are dropped
    assert second["rows"][0]["prediction"] is None and second["rows"][0]["prediction_status"] == "running"
    assert second["selection"] is None and second["rows"][0]["selected"] is False and second["generation"] is None


def test_mode_falls_back_to_parent_when_designer_responses_are_missing(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite")
    ledger.manifest()
    ledger.round(1)
    child, orphan = screening_row(1, A, parent=SEED_ID), screening_row(2, SULFONAMIDE)
    ledger.stage(1, "generation", "completed", {"proposals": [], "usage": {}})
    ledger.stage(1, "screening", "completed", [child, orphan])
    for row in (child, orphan):
        ledger.molecule(1, row)
    ledger.attempt(1, P1, A, score=-9.0)
    ledger.attempt(1, P2, SULFONAMIDE, score=-9.5)
    ledger.close()
    by_id = {r.candidate_id: r for r in read_run(tmp_path / "state.sqlite").records}
    assert (by_id[P1].mode, by_id[P1].seed_id, by_id[P1].parent_id) == ("local", SEED_ID, SEED_ID)
    assert (by_id[P2].mode, by_id[P2].seed_id, by_id[P2].parent_id) == ("unknown", None, None)


def test_attempts_without_usable_measurements_make_no_record(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite")
    ledger.manifest()
    ledger.round(1)
    ledger.attempt(1, "m_failed", A, status="failed")
    ledger.attempt(1, "m_running", SULFONAMIDE, status="running")
    ledger.attempt(1, "m_interrupted", CAFFEINE, status="interrupted")
    ledger.attempt(1, "m_nomeasure", INDOLE_ACID, status="completed", measurement=None)
    ledger.attempt(1, "m_badscore", PHENANTHRENE, status="completed",
                   measurement={"score": "n/a", "endpoint": "e", "units": "u", "direction": "minimize"})
    ledger.attempt(1, "m_baddir", SULFONYL_LACTAM, status="completed",
                   measurement={"score": -1.0, "endpoint": "e", "units": "u", "direction": "sideways"})
    with ledger.db:  # a NaN literal can only get here by hand; the reader must still reject it
        ledger.db.execute(
            "INSERT INTO attempts VALUES ('nan_key', 1, 'm_nan', 'completed', ?)",
            ('{"candidate_id": "m_nan", "canonical_smiles": "CCO", "round_id": 1, "status": "completed", '
             '"measurement": {"score": NaN, "endpoint": "e", "units": "u", "direction": "minimize"}}',))
    ledger.attempt(1, "m_good", "CC(=O)Oc1ccccc1C(=O)O", score=-7.0)
    ledger.close()
    run = read_run(tmp_path / "state.sqlite")
    assert [r.candidate_id for r in run.records] == ["m_good"]
    assert len(run.attempts) == 8  # all of them remain visible in the ledger view
    assert run.records[0].mode == "unknown" and run.records[0].predicted_score is None


def test_first_completed_attempt_wins_per_candidate(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite")
    ledger.manifest()
    ledger.round(1)
    ledger.attempt(1, P1, A, status="failed")
    ledger.attempt(1, P1, A, score=-9.0)
    ledger.attempt(2, P1, A, score=-4.0)
    ledger.close()
    run = read_run(tmp_path / "state.sqlite")
    assert [(r.candidate_id, r.score, r.round_id) for r in run.records] == [(P1, -9.0, 1)]
    assert len(run.attempts) == 3


def test_a_selected_rows_docking_is_its_first_completed_attempt(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite")
    ledger.manifest()
    ledger.round(1)
    row = screening_row(1, A)
    ledger.stage(1, "screening", "completed", [row])
    ledger.stage(1, "selection", "completed", [{"candidate_id": P1, "reason": "x"}])
    ledger.attempt(1, P1, A, status="failed")
    ledger.attempt(1, P1, A, score=-9.0)
    ledger.attempt(1, P1, A, score=-4.0)
    ledger.close()
    (row,) = read_run(tmp_path / "state.sqlite").rounds[1]["rows"]
    assert row["docking"]["status"] == "completed" and row["docking"]["measurement"]["score"] == -9.0
    only_failed = Ledger(tmp_path / "other.sqlite")
    only_failed.manifest()
    only_failed.round(1)
    only_failed.stage(1, "screening", "completed", [screening_row(1, A)])
    only_failed.attempt(1, P1, A, status="failed")
    only_failed.attempt(1, P1, A, status="interrupted")
    only_failed.close()
    (row,) = read_run(tmp_path / "other.sqlite").rounds[1]["rows"]
    assert row["docking"]["status"] == "failed"  # no completed attempt: the first one is shown


def test_non_string_seed_and_parent_ids_cost_one_molecule_its_provenance_not_the_whole_read(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite")
    ledger.manifest()
    ledger.round(1)
    int_seed, int_parent = screening_row(1, A), screening_row(2, SULFONAMIDE, parent=7)
    list_seed, fine = screening_row(3, CAFFEINE), screening_row(4, INDOLE_ACID, parent=SEED_ID)
    rows = [int_seed, int_parent, list_seed, fine]
    ledger.stage(1, "generation", "completed", {"proposals": [], "usage": {}, "designer_responses": [
        # An integer seed_id and no per-candidate parent_seed_id to override it.
        {"round_id": 1, "seed_id": 5, "mode": "local", "candidates": [{"smiles": canon(A), "mode": "local", "note": ""}]},
        {"round_id": 1, "seed_id": None, "mode": "explore", "candidates": [
            {"smiles": canon(CAFFEINE), "parent_seed_id": ["x"], "mode": "explore", "note": ""}]}]})
    ledger.stage(1, "screening", "completed", rows)
    for cid, smiles, score in ((P1, A, -9.0), (P2, SULFONAMIDE, -9.1), (P3, CAFFEINE, -9.2), (P5, INDOLE_ACID, -9.3)):
        ledger.attempt(1, cid, smiles, score=score)
    ledger.close()
    by_id = {r.candidate_id: r for r in read_run(tmp_path / "state.sqlite").records}
    assert [by_id[cid].mode for cid in (P1, P2, P3, P5)] == ["local", "local", "explore", "local"]
    assert [by_id[cid].seed_id for cid in (P1, P2, P3)] == [None, None, None]  # bad provenance becomes unknown
    assert [by_id[cid].parent_id for cid in (P1, P2, P3)] == [None, None, None]
    assert (by_id[P5].seed_id, by_id[P5].parent_id) == (SEED_ID, SEED_ID)  # the well-formed molecule is unaffected


def test_a_selection_stage_that_did_not_complete_selects_nothing(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite")
    ledger.manifest()
    for number, (status, smiles, cid) in enumerate((("failed", A, P1), ("running", SULFONAMIDE, P2),
                                                   ("completed", CAFFEINE, P3)), 1):
        ledger.round(number)
        ledger.stage(number, "screening", "completed", [screening_row(number, smiles)])
        # The same well-formed payload each time: only the stage status tells a trustworthy selection apart.
        ledger.stage(number, "selection", status, [{"candidate_id": cid, "reason": "x"}])
        ledger.attempt(number, cid, smiles, score=-9.0)
    ledger.close()
    rounds = read_run(tmp_path / "state.sqlite").rounds
    for number in (1, 2):
        (untrusted,) = rounds[number]["rows"]
        assert untrusted["selected"] is False and untrusted["selection_reason"] is None
        assert rounds[number]["selection"] is None
        assert untrusted["docking"]["status"] == "completed"  # the attempt itself is still reported
    (trusted,) = rounds[3]["rows"]
    assert trusted["selected"] is True and trusted["selection_reason"] == "x"
    assert rounds[3]["selection"] == [{"candidate_id": P3, "reason": "x"}]


def test_selection_report_is_attached_only_when_the_rounds_selection_completed(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite")
    ledger.manifest()
    report = {"schema_version": 1, "backend": "portfolio_selector_v1", "selected": [P1]}
    # The controller saves the report before it completes the selection, so a crash in between (or a selection
    # that never ran) leaves a completed report next to a selection that did not complete.
    for number, selection in enumerate((None, "failed", "running", "completed"), 1):
        ledger.round(number)
        ledger.stage(number, "screening", "completed", [screening_row(number, A)])
        ledger.stage(number, "selection_report", "completed", report)
        if selection:
            ledger.stage(number, "selection", selection, [{"candidate_id": P1, "reason": "x"}])
    ledger.close()
    run = read_run(tmp_path)
    assert [run.rounds[n]["selection_report"] for n in (1, 2, 3, 4)] == [None, None, None, report]
    interrupted, finished = analyze_round(run, 3), analyze_round(run, 4)
    assert interrupted["selection"] is None and interrupted["funnel"]["selected"] == 0  # no contradiction with the funnel
    assert finished["selection"] == report and finished["funnel"]["selected"] == 1


def test_round_summary_is_read_when_valid_json_and_absent_otherwise(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite")
    ledger.manifest()
    summary = {"counts": {"docking_attempts": 3}, "budget": {"limit": 10, "used": 3}, "generation_usage": {"api_calls": 2}}
    ledger.round(1, summary=summary)
    ledger.round(2, summary="{not json")
    ledger.round(3, summary="[1, 2]")          # valid JSON, but not a summary object
    ledger.round(4)                            # a round that has not finished has no summary
    ledger.round(5, summary="[" * 200000)      # nested too deeply to parse: absent, not a crash
    ledger.close()
    rounds = read_run(tmp_path).rounds
    assert rounds[1]["summary"] == summary
    assert [rounds[n]["summary"] for n in (2, 3, 4, 5)] == [None, None, None, None]


def test_a_ledger_without_a_summary_column_still_reads(tmp_path):
    connection = sqlite3.connect(tmp_path / "state.sqlite")
    connection.executescript(DDL.replace(", summary TEXT);", ");"))
    connection.execute("INSERT INTO rounds VALUES (1, ?, 'completed', 't0', 't1')", (enc({"run_id": RUN_ID}),))
    connection.commit()
    connection.close()
    assert read_run(tmp_path).rounds[1]["summary"] is None


def test_analysis_reads_the_cost_block_from_the_ledgers_round_summary(run_dir):
    summary = {"generation_usage": {"api_calls": 3}, "compute_seconds_recorded": 4.5,
               "budget": {"limit": 10, "used": 3, "remaining": 7, "unit": "docking_attempts"}}
    connection = sqlite3.connect(run_dir / "state.sqlite")
    with connection:
        connection.execute("UPDATE rounds SET summary=? WHERE id=1", (enc(summary),))
    connection.close()
    run = read_run(run_dir)
    assert analyze_round(run, 1)["cost"] == {
        "generation_usage": {"api_calls": 3}, "compute_seconds_recorded": 4.5, "docking_attempts_this_round": 3,
        "budget": summary["budget"]}
    assert analyze_round(run, 2)["cost"] is None


@pytest.mark.parametrize("place", ["manifest", "round config", "stage", "molecule", "attempt"])
def test_deeply_nested_json_in_the_ledger_is_a_value_error_and_a_one_line_cli_error(tmp_path, capsys, place):
    directory = tmp_path / "deep"
    directory.mkdir()
    ledger = Ledger(directory / "state.sqlite")
    ledger.manifest()
    ledger.round(1)
    deep = "[" * 200000  # json.loads raises RecursionError here, which is neither ValueError nor a ledger error
    with ledger.db:
        if place == "manifest":
            ledger.db.execute("INSERT OR REPLACE INTO run VALUES (1, ?)", (deep,))
        elif place == "round config":
            ledger.db.execute("UPDATE rounds SET config=? WHERE id=1", (deep,))
        elif place == "stage":
            ledger.db.execute("INSERT INTO stages VALUES (1, 'screening', 'completed', ?, 't')", (deep,))
        elif place == "molecule":
            ledger.db.execute("INSERT INTO molecules VALUES ('m', 1, ?)", (deep,))
        else:
            ledger.db.execute("INSERT INTO attempts VALUES ('k', 1, 'c', 'completed', ?)", (deep,))
    ledger.close()
    with pytest.raises(ValueError, match="Malformed JSON in run ledger"):
        read_run(directory)
    assert run_cli(parse("--run-dir", str(directory))) == 1
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("error: Malformed JSON in run ledger") and err.count("\n") == 1


def test_corrupt_or_foreign_files_raise_value_error(tmp_path):
    with pytest.raises(ValueError, match="not found"):
        read_run(tmp_path / "missing")
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    with pytest.raises(ValueError, match="not found"):
        read_run(empty_dir)
    junk = tmp_path / "junk.sqlite"
    junk.write_bytes(b"this is not a sqlite database" * 100)
    with pytest.raises(ValueError, match="not a readable run ledger"):
        read_run(junk)
    other = tmp_path / "other.sqlite"
    connection = sqlite3.connect(other)
    connection.execute("CREATE TABLE unrelated (x)")
    connection.commit()
    connection.close()
    with pytest.raises(ValueError, match="not a controller run ledger"):
        read_run(other)
    ledger = Ledger(tmp_path / "bad_json.sqlite")
    ledger.manifest()
    with ledger.db:
        ledger.db.execute("INSERT INTO attempts VALUES ('k', 1, 'c', 'completed', '{not json')")
    ledger.close()
    with pytest.raises(ValueError, match="Malformed JSON"):
        read_run(tmp_path / "bad_json.sqlite")
    ledger = Ledger(tmp_path / "bad_attempt.sqlite")
    with ledger.db:
        ledger.db.execute("INSERT INTO attempts VALUES ('k', 1, 'c', 'completed', '[1, 2]')")
    ledger.close()
    with pytest.raises(ValueError, match="not an object"):
        read_run(tmp_path / "bad_attempt.sqlite")
    with pytest.raises(ValueError):
        read_run(sqlite3.connect(":memory:"))


def test_reading_by_path_does_not_modify_the_database_file(run_dir):
    path = run_dir / "state.sqlite"
    before, mtime = path.read_bytes(), path.stat().st_mtime_ns
    read_run(run_dir)
    read_run(path)
    assert path.read_bytes() == before and path.stat().st_mtime_ns == mtime


def test_the_connection_opened_for_path_sources_is_read_only(run_dir):
    connection = open_readonly(run_dir)
    try:
        for statement in ("INSERT INTO events(round_id, timestamp, kind, payload) VALUES (1,'t','k','{}')",
                          "DELETE FROM attempts", "UPDATE rounds SET status='x'", "DROP TABLE run"):
            with pytest.raises(sqlite3.OperationalError):
                connection.execute(statement)
        assert connection.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 5
        # query_only is a per-connection switch; the file-level read-only mode must hold even without it.
        connection.execute("PRAGMA query_only = OFF")
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("DELETE FROM attempts")
    finally:
        connection.close()
    with pytest.raises(ValueError, match="not found"):
        open_readonly(run_dir / "nope")


def test_read_run_closes_the_connection_it_opens(run_dir, monkeypatch):
    opened = []
    real = bridge.open_readonly

    def spy(source):
        connection = real(source)
        opened.append(connection)
        return connection
    monkeypatch.setattr(bridge, "open_readonly", spy)
    read_run(run_dir)
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0].execute("SELECT 1")  # closed
    junk = run_dir.parent / "junk.sqlite"
    junk.write_bytes(b"junk" * 500)
    with pytest.raises(ValueError):
        read_run(junk)
    assert len(opened) == 2
    with pytest.raises(sqlite3.ProgrammingError):
        opened[1].execute("SELECT 1")  # closed even though reading failed


def test_a_supplied_connection_is_left_exactly_as_found(run_dir):
    connection = sqlite3.connect(run_dir / "state.sqlite")
    connection.row_factory = sqlite3.Row
    try:
        changes = connection.total_changes
        read_run(connection)
        assert connection.row_factory is sqlite3.Row
        assert connection.in_transaction is False and connection.total_changes == changes
        assert connection.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 5  # still open and usable
    finally:
        connection.close()


def test_a_connection_inside_the_controllers_transaction_is_not_committed(run_dir):
    connection = sqlite3.connect(run_dir / "state.sqlite")
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("INSERT INTO events(round_id, timestamp, kind, payload) VALUES (2,'t','k','{}')")
        run = read_run(connection)
        assert connection.in_transaction is True  # the reader neither committed nor rolled back
        assert len(run.attempts) == 5
        connection.rollback()
        assert connection.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 0
    finally:
        connection.close()


def test_a_ledger_can_be_read_while_the_controller_still_has_it_open(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite")
    write_round_one(ledger)  # the writer stays open, as during a live run
    try:
        run = read_run(tmp_path)
        assert len(run.attempts) == 3 and len(run.records) == 2
        write_round_two(ledger)
        assert len(read_run(tmp_path).records) == 4  # new commits become visible to the next read
    finally:
        ledger.close()


class _CannotOpenCursor(sqlite3.Cursor):
    def execute(self, *args, **kwargs):
        error = sqlite3.OperationalError("unable to open database file")
        error.sqlite_errorcode = sqlite3.SQLITE_CANTOPEN
        raise error


class _CannotOpenConnection(sqlite3.Connection):
    def cursor(self, factory=_CannotOpenCursor):
        return super().cursor(factory)

    def execute(self, *args, **kwargs):
        return self.cursor().execute(*args, **kwargs)


def block_shm(directory, monkeypatch):
    """Force the in-place read failure while leaving real SQLite reads of copies intact.

    A directory at the WAL index path alone does not prevent reading on every SQLite
    build. Inject SQLITE_CANTOPEN at that boundary so the fallback is always exercised.
    """
    blocker = Path(directory) / "state.sqlite-shm"
    blocker.mkdir()
    real = bridge.open_readonly

    def open_blocked(source):
        path = Path(source)
        path = path / "state.sqlite" if path.is_dir() else path
        if path.resolve() == (Path(directory) / "state.sqlite").resolve() and blocker.is_dir():
            return sqlite3.connect(":memory:", factory=_CannotOpenConnection)
        return real(source)

    monkeypatch.setattr(bridge, "open_readonly", open_blocked)


def listing(directory):
    return sorted(p.name for p in Path(directory).iterdir())


def test_a_ledger_that_cannot_be_opened_in_place_is_read_from_a_copy(run_dir, monkeypatch):
    block_shm(run_dir, monkeypatch)
    database = run_dir / "state.sqlite"
    probe = bridge.open_readonly(run_dir)
    try:  # the injected failure has SQLite's real SQLITE_CANTOPEN code
        with pytest.raises(sqlite3.OperationalError, match="unable to open database file"):
            probe.execute("SELECT name FROM sqlite_master").fetchall()
    finally:
        probe.close()
    before, names = database.read_bytes(), listing(run_dir)  # a failed in-place open may itself leave an empty -wal
    run = read_run(run_dir)
    assert database.read_bytes() == before and listing(run_dir) == names and "state.sqlite-shm" in names
    assert len(run.records) == 4 and list(run.rounds) == [1, 2, 3]
    assert read_run(database) == run  # a state.sqlite path takes the same route
    (run_dir / "state.sqlite-shm").rmdir()
    assert read_run(run_dir) == run  # and it is the same run an in-place read gives


def test_a_copy_includes_the_wal_so_unflushed_commits_are_not_lost(tmp_path, monkeypatch):
    live = tmp_path / "live"
    live.mkdir()
    ledger = Ledger(live / "state.sqlite")
    write_round_one(ledger)
    write_round_two(ledger)
    wal = live / "state.sqlite-wal"
    assert wal.stat().st_size > 0  # a writer is open: every commit so far sits in the WAL, not the database file
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    for suffix in ("", "-wal"):  # what a crashed run, or one archived mid-write, leaves behind
        shutil.copyfile(live / f"state.sqlite{suffix}", snapshot / f"state.sqlite{suffix}")
    ledger.close()
    block_shm(snapshot, monkeypatch)
    database_only = tmp_path / "database_only"
    database_only.mkdir()
    shutil.copyfile(snapshot / "state.sqlite", database_only / "state.sqlite")
    block_shm(database_only, monkeypatch)
    with pytest.raises(ValueError, match="not a controller run ledger"):
        read_run(database_only)  # without its WAL the file holds nothing, so the next read depends on copying it
    run = read_run(snapshot)
    assert len(run.records) == 4 and len(run.attempts) == 5
    assert run == read_run(live)
    assert listing(snapshot) == ["state.sqlite", "state.sqlite-shm", "state.sqlite-wal"]  # nothing created beside it


@pytest.mark.skipif(sys.platform == "win32" or getattr(os, "geteuid", lambda: 1)() == 0,
                    reason="needs POSIX permissions enforced on a non-root user")
def test_a_read_only_directory_is_readable_and_left_untouched(run_dir):
    expected = read_run(run_dir)
    for suffix in ("-shm", "-wal"):  # in-place reads leave empty sidecars; start from the archived state
        (run_dir / f"state.sqlite{suffix}").unlink(missing_ok=True)
    names = listing(run_dir)
    run_dir.chmod(0o555)
    try:
        assert read_run(run_dir) == expected
        assert listing(run_dir) == names == ["state.sqlite"]
    finally:
        run_dir.chmod(0o755)


def test_the_copy_is_retried_while_the_ledger_changes_and_refused_if_it_never_settles(run_dir, tmp_path, monkeypatch):
    block_shm(run_dir, monkeypatch)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))  # where the temporary copies go
    expected = len(read_run(run_dir).records)
    stamps = iter([1, 2, 3, 3])  # attempt 1: the files moved while copying; attempt 2: stable
    monkeypatch.setattr(bridge, "_stamp", lambda *paths: [next(stamps), None])
    assert len(read_run(run_dir).records) == expected
    counter = itertools.count()
    monkeypatch.setattr(bridge, "_stamp", lambda *paths: [next(counter), None])
    with pytest.raises(ValueError, match="kept changing while it was copied"):
        read_run(run_dir)
    assert list(scratch.iterdir()) == []  # every temporary copy was removed, including the refused ones


class _BrokenCursor(sqlite3.Cursor):
    def execute(self, *args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")


class _BrokenConnection(sqlite3.Connection):
    def cursor(self, factory=_BrokenCursor):
        return super().cursor(factory)


def test_errors_say_what_sqlite_reported(run_dir, monkeypatch):
    connection = sqlite3.connect(":memory:", factory=_CannotOpenConnection)
    try:  # a handed-in connection cannot be copied: the real reason is reported, not "not a ledger"
        with pytest.raises(ValueError, match=r"Cannot read run ledger \(unable to open database file\)"):
            read_run(connection)
    finally:
        connection.close()
    broken = sqlite3.connect(":memory:", factory=_BrokenConnection)
    try:
        with pytest.raises(ValueError, match=r"Cannot read run ledger \(disk I/O error\)"):
            read_run(broken)
    finally:
        broken.close()
    # An operational failure that is not "cannot open here" must not trigger the copy fallback either.
    monkeypatch.setattr(bridge, "open_readonly", lambda source: sqlite3.connect(":memory:", factory=_BrokenConnection))
    monkeypatch.setattr(bridge, "_fetch_copy", lambda path: pytest.fail("copy fallback used for a non-open failure"))
    with pytest.raises(ValueError, match=r"Cannot read run ledger \(disk I/O error\)"):
        read_run(run_dir)


ELITE4 = AnalysisConfig(elite=EliteConfig(max_size=4))


def test_analysis_of_a_real_ledger_matches_hand_computation(run_dir):
    run = read_run(run_dir)
    result = analyze_round(run, 2, ELITE4)
    assert result["run_id"] == RUN_ID and result["target"] == "F2"
    assert [e["candidate_id"] for e in result["ranking"]] == [Q1, Q2]
    q1 = result["ranking"][0]
    assert q1["baseline_source"] == "docked_in_run" and q1["baseline_score"] == -9.0
    assert q1["parent_improvement"] == 0.8 and q1["mode"] == "local" and q1["seed_id"] == P1
    assert result["improvement"]["best_before_round"] == {"candidate_id": P2, "score": -9.6}
    assert result["improvement"]["improved"] is True and result["improvement"]["delta_vs_best"] == 0.2
    first = analyze_round(run, 1, ELITE4)
    assert first["funnel"]["proposed"] == 8 and first["funnel"]["valid"] == 6 and first["funnel"]["unique_valid"] == 5
    assert (first["funnel"]["duplicates"], first["funnel"]["filtered"], first["funnel"]["invalid"]) == (1, 1, 2)
    assert (first["funnel"]["eligible"], first["funnel"]["predicted"], first["funnel"]["selected"]) == (4, 3, 3)
    assert (first["funnel"]["docked"], first["funnel"]["docked_ok"], first["funnel"]["docked_failed"]) == (3, 2, 1)
    assert first["funnel"]["docks_per_completed_docking"] == 1.5 and first["funnel"]["docks_per_success"] is None
    assert first["selection"]["backend"] == "portfolio_selector_v1"
    assert first["per_mode"]["local"]["n_proposed"] == 3 and first["per_mode"]["diverse"]["n_docked_ok"] == 1
    json.dumps([result, first], allow_nan=False)


def test_interrupted_and_running_attempts_hold_a_docking_slot_but_are_not_successes(tmp_path):
    ledger = Ledger(tmp_path / "state.sqlite")
    ledger.manifest()
    ledger.round(1, "completed_with_errors")
    molecules = ((A, P1), (SULFONAMIDE, P2), (CAFFEINE, P3), (PHENANTHRENE, P8))
    ledger.stage(1, "screening", "completed", [screening_row(n, s) for n, (s, _) in enumerate(molecules, 1)])
    ledger.stage(1, "selection", "completed", [{"candidate_id": cid, "reason": "r"} for _, cid in molecules])
    ledger.attempt(1, P1, A, score=-9.0)
    ledger.attempt(1, P2, SULFONAMIDE, status="interrupted")
    ledger.attempt(1, P3, CAFFEINE, status="running")
    ledger.attempt(1, P8, PHENANTHRENE, status="failed")
    ledger.close()
    run = read_run(tmp_path)
    assert [r["docking"]["status"] for r in run.rounds[1]["rows"]] == ["completed", "interrupted", "running", "failed"]
    assert [r.candidate_id for r in run.records] == [P1]  # only the completed attempt has a measurement
    result = analyze_round(run, 1)
    funnel = result["funnel"]
    assert (funnel["selected"], funnel["docked"], funnel["docked_ok"], funnel["docked_failed"]) == (4, 4, 1, 2)
    assert funnel["docking_success_rate"] == 0.25 and funnel["docks_per_completed_docking"] == 4.0
    assert funnel["docks_per_success"] is None  # no success criterion declared, so no cost per success
    assert (result["per_mode"]["unknown"]["n_docked"], result["per_mode"]["unknown"]["n_docked_ok"]) == (4, 1)
    assert any("2 docking attempt(s) failed or were interrupted" in note for note in result["notes"])


def status_ledger(directory, status):
    """Round 1 completed with a docking; round 2 in ``status`` with a failed docking; round 3 still running."""
    directory.mkdir()
    ledger = Ledger(directory / "state.sqlite")
    ledger.manifest()
    ledger.round(1, "completed")
    ledger.stage(1, "screening", "completed", [screening_row(1, A)])
    ledger.attempt(1, P1, A, score=-9.0)
    ledger.round(2, status)
    ledger.stage(2, "screening", "completed", [screening_row(2, SULFONAMIDE)])
    ledger.attempt(2, P2, SULFONAMIDE, status="failed")
    ledger.round(3, "running")
    ledger.close()
    return directory


@pytest.mark.parametrize("status", ["completed", "completed_with_errors", "budget_exhausted", "no_candidates"])
def test_every_finished_status_can_be_the_default_round_and_is_not_partial(tmp_path, status, capsys):
    directory = status_ledger(tmp_path / "run", status)
    assert bridge._default_round(read_run(directory)) == 2
    assert run_cli(parse("--run-dir", str(directory))) == 0
    assert "| round 2 |" in capsys.readouterr().out
    notes = json.loads((directory / "round_002" / "docking_analysis.json").read_text())["notes"]
    assert not any("partial" in note for note in notes)


@pytest.mark.parametrize("status", ["running", "failed", "interrupted"])
def test_an_unfinished_round_is_never_the_default_and_is_flagged_when_analyzed(tmp_path, status, capsys):
    directory = status_ledger(tmp_path / "run", status)
    assert bridge._default_round(read_run(directory)) == 1  # round 2 has not concluded; round 3 is running
    assert run_cli(parse("--run-dir", str(directory))) == 0
    assert "| round 1 |" in capsys.readouterr().out
    assert run_cli(parse("--run-dir", str(directory), "--round", "2")) == 0
    notes = json.loads((directory / "round_002" / "docking_analysis.json").read_text())["notes"]
    assert f"Round status is '{status}': results may be partial." in notes


def test_write_round_analysis_writes_three_files_and_is_idempotent(run_dir):
    analysis = write_round_analysis(run_dir, 2, ELITE4)
    out = run_dir / "round_002"
    names = sorted(p.name for p in out.iterdir())
    assert names == ["docking_analysis.json", "docking_ranking.csv", "elites.json"]
    first = {name: (out / name).read_bytes() for name in names}
    assert json.loads(first["docking_analysis.json"]) == analysis
    elites = json.loads(first["elites.json"])
    assert elites["round_id"] == 2 and elites["rounds_since_improvement"] == 0
    assert elites["elite_config"]["threshold_declared"] is False and elites["elite_config"]["max_size"] == 4
    assert elites["summary"] == (
        "best_known -9.8 kcal/mol (minimize); last improvement round 2; "
        "0 rounds since improvement; 0 rounds since parent improvement; 3/4 elites"
    )
    assert elites["per_mode"]["local"] == {"n_docked_ok": 1, "best_score": -9.8, "n_promoted_elite": 1}
    assert [m["candidate_id"] for m in elites["members"]] == [Q1, P2, Q2]
    again = write_round_analysis(run_dir, 2, ELITE4)
    assert again == analysis and {name: (out / name).read_bytes() for name in names} == first
    assert (run_dir / "round_002" / "docking_ranking.csv").read_text().splitlines()[1].split(",")[1] == Q1


def test_write_round_analysis_never_touches_the_ledger(run_dir):
    path = run_dir / "state.sqlite"
    before, mtime = path.read_bytes(), path.stat().st_mtime_ns
    write_round_analysis(run_dir, 1)
    write_round_analysis(path, 2, out_dir=run_dir / "elsewhere")
    assert path.read_bytes() == before and path.stat().st_mtime_ns == mtime
    assert (run_dir / "elsewhere" / "elites.json").exists() and (run_dir / "round_001" / "elites.json").exists()


def test_write_round_analysis_with_a_connection_needs_an_out_dir(run_dir, tmp_path):
    connection = sqlite3.connect(run_dir / "state.sqlite")
    connection.row_factory = sqlite3.Row
    try:
        with pytest.raises(ValueError, match="out_dir is required"):
            write_round_analysis(connection, 1)
        analysis = write_round_analysis(connection, 1, out_dir=tmp_path / "from_connection")
        assert analysis["round_id"] == 1 and (tmp_path / "from_connection" / "docking_analysis.json").exists()
    finally:
        connection.close()


def test_rerunning_an_old_round_after_the_run_moved_on_gives_the_same_files(tmp_path):
    directory = tmp_path / RUN_ID
    directory.mkdir()
    ledger = Ledger(directory / "state.sqlite")
    write_round_one(ledger)
    ledger.close()
    write_round_analysis(directory, 1)
    old = {p.name: p.read_bytes() for p in (directory / "round_001").iterdir()}
    ledger = Ledger(directory / "state.sqlite")
    write_round_two(ledger)
    ledger.close()
    write_round_analysis(directory, 1)
    assert {p.name: p.read_bytes() for p in (directory / "round_001").iterdir()} == old


def parse(*argv):
    parser = argparse.ArgumentParser()
    add_cli_arguments(parser)
    return parser.parse_args(list(argv))


def test_cli_arguments_and_defaults():
    args = parse("--run-dir", "runs/x")
    assert args.run_dir == "runs/x" and args.round_id is None and args.elite_size == 10
    assert args.niche_similarity == 0.70 and args.success_threshold is None and args.require_parent_improvement is False
    assert args.dataset is None and args.out_dir is None and args.reference_csv is None
    args = parse("--run-dir", "r", "--round", "3", "--elite-size", "5", "--niche-similarity", "0.5",
                 "--success-threshold", "-9.4", "--require-parent-improvement", "--dataset", "d.tsv",
                 "--out-dir", "o")
    assert (args.round_id, args.elite_size, args.niche_similarity, args.success_threshold) == (3, 5, 0.5, -9.4)
    assert args.require_parent_improvement is True and args.dataset == "d.tsv" and args.out_dir == "o"
    with pytest.raises(SystemExit):
        parse()  # --run-dir is required


def test_cli_analyzes_the_latest_finished_round_and_writes_files(run_dir, capsys):
    assert run_cli(parse("--run-dir", str(run_dir), "--elite-size", "4")) == 0
    out, err = capsys.readouterr()
    assert err == ""
    assert f"Run {RUN_ID} | round 2 | target F2" in out  # round 3 is still 'running', so round 2 is the latest finished
    assert "F2_docking_score (kcal/mol, minimize)" in out
    assert "Best this round: -9.800" in out and "improved: yes" in out and "Rounds since improvement: 0" in out
    assert "Elites: 3/4" in out and "Success: undefined" in out
    directory = run_dir / "round_002"
    assert f"wrote {directory / 'docking_analysis.json'}" in out
    analysis = json.loads((directory / "docking_analysis.json").read_text())
    assert analysis["round_id"] == 2 and [e["candidate_id"] for e in analysis["ranking"]] == [Q1, Q2]
    assert analysis["elites"]["config"]["max_size"] == 4
    snapshot = {p.name: p.read_bytes() for p in directory.iterdir()}
    assert run_cli(parse("--run-dir", str(run_dir), "--elite-size", "4")) == 0
    assert {p.name: p.read_bytes() for p in directory.iterdir()} == snapshot


def test_cli_explicit_round_out_dir_and_success_options(run_dir, tmp_path, capsys):
    target = tmp_path / "custom_out"
    argv = ["--run-dir", str(run_dir), "--round", "1", "--out-dir", str(target), "--success-threshold", "-9.5"]
    assert run_cli(parse(*argv)) == 0
    out = capsys.readouterr().out
    assert "round 1" in out and "Success: 1/2 docked (50.0%)" in out
    analysis = json.loads((target / "docking_analysis.json").read_text())
    assert analysis["success"]["successful_candidate_ids"] == [P2]
    assert not (run_dir / "round_001").exists()
    assert run_cli(parse("--run-dir", str(run_dir), "--round", "2", "--require-parent-improvement",
                         "--out-dir", str(target))) == 0
    again = json.loads((target / "docking_analysis.json").read_text())
    assert again["success"]["successful_candidate_ids"] == [Q1] and again["success"]["criteria"][
        "require_parent_improvement"] is True


def test_cli_reports_errors_in_one_line_and_returns_one(run_dir, tmp_path, capsys):
    cases = [
        ("--run-dir", str(tmp_path / "nowhere")),
        ("--run-dir", str(run_dir), "--round", "9"),
        ("--run-dir", str(run_dir), "--elite-size", "0"),
        ("--run-dir", str(run_dir), "--niche-similarity", "2"),
    ]
    for argv in cases:
        assert run_cli(parse(*argv)) == 1
        out, err = capsys.readouterr()
        assert out == "" and err.startswith("error: ") and err.count("\n") == 1
    (tmp_path / "unfinished").mkdir()
    ledger = Ledger(tmp_path / "unfinished" / "state.sqlite")
    ledger.round(1, "running")
    ledger.close()
    assert run_cli(parse("--run-dir", str(tmp_path / "unfinished"))) == 1
    assert "No finished round" in capsys.readouterr().err


def test_cli_dataset_is_loaded_lazily_and_feeds_baselines(run_dir, monkeypatch, capsys):
    class Hit:
        score, match = -8.5, "exact"

    class Dataset:
        def lookup(self, smiles):
            return Hit() if smiles == canon(SEED_SMILES) else None

        def top_fraction(self, score):
            return 0.01

        def signature(self):
            return {"backend": "stub", "target": "F2", "units": "kcal/mol", "direction": "minimize"}
    calls = []
    monkeypatch.setattr(bridge, "_load_dataset", lambda path, target: calls.append((path, target)) or Dataset())
    assert run_cli(parse("--run-dir", str(run_dir), "--round", "1", "--dataset", "some.tsv")) == 0
    assert calls == [("some.tsv", "F2")]  # the run's own target is what gets loaded
    analysis = json.loads((run_dir / "round_001" / "docking_analysis.json").read_text())
    p1 = next(e for e in analysis["ranking"] if e["candidate_id"] == P1)
    assert p1["baseline_source"] == "dockstring_dataset" and p1["parent_improvement"] == 0.5
    assert p1["dataset_top_fraction"] == 0.01 and analysis["dockstring"]["dataset"]["backend"] == "stub"
    capsys.readouterr()


def test_cli_fails_cleanly_when_the_dataset_module_cannot_be_imported(run_dir, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "docking_selection.dockstring_data", None)
    assert run_cli(parse("--run-dir", str(run_dir), "--dataset", "some.tsv")) == 1
    out, err = capsys.readouterr()
    assert out == "" and "unavailable" in err and err.startswith("error: ")
    assert not (run_dir / "round_002").exists()  # nothing is written when the command fails


def test_cli_reference_csv_drives_novelty(run_dir, tmp_path, capsys):
    reference = tmp_path / "known.csv"
    reference.write_text(f"id,standard_smiles\n1,{A_F}\n2,{CAFFEINE}\n")
    config = ["--run-dir", str(run_dir), "--round", "2", "--reference-csv", str(reference), "--success-threshold", "-9.0"]
    assert run_cli(parse(*config)) == 0
    analysis = json.loads((run_dir / "round_002" / "docking_analysis.json").read_text())
    assert {e["candidate_id"]: e["novel"] for e in analysis["ranking"]} == {Q1: False, Q2: True}
    assert analysis["success"]["successful_candidate_ids"] == [Q2]
    assert analysis["novelty"]["docked_this_round"]["reference_size"] == 2
    assert run_cli(parse("--run-dir", str(run_dir), "--reference-csv", str(reference),
                         "--reference-column", "missing")) == 1
    assert "lacks the requested column" in capsys.readouterr().err


def test_cli_accepts_a_namespace_with_only_the_required_options(run_dir, capsys):
    assert run_cli(argparse.Namespace(run_dir=str(run_dir))) == 0
    assert "round 2" in capsys.readouterr().out


# --- analyze options added after the first review -------------------------------------------------------------

def test_cli_new_options_and_their_defaults():
    args = parse("--run-dir", "r")
    assert (args.elite_score_threshold, args.elite_dataset_top_fraction, args.success_dataset_top_fraction) == (None, None, None)
    assert args.improvement_epsilon == 0.0 and args.require_novel is True and args.seed_scores_file is None
    assert args.success_in_run_baselines_only is False
    args = parse("--run-dir", "r", "--elite-score-threshold", "-9.5", "--elite-dataset-top-fraction", "0.01",
                 "--success-dataset-top-fraction", "0.02", "--improvement-epsilon", "0.25", "--no-require-novel",
                 "--seed-scores-file", "s.json", "--success-in-run-baselines-only")
    assert (args.elite_score_threshold, args.elite_dataset_top_fraction, args.success_dataset_top_fraction) == (-9.5, 0.01, 0.02)
    assert args.improvement_epsilon == 0.25 and args.require_novel is False and args.seed_scores_file == "s.json"
    assert args.success_in_run_baselines_only is True
    assert parse("--run-dir", "r", "--require-novel").require_novel is True


def test_cli_elite_score_threshold_defines_who_is_elite(run_dir, capsys):
    base = ["--run-dir", str(run_dir), "--round", "2", "--elite-size", "4"]
    assert run_cli(parse(*base)) == 0
    assert "no elite threshold declared" in capsys.readouterr().out
    assert run_cli(parse(*base, "--elite-score-threshold", "-9.5")) == 0
    assert "no elite threshold declared" not in capsys.readouterr().out
    analysis = json.loads((run_dir / "round_002" / "docking_analysis.json").read_text())
    assert analysis["elites"]["threshold_declared"] is True and analysis["elites"]["config"]["score_threshold"] == -9.5
    assert [m["candidate_id"] for m in analysis["elites"]["members"]] == [Q1, P2]  # Q2 at -9.1 misses the bar
    elites = json.loads((run_dir / "round_002" / "elites.json").read_text())
    assert elites["elite_config"]["score_threshold"] == -9.5 and elites["summary"].endswith("2/4 elites")


class FractionDataset:
    """A DockstringDataset-shaped stand-in that can turn a top fraction into a score."""

    def __init__(self, signature=None):
        self.fractions = []
        self._signature = signature or {"backend": "stub", "target": "F2", "units": "kcal/mol", "direction": "minimize"}

    def lookup(self, smiles):
        return None

    def top_fraction(self, score):
        return 0.5

    def threshold_for_top_fraction(self, fraction):
        self.fractions.append(fraction)
        return -9.5

    def signature(self):
        return dict(self._signature)


def test_cli_dataset_top_fractions_become_absolute_bars(run_dir, monkeypatch, capsys):
    dataset = FractionDataset()
    calls = []
    monkeypatch.setattr(bridge, "_load_dataset", lambda path, target: calls.append((path, target)) or dataset)
    argv = ["--run-dir", str(run_dir), "--round", "2", "--dataset", "d.tsv", "--elite-dataset-top-fraction", "0.02",
            "--success-dataset-top-fraction", "0.05", "--elite-size", "4"]
    assert run_cli(parse(*argv)) == 0
    capsys.readouterr()
    assert calls == [("d.tsv", "F2")] and dataset.fractions == [0.02, 0.05]
    analysis = json.loads((run_dir / "round_002" / "docking_analysis.json").read_text())
    assert analysis["elites"]["config"]["score_threshold"] == -9.5 and analysis["elites"]["threshold_declared"] is True
    assert analysis["success"]["criteria"]["score_threshold"] == -9.5
    assert analysis["success"]["successful_candidate_ids"] == [Q1]  # -9.8 clears -9.5, -9.1 does not
    assert analysis["analysis_config"]["elite"]["score_threshold"] == -9.5


def test_cli_rejects_contradictory_or_unusable_threshold_options(run_dir, monkeypatch, capsys):
    monkeypatch.setattr(bridge, "_load_dataset", lambda path, target: pytest.fail("loaded the dataset for bad options"))
    cases = [
        (("--elite-score-threshold", "-9", "--elite-dataset-top-fraction", "0.1", "--dataset", "d.tsv"), "mutually exclusive"),
        (("--success-threshold", "-9", "--success-dataset-top-fraction", "0.1", "--dataset", "d.tsv"), "mutually exclusive"),
        (("--elite-dataset-top-fraction", "0.1"), "--elite-dataset-top-fraction needs --dataset"),
        (("--success-dataset-top-fraction", "0.1"), "--success-dataset-top-fraction needs --dataset"),
    ]
    for extra, message in cases:
        assert run_cli(parse("--run-dir", str(run_dir), *extra)) == 1
        out, err = capsys.readouterr()
        assert out == "" and err.startswith("error: ") and message in err and err.count("\n") == 1
    assert not (run_dir / "round_002").exists()
    # A dataset on another scale or target cannot supply a threshold for this run's endpoint.
    other = FractionDataset({"backend": "stub", "target": "F2", "units": "pIC50", "direction": "maximize"})
    monkeypatch.setattr(bridge, "_load_dataset", lambda path, target: other)
    assert run_cli(parse("--run-dir", str(run_dir), "--dataset", "d.tsv", "--elite-dataset-top-fraction", "0.1")) == 1
    err = capsys.readouterr().err
    assert "differ from this run's endpoint" in err and err.count("\n") == 1 and other.fractions == []


def test_cli_improvement_epsilon_changes_what_counts_as_an_improvement(run_dir, capsys):
    base = ["--run-dir", str(run_dir), "--round", "2", "--elite-size", "4"]
    assert run_cli(parse(*base)) == 0
    assert "improved: yes" in capsys.readouterr().out
    assert run_cli(parse(*base, "--improvement-epsilon", "0.25")) == 0  # round 2 beat the best by only 0.2
    assert "improved: no" in capsys.readouterr().out
    analysis = json.loads((run_dir / "round_002" / "docking_analysis.json").read_text())
    assert analysis["improvement"]["improved"] is False and analysis["analysis_config"]["improvement_epsilon"] == 0.25
    assert run_cli(parse(*base, "--improvement-epsilon", "-1")) == 1
    assert "improvement_epsilon" in capsys.readouterr().err


def test_cli_no_require_novel_keeps_known_molecules_in_the_success_count(run_dir, tmp_path, capsys):
    reference = tmp_path / "known.csv"
    reference.write_text(f"standard_smiles\n{A_F}\n")
    base = ["--run-dir", str(run_dir), "--round", "2", "--reference-csv", str(reference), "--success-threshold", "-9.0"]
    assert run_cli(parse(*base)) == 0
    analysis = json.loads((run_dir / "round_002" / "docking_analysis.json").read_text())
    assert analysis["success"]["successful_candidate_ids"] == [Q2]  # Q1 is in the reference
    assert run_cli(parse(*base, "--no-require-novel")) == 0
    analysis = json.loads((run_dir / "round_002" / "docking_analysis.json").read_text())
    assert analysis["success"]["successful_candidate_ids"] == sorted([Q1, Q2])
    assert analysis["success"]["criteria"]["require_novel"] is False
    capsys.readouterr()


def test_cli_in_run_baselines_only_ignores_dataset_baselines_for_success(run_dir, monkeypatch, capsys):
    class Hit:
        score, match = -8.5, "exact"

    class Dataset(FractionDataset):
        def lookup(self, smiles):
            return Hit() if smiles == canon(SEED_SMILES) else None
    monkeypatch.setattr(bridge, "_load_dataset", lambda path, target: Dataset())
    base = ["--run-dir", str(run_dir), "--round", "1", "--dataset", "d.tsv", "--require-parent-improvement"]
    assert run_cli(parse(*base)) == 0
    assert "Success: 1/2 docked" in capsys.readouterr().out
    first = json.loads((run_dir / "round_001" / "docking_analysis.json").read_text())
    assert first["success"]["successful_candidate_ids"] == [P1]  # beat its dataset baseline by 0.5
    assert run_cli(parse(*base, "--success-in-run-baselines-only")) == 0
    out = capsys.readouterr().out
    second = json.loads((run_dir / "round_001" / "docking_analysis.json").read_text())
    assert second["success"]["defined"] is False and "Success: undefined (parent improvement is required" in out
    assert second["success"]["criteria"]["baseline_sources"] == ["docked_in_run"]
    assert any(n.startswith("Success is undefined: parent improvement is required") for n in second["notes"])


def seed_scores_file(tmp_path, **overrides):
    portfolio = {"schema_version": 1, "target": "F2",
                 "roles": {"elite": [{"smiles": SEED_SMILES, "score": -8.5}, {"smiles": SEED_B_SMILES, "score": -7.0}],
                           "diverse": []}, **overrides}
    path = tmp_path / "seeds.json"
    path.write_text(json.dumps(portfolio))
    return path


def test_cli_seed_scores_file_supplies_baselines_and_the_seed_comparison(run_dir, tmp_path, capsys):
    path = seed_scores_file(tmp_path)
    assert run_cli(parse("--run-dir", str(run_dir), "--round", "1", "--seed-scores-file", str(path))) == 0
    out = capsys.readouterr().out
    assert "Seed baseline: -8.500 (dockstring_dataset); delta vs seed baseline +1.100" in out
    analysis = json.loads((run_dir / "round_001" / "docking_analysis.json").read_text())
    p1 = next(e for e in analysis["ranking"] if e["candidate_id"] == P1)
    assert p1["baseline_source"] == "dockstring_dataset" and p1["baseline_score"] == -8.5
    assert p1["parent_improvement"] == 0.5 and p1["parent_smiles"] == canon(SEED_SMILES)
    assert p1["parent_similarity"] == pytest.approx(tanimoto(A, SEED_SMILES), abs=1e-6)
    assert p1["nearest_seed_id"] == SEED_ID and p1["nearest_seed_similarity"] == p1["parent_similarity"]
    block = analysis["improvement"]
    assert block["seed_baseline"] == {"candidate_id": SEED_ID, "score": -8.5, "source": "dockstring_dataset"}
    assert block["delta_vs_seed_baseline"] == 1.1 and block["improved_vs_seed_baseline"] is True
    assert analysis["analysis_config"]["known_scores"]["n"] == 2 and analysis["similarity"]["n_seeds"] == 2
    assert [b["candidate_id"] for b in analysis["analysis_config"]["seed_baselines"]] == sorted([SEED_ID, SEED_B_ID])


def test_cli_seed_scores_file_errors_are_one_line(run_dir, tmp_path, capsys):
    cases = {"missing": tmp_path / "nowhere.json", "wrong target": seed_scores_file(tmp_path, target="DRD2")}
    broken = tmp_path / "broken.json"
    broken.write_text("{nope")
    cases["not json"] = broken
    messages = {}
    for name, path in cases.items():
        assert run_cli(parse("--run-dir", str(run_dir), "--round", "1", "--seed-scores-file", str(path))) == 1, name
        out, err = capsys.readouterr()
        assert out == "" and err.startswith("error: ") and err.count("\n") == 1, name
        messages[name] = err
    assert "target DRD2" in messages["wrong target"] and "target is F2" in messages["wrong target"]
    assert "not valid JSON" in messages["not json"] and "Cannot read" in messages["missing"]
    assert not (run_dir / "round_001").exists()


def test_write_round_analysis_passes_known_scores_through(run_dir):
    analysis = write_round_analysis(run_dir, 1, ELITE4, known_scores={canon(SEED_SMILES): -8.5})
    assert analysis["improvement"]["seed_baseline"]["score"] == -8.5
    written = json.loads((run_dir / "round_001" / "docking_analysis.json").read_text())
    assert written == analysis and written["analysis_config"]["known_scores"]["used"] is True


def test_a_malformed_reference_csv_is_a_one_line_error_not_a_traceback(run_dir, tmp_path, capsys, monkeypatch):
    big = tmp_path / "big.csv"
    big.write_text("standard_smiles\n" + "C" * 200000 + "\n")
    previous = csv.field_size_limit(131072)  # the default; another import may have raised it
    try:
        assert run_cli(parse("--run-dir", str(run_dir), "--reference-csv", str(big))) == 1
    finally:
        csv.field_size_limit(previous)
    out, err = capsys.readouterr()
    assert out == "" and err.startswith("error: Reference CSV is malformed") and err.count("\n") == 1
    # Whatever else raises csv.Error or RecursionError inside the command is reported the same way.
    for failure, expected in ((csv.Error("bad csv"), "error: bad csv"), (RecursionError(), "error: RecursionError")):
        def explode(args, failure=failure):
            raise failure
        monkeypatch.setattr(bridge, "_run", explode)
        assert run_cli(argparse.Namespace(run_dir=str(run_dir))) == 1
        out, err = capsys.readouterr()
        assert out == "" and err.strip().startswith("error: ") and err.count("\n") == 1
        assert expected.split(": ")[1] in err
