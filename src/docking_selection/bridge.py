"""Read the controller's SQLite run ledger without importing the controller.

The controller's ``state.py`` needs the POSIX-only ``fcntl`` module, so this package reads
``runs/<run_id>/state.sqlite`` directly with the standard library. Reading never writes to the
database:

* A path source (run directory or ``state.sqlite``) is opened with ``file:...?mode=ro`` plus
  ``PRAGMA query_only`` and closed in a ``finally``. The controller keeps its ledger in WAL mode,
  and SQLite needs a ``-shm`` index file to read a WAL database, so opening one in place may
  leave empty ``state.sqlite-shm`` / ``state.sqlite-wal`` sidecar files next to it. They hold no
  data and the controller reuses them.
* If the ledger cannot be opened in place (a read-only mount, an archived run, another user's
  directory: SQLite cannot create the ``-shm`` file there) the ledger and its ``-wal`` file are
  copied to a temporary directory and read from the copy, so nothing is created next to the
  original. The copy is exact for a ledger no process is writing; against a live writer in a
  directory that cannot be written it is best effort (the files' sizes and times are compared
  before and after copying, and the copy is retried or refused if they moved).
* A connection handed in by the controller (``store.db``) is used through a fresh cursor with
  positional column access, which works for both ``sqlite3.Row`` and plain tuples. Its
  ``row_factory`` is left alone, nothing is committed or rolled back, and it is not closed.

A stage's payload is trusted only when the stage ``status`` is ``completed``, and the
``selection_report`` stage additionally only when the same round's ``selection`` stage completed:
the controller saves the report *before* it completes the selection, so after a crash in between
the report describes a selection that never took effect. The reader tolerates what a crashed or
partly finished run leaves behind (missing or failed stages, rounds without screening, attempts
without a measurement, schema-invalid proposals, no manifest) but refuses a ledger that is
structurally broken (missing tables, malformed JSON, nesting too deep to parse) rather than guess.
The one exception is a round's stored ``summary`` (the controller's cost and budget digest), which is
context rather than evidence: when it is not valid JSON it is read as absent.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import csv
import json
import math
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile

from .fingerprints import DIRECTIONS
from .provenance import UNKNOWN, mode_for, provenance_lookup, seed_for
from .ranking import DockedRecord

LEDGER_FILENAME = "state.sqlite"
_TABLES = ("run", "rounds", "stages", "molecules", "attempts")
# Round statuses that mean the round ran to a conclusion (as opposed to pending/running/failed/interrupted).
FINISHED_STATUSES = ("completed", "completed_with_errors", "budget_exhausted", "no_candidates")
# SQLite primary result codes for "this database cannot be set up here": SQLITE_READONLY and
# SQLITE_CANTOPEN. Reading a WAL ledger in a directory that cannot hold its -shm file ends in one of them.
_CANNOT_OPEN_CODES = (8, 14)
_COPY_ATTEMPTS = 3


@dataclass(frozen=True)
class RunData:
    """Everything the analysis needs from one run, rebuilt from the ledger."""
    run_id: str | None
    target: str | None
    is_synthetic: bool
    rounds: dict[int, dict]
    molecules: dict[str, dict]
    attempts: list[dict]
    records: list[DockedRecord]
    baseline_records: list[DockedRecord] = field(default_factory=list)
    # ``rounds[round_id]`` holds ``status``, ``config``, ``rows``, ``generation``, ``selection``,
    # ``selection_report`` and ``summary`` (the controller's stored round summary as a dict, else None).


def _ledger_path(source):
    path = Path(source)
    if path.is_dir():
        path = path / LEDGER_FILENAME
    if not path.is_file():
        raise ValueError("Run ledger not found")
    return path


def open_readonly(source):
    """Open ``source`` (a run directory or a ``state.sqlite`` path) as a read-only connection.

    The caller owns the connection and must close it. ``read_run`` does this for path sources.
    """
    path = _ledger_path(source)
    try:
        connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        raise ValueError("Cannot open run ledger read-only") from None
    try:
        connection.execute("PRAGMA query_only = ON")
    except sqlite3.Error:
        connection.close()
        raise ValueError("Cannot open run ledger read-only") from None
    return connection


def _loads(text, what):
    if text is None:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        raise ValueError(f"Malformed JSON in run ledger {what}") from None
    except RecursionError:  # a hand-edited, absurdly nested document: as unreadable as any other bad JSON
        raise ValueError(f"Malformed JSON in run ledger {what} (nested too deeply)") from None


def _summary(text):
    """A round's stored summary as a dict, or ``None`` when it is absent, not JSON, or not an object."""
    try:
        value = json.loads(text) if isinstance(text, str) else None
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _valid_measurement(measurement):
    return (isinstance(measurement, dict) and _is_number(measurement.get("score"))
            and all(isinstance(measurement.get(k), str) and measurement[k] for k in ("endpoint", "units"))
            and measurement.get("direction") in DIRECTIONS)


def _read_tables(connection):
    """Raw ledger contents as plain Python values, read through one fresh cursor.

    ``sqlite3`` errors propagate so the caller can tell "cannot open here" from "not a ledger".
    """
    cursor = connection.cursor()
    try:
        tables = {row[0] for row in cursor.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not set(_TABLES) <= tables:
            raise ValueError("File is not a controller run ledger")
        manifest = [row[0] for row in cursor.execute("SELECT manifest FROM run WHERE id=1")]
        columns = {row[1] for row in cursor.execute("PRAGMA table_info(rounds)")}
        summary_column = "summary" if "summary" in columns else "NULL"
        rounds = [tuple(row) for row in cursor.execute(
            f"SELECT id, config, status, {summary_column} FROM rounds ORDER BY id")]
        stages = [tuple(row) for row in cursor.execute(
            "SELECT round_id, name, status, payload FROM stages ORDER BY round_id, name")]
        molecules = [tuple(row) for row in cursor.execute("SELECT id, payload FROM molecules ORDER BY rowid")]
        attempts = [tuple(row) for row in cursor.execute(
            "SELECT round_id, candidate_id, status, payload FROM attempts ORDER BY rowid")]
    finally:
        cursor.close()
    return manifest, rounds, stages, molecules, attempts


def _unreadable(error):
    """The ``ValueError`` for a ``sqlite3`` failure, naming SQLite's own reason when the file may be fine.

    A file SQLite calls corrupt or "not a database" is reported as not a ledger. An operational
    failure (locked, I/O error, cannot open) says so, because the file itself may be a perfectly good ledger.
    """
    if isinstance(error, sqlite3.OperationalError):
        return ValueError(f"Cannot read run ledger ({error})")
    return ValueError("File is not a readable run ledger")


def _fetch(connection):
    """``_read_tables`` with sqlite3 failures turned into ``ValueError``."""
    try:
        return _read_tables(connection)
    except sqlite3.DatabaseError as exc:
        raise _unreadable(exc) from None


def _cannot_open_in_place(error):
    code = getattr(error, "sqlite_errorcode", None)
    return isinstance(error, sqlite3.OperationalError) and isinstance(code, int) and code & 0xFF in _CANNOT_OPEN_CODES


def _stamp(*paths):
    """Size and modification time of each file (``None`` for a missing one)."""
    stamps = []
    for path in paths:
        try:
            info = path.stat()
        except FileNotFoundError:
            stamps.append(None)
        else:
            stamps.append((info.st_size, info.st_mtime_ns))
    return stamps


def _fetch_copy(path):
    """Read a ledger that cannot be opened in place from a private copy of it and its ``-wal`` file.

    The ``-shm`` index is not copied; SQLite rebuilds it from the ``-wal`` in the temporary
    directory. A writer that touched either file while it was being copied would make the copy
    inconsistent, so the files' stamps are compared before and after and the copy is retried.
    """
    wal = path.with_name(path.name + "-wal")
    for _ in range(_COPY_ATTEMPTS):
        before = _stamp(path, wal)
        with tempfile.TemporaryDirectory(prefix="ledger_copy_") as scratch:
            copy = Path(scratch) / LEDGER_FILENAME
            try:
                shutil.copyfile(path, copy)
                if before[1] is not None:
                    shutil.copyfile(wal, copy.with_name(copy.name + "-wal"))
            except FileNotFoundError:
                continue  # the writer checkpointed and removed the -wal between the stamp and the copy
            if _stamp(path, wal) != before:
                continue
            connection = open_readonly(copy)
            try:
                return _fetch(connection)
            finally:
                connection.close()
    raise ValueError("Run ledger kept changing while it was copied")


def _fetch_path(path):
    """Raw ledger contents for a path source: read in place, else from a copy (see ``_fetch_copy``)."""
    connection = open_readonly(path)
    try:
        return _read_tables(connection)
    except sqlite3.OperationalError as exc:
        if not _cannot_open_in_place(exc):
            raise _unreadable(exc) from None
    except sqlite3.DatabaseError as exc:
        raise _unreadable(exc) from None
    finally:
        connection.close()
    return _fetch_copy(path)


def _round_rows(stages, attempts_by_candidate):
    """Enriched candidate rows for one round from its stages and the ledger's attempts."""
    screening = stages.get("screening")
    rows = screening["payload"] if screening and screening["status"] == "completed" else []
    selection = stages.get("selection")
    selected_list = selection["payload"] if selection and selection["status"] == "completed" else None
    reasons = {}
    for item in selected_list if isinstance(selected_list, list) else []:
        if isinstance(item, dict) and isinstance(item.get("candidate_id"), str):
            reasons[item["candidate_id"]] = item.get("reason")
    enriched = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        cid = row.get("candidate_id")
        cid = cid if isinstance(cid, str) and cid else None
        stage = stages.get(f"prediction:{cid}") if cid else None
        prediction = stage["payload"] if stage and stage["status"] == "completed" and \
            isinstance(stage["payload"], dict) else None
        # Only the eligible row of a molecule carries its selection and docking; a duplicate row
        # shares the candidate_id but must not count the same attempt twice.
        primary = bool(row.get("eligible")) and cid is not None
        attempts = [a for a in attempts_by_candidate.get(cid, [])
                    if a.get("evaluation_role") != "seed_baseline"] if primary else []
        docking = next((a for a in attempts if a.get("status") == "completed"), attempts[0] if attempts else None)
        enriched.append({**row, "prediction": prediction,
                         "prediction_status": stage["status"] if stage else "not_requested",
                         "selected": primary and cid in reasons,
                         "selection_reason": reasons.get(cid) if primary else None,
                         "docking": docking})
    return enriched, selected_list if isinstance(selected_list, list) else None


def _records(attempts, rows_by_candidate, *, baselines=False):
    """One ``DockedRecord`` per candidate: its first completed attempt with a valid measurement."""
    records, seen = [], set()
    for attempt in attempts:
        if (attempt.get("evaluation_role") == "seed_baseline") != baselines:
            continue
        cid, measurement = attempt.get("candidate_id"), attempt.get("measurement")
        if attempt.get("status") != "completed" or not _valid_measurement(measurement):
            continue
        if not isinstance(cid, str) or not cid or cid in seen:
            continue
        smiles, round_id = attempt.get("canonical_smiles"), attempt.get("round_id")
        if not isinstance(smiles, str) or not smiles.strip() or type(round_id) is not int or round_id < 0:
            continue
        seen.add(cid)
        row, lookup = rows_by_candidate.get(cid, ({}, {}))
        proposal = row.get("proposal")
        parent = proposal.get("parent_id") if isinstance(proposal, dict) else None
        # Designer responses and proposals are LLM output: a seed or parent ID that is not a string
        # is bad provenance for this one molecule, not a reason to refuse the whole ledger.
        seed = seed_for(row, lookup) if row else None
        prediction = row.get("prediction") or {}
        predicted_ok = _valid_measurement(prediction)
        records.append(DockedRecord(
            candidate_id=cid, smiles=smiles, score=float(measurement["score"]),
            endpoint=measurement["endpoint"], units=measurement["units"], direction=measurement["direction"],
            round_id=round_id, mode=mode_for(row, lookup) if row else UNKNOWN,
            seed_id=seed if isinstance(seed, str) and seed else None,
            parent_id=parent if isinstance(parent, str) and parent else None,
            predicted_score=float(prediction["score"]) if predicted_ok else None,
            predicted_endpoint=prediction["endpoint"] if predicted_ok else None,
            predicted_units=prediction["units"] if predicted_ok else None,
            predicted_direction=prediction["direction"] if predicted_ok else None))
    return sorted(records, key=lambda r: (r.round_id, r.candidate_id))


def _build(raw, fallback_run_id):
    manifest_text, round_table, stage_table, molecule_table, attempt_table = raw
    manifest = _loads(manifest_text[0], "manifest") if manifest_text else None
    manifest = manifest if isinstance(manifest, dict) else {}
    components = manifest.get("components") if isinstance(manifest.get("components"), dict) else {}
    is_synthetic = any(bool(components.get(name, {}).get("is_synthetic", False))
                       for name in ("predictor", "docker") if isinstance(components.get(name), dict))
    stages_by_round: dict[int, dict] = {}
    for round_id, name, status, payload in stage_table:
        stages_by_round.setdefault(round_id, {})[name] = {"status": status, "payload": _loads(payload, "stage")}
    molecules = {}
    for cid, payload in molecule_table:
        value = _loads(payload, "molecule")
        if not isinstance(value, dict):
            raise ValueError("Molecule payload in run ledger is not an object")
        molecules[cid] = value
    attempts = []
    for round_id, candidate_id, status, payload in attempt_table:
        value = _loads(payload, "attempt")
        if not isinstance(value, dict):
            raise ValueError("Attempt payload in run ledger is not an object")
        attempts.append({"round_id": round_id, "candidate_id": candidate_id, "status": status, **value})
    attempts_by_candidate: dict[str, list[dict]] = {}
    for attempt in attempts:
        attempts_by_candidate.setdefault(attempt.get("candidate_id"), []).append(attempt)

    rounds, rows_by_candidate, run_id, target = {}, {}, None, manifest.get("target")
    for round_id, config_text, status, summary_text in round_table:
        config = _loads(config_text, "round config")
        config = config if isinstance(config, dict) else {}
        run_id = run_id or (config["run_id"] if isinstance(config.get("run_id"), str) else None)
        target = target if isinstance(target, str) and target else (
            config["target"] if isinstance(config.get("target"), str) else None)
        stages = stages_by_round.get(round_id, {})
        rows, selection = _round_rows(stages, attempts_by_candidate)
        generation = stages.get("generation")
        generation = generation["payload"] if generation and generation["status"] == "completed" and \
            isinstance(generation["payload"], dict) else None
        report = stages.get("selection_report")
        report = report["payload"] if report and report["status"] == "completed" and \
            isinstance(report["payload"], dict) else None
        # The report is saved before the selection completes. Without a completed selection no molecule
        # was chosen or docked on its strength, so showing it would contradict the funnel.
        selection_stage = stages.get("selection")
        if not (selection_stage and selection_stage["status"] == "completed"):
            report = None
        rounds[round_id] = {"status": status, "config": config, "rows": rows, "generation": generation,
                            "selection": selection, "selection_report": report,
                            "summary": _summary(summary_text)}
        baseline_stage = stages.get("seed_baseline")
        if baseline_stage and baseline_stage["status"] == "completed":
            reference = baseline_stage["payload"]
            if isinstance(reference, dict) and isinstance(reference.get("candidate_id"), str):
                attempt = next((a for a in attempts_by_candidate.get(reference["candidate_id"], [])
                                if a["round_id"] <= round_id), {})
                rounds[round_id]["seed_baseline"] = {
                    **reference, "status": "not_attempted", "measurement": None, "artifacts": {}, **attempt}
        lookup = provenance_lookup(generation)
        for row in rows:
            if row.get("eligible") and isinstance(row.get("candidate_id"), str):
                rows_by_candidate.setdefault(row["candidate_id"], (row, lookup))
    return RunData(run_id=run_id or fallback_run_id, target=target if isinstance(target, str) else None,
                   is_synthetic=is_synthetic, rounds=rounds, molecules=molecules, attempts=attempts,
                   records=_records(attempts, rows_by_candidate),
                   baseline_records=_records(attempts, rows_by_candidate, baselines=True))


def read_run(source):
    """Rebuild a ``RunData`` from a run directory, a ``state.sqlite`` path, or an open connection.

    Per round the rows are the completed ``screening`` payload enriched with the round's
    ``prediction:<id>`` stages, the ``selection`` payload and the matching docking attempt (the first
    completed attempt for the candidate, else the first attempt). ``records`` has one entry per
    candidate whose first completed attempt carries a valid measurement, sorted by round and ID.
    ``run_id`` comes from the stored round configs, falling back to the run directory name. A
    ledger in a directory SQLite cannot write to is read from a temporary copy (see the module docstring).
    """
    if isinstance(source, sqlite3.Connection):
        return _build(_fetch(source), None)
    path = _ledger_path(source)
    return _build(_fetch_path(path), path.resolve().parent.name)


def add_cli_arguments(parser):
    """Register the ``analyze`` options on ``parser``."""
    parser.add_argument("--run-dir", required=True, help="run directory containing state.sqlite")
    parser.add_argument("--round", dest="round_id", type=int, default=None,
                        help="round to analyze (default: the latest finished round)")
    parser.add_argument("--elite-size", type=int, default=10, help="maximum elite archive size")
    parser.add_argument("--niche-similarity", type=float, default=0.70,
                        help="Tanimoto above which a worse molecule is dominated by an elite (1.0 disables)")
    parser.add_argument("--elite-score-threshold", type=float, default=None,
                        help="score bar for elite status, in the endpoint's units and direction (default: none, "
                             "so the archive is just the diverse top-N so far)")
    parser.add_argument("--elite-dataset-top-fraction", type=float, default=None,
                        help="elite bar = the score of the top fraction of the DOCKSTRING dataset (needs --dataset; "
                             "exclusive with --elite-score-threshold)")
    parser.add_argument("--success-threshold", type=float, default=None,
                        help="score bar for success, in the endpoint's units and direction")
    parser.add_argument("--success-dataset-top-fraction", type=float, default=None,
                        help="success bar = the score of the top fraction of the DOCKSTRING dataset (needs --dataset; "
                             "exclusive with --success-threshold)")
    parser.add_argument("--require-parent-improvement", action="store_true",
                        help="a molecule succeeds only if it beats its parent")
    parser.add_argument("--success-in-run-baselines-only", action="store_true",
                        help="with --require-parent-improvement, only a parent docked in this run is a usable "
                             "baseline (dataset baselines are noisier and do not count)")
    parser.add_argument("--require-novel", action=argparse.BooleanOptionalAction, default=True,
                        help="a molecule succeeds only if it is not in the reference set, when one is given "
                             "(default: on)")
    parser.add_argument("--improvement-epsilon", type=float, default=0.0,
                        help="margin (endpoint units) the run-best must beat to count as an improvement")
    parser.add_argument("--dataset", default=None,
                        help="DOCKSTRING dataset TSV for parent baselines and top-fraction context")
    parser.add_argument("--seed-scores-file", default=None,
                        help="JSON from `python -m docking_selection seeds` (or a {smiles: score} map) giving the "
                             "known scores of seed molecules, used as baselines and for the seed comparison")
    parser.add_argument("--reference-csv", default=None,
                        help="CSV of known molecules used for novelty (column from --reference-column)")
    parser.add_argument("--reference-column", default="standard_smiles")
    parser.add_argument("--out-dir", default=None, help="output directory (default: <run-dir>/round_NNN)")


def _load_dataset(path, target):
    """Load the DOCKSTRING dataset lazily so the rest of the package never needs it."""
    try:
        from .dockstring_data import DatasetUnavailable, DockstringDataset
    except ImportError:
        raise ValueError("The DOCKSTRING dataset module is unavailable") from None
    try:
        return DockstringDataset.load(path, target)
    except DatasetUnavailable as exc:
        raise ValueError(str(exc)) from None


def _load_reference(path, column):
    from .reference_set import ReferenceSet
    try:
        with Path(path).open(newline="", encoding="utf-8-sig") as handle:  # tolerate a spreadsheet's byte-order mark
            reader = csv.DictReader(handle)
            if column not in (reader.fieldnames or ()):
                raise ValueError("Reference CSV lacks the requested column")
            return ReferenceSet((row[column] for row in reader), label="reference_csv")
    except csv.Error as exc:  # an oversized field, a stray NUL: a bad file, not a crash
        raise ValueError(f"Reference CSV is malformed ({exc})") from None


def _default_round(run):
    finished = [r for r, data in sorted(run.rounds.items()) if data["status"] in FINISHED_STATUSES]
    if not finished:
        raise ValueError("No finished round found; pass --round")
    return finished[-1]


def run_cli(args):
    """Run the ``analyze`` command; return 0 on success, 1 with a one-line stderr message on error."""
    try:
        return _run(args)
    except (ValueError, OSError, sqlite3.Error, csv.Error, RecursionError) as exc:
        message = " ".join(str(exc).split()) or type(exc).__name__
        print(f"error: {message}", file=sys.stderr)
        return 1


def _check_threshold_options(options):
    """Reject contradictory or unusable threshold options before any file is read."""
    for absolute, fraction in (("elite_score_threshold", "elite_dataset_top_fraction"),
                               ("success_threshold", "success_dataset_top_fraction")):
        flags = tuple("--" + name.replace("_", "-") for name in (absolute, fraction))
        if options[absolute] is not None and options[fraction] is not None:
            raise ValueError(f"{flags[0]} and {flags[1]} are mutually exclusive")
        if options[fraction] is not None and not options["dataset"]:
            raise ValueError(f"{flags[1]} needs --dataset (the fraction is taken of the DOCKSTRING dataset's scores)")


def _run(args):
    from .analysis import (
        AnalysisConfig, SuccessCriteria, analyze_round, dataset_threshold, load_known_scores, round_output_dir,
        summarize_analysis, write_analysis_files)
    from .ranking import EliteConfig
    options = {"round_id": None, "elite_size": 10, "niche_similarity": 0.70, "elite_score_threshold": None,
               "elite_dataset_top_fraction": None, "success_threshold": None, "success_dataset_top_fraction": None,
               "require_parent_improvement": False, "success_in_run_baselines_only": False, "require_novel": True,
               "improvement_epsilon": 0.0, "parent_rsi_near_margin": 1.0, "dataset": None,
               "seed_scores_file": None, "reference_csv": None,
               "reference_column": "standard_smiles", "out_dir": None, **vars(args)}
    _check_threshold_options(options)
    run_dir = Path(options["run_dir"])
    run = read_run(run_dir)
    round_id = options["round_id"] if options["round_id"] is not None else _default_round(run)
    if round_id not in run.rounds:
        raise ValueError("Round not found in run")
    dataset = _load_dataset(options["dataset"], run.target or "F2") if options["dataset"] else None
    known_scores = (load_known_scores(options["seed_scores_file"], target=run.target)
                    if options["seed_scores_file"] else None)
    thresholds = {}
    first = next((r for r in run.records if r.round_id <= round_id), None)
    endpoint = None if first is None else {"endpoint": first.endpoint, "units": first.units,
                                           "direction": first.direction}
    for name, fraction in (("elite", options["elite_dataset_top_fraction"]),
                           ("success", options["success_dataset_top_fraction"])):
        if fraction is not None:
            thresholds[name] = dataset_threshold(dataset, fraction, endpoint=endpoint, target=run.target)
    elite_threshold = thresholds.get("elite", options["elite_score_threshold"])
    success_threshold = thresholds.get("success", options["success_threshold"])
    sources = ("docked_in_run",) if options["success_in_run_baselines_only"] else ("docked_in_run", "dockstring_dataset")
    config = AnalysisConfig(
        elite=EliteConfig(max_size=options["elite_size"], niche_similarity=options["niche_similarity"],
                          score_threshold=elite_threshold),
        success=SuccessCriteria(score_threshold=success_threshold,
                                require_parent_improvement=bool(options["require_parent_improvement"]),
                                require_novel=bool(options["require_novel"]), baseline_sources=sources),
        improvement_epsilon=options["improvement_epsilon"],
        parent_rsi_near_margin=options.get("parent_rsi_near_margin", 1.0),
    )
    reference = (_load_reference(options["reference_csv"], options["reference_column"])
                 if options["reference_csv"] else None)
    analysis = analyze_round(run, round_id, config, reference=reference, dataset=dataset, known_scores=known_scores)
    out_dir = Path(options["out_dir"]) if options["out_dir"] else round_output_dir(run_dir, round_id)
    paths = write_analysis_files(analysis, out_dir)
    print(summarize_analysis(analysis))
    for path in paths:
        print(f"wrote {path}")
    return 0
