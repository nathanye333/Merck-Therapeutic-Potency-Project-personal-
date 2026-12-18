"""SQLite is authoritative. CSV/JSON exports can always be rebuilt from it."""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
from pathlib import Path
import sqlite3
import threading


def now():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    # Stable key order makes settings comparable and gives equivalent inputs the same hash.
    return json.dumps(value, allow_nan=False, sort_keys=True)


def digest(value):
    return hashlib.sha256(encode(value).encode()).hexdigest()


def file_hash(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def write_text(path, text):
    """Replace an export only after its complete contents have been written."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(text)
    temporary.replace(path)


def write_json(path, value):
    write_text(path, json.dumps(value, indent=2, allow_nan=False, sort_keys=True) + "\n")


@contextmanager
def run_lock(directory):
    """The OS releases this lock on exit, including an unclean process death."""
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".run.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Another controller is already running this run_id") from None
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


class ExperimentStore:
    """Persist progress for one run across process restarts.

    run/rounds hold settings and summaries; stages hold reusable step outputs.
    molecules holds identities/lineage, attempts holds charged docking slots,
    and events records stage transitions and timings for inspection.
    """
    def __init__(self, path):
        # check_same_thread=False + _lock: parallel docking threads share one connection.
        self._lock = threading.RLock()
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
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
            CREATE TABLE IF NOT EXISTS run_round_limit_extensions (
                first_round INTEGER PRIMARY KEY, previous_manifest TEXT NOT NULL,
                manifest TEXT NOT NULL, created_at TEXT NOT NULL);
        """)

    def initialize(self, config, signatures, *, generator_source_transition=None):
        """Reject changed settings so resuming cannot mix incompatible calculations."""
        manifest = {"schema_version": 1, "target": config.target,
                    "docking_budget": config.docking_budget, "components": signatures}
        if config.docking_budget_scope == "round":
            manifest["docking_budget_scope"] = "round"
        with self._lock, self.db:
            row = self.db.execute("SELECT manifest FROM run WHERE id=1").fetchone()
            if row:
                prior = self.db.execute("""SELECT manifest FROM run_round_limit_extensions
                    WHERE first_round<=? ORDER BY first_round DESC LIMIT 1""", (config.round_id,)).fetchone()
                effective = prior[0] if prior else row[0]
                if effective != encode(manifest):
                    before, after = json.loads(effective), json.loads(encode(manifest))
                    old_plan = before.get("components", {}).get("generator", {}).get("planner", {})
                    new_plan = after.get("components", {}).get("generator", {}).get("planner", {})
                    old_limit, new_limit = old_plan.get("max_rounds"), new_plan.get("max_rounds")
                    last_round = self.db.execute("SELECT COALESCE(MAX(id),0) FROM rounds").fetchone()[0]
                    # Allow only explicit transitions at a new round boundary.
                    old_generator = before.get("components", {}).get("generator", {})
                    new_generator = after.get("components", {}).get("generator", {})
                    source_keys = ("adapter_sha256", "source_sha256")
                    old_source = {key: old_generator.get(key) for key in source_keys}
                    new_source = {key: new_generator.get(key) for key in source_keys}
                    source_update = (
                        old_source != new_source
                        and generator_source_transition == {"from": old_source, "to": new_source}
                        and all(old_source.values()) and all(new_source.values())
                    )
                    limit_increase = (
                        type(old_limit) is int and type(new_limit) is int
                        and new_limit > old_limit and new_limit >= config.round_id
                    )
                    if source_update:
                        old_generator.update(new_source)
                    if limit_increase:
                        old_plan["max_rounds"] = new_limit
                    if (config.round_id <= last_round or before != after
                            or not (limit_increase or source_update)):
                        raise ValueError("Run configuration or component version changed; use a new run_id")
                    self.db.execute("INSERT INTO run_round_limit_extensions VALUES (?,?,?,?)",
                                    (config.round_id, effective, encode(manifest), now()))
            self.db.execute("INSERT OR IGNORE INTO run VALUES (1,?)", (encode(manifest),))
            row = self.db.execute("SELECT config FROM rounds WHERE id=?", (config.round_id,)).fetchone()
            if row and row[0] != encode(config.to_dict()):
                raise ValueError("Round configuration changed; use a new round_id")
            self.db.execute("INSERT OR IGNORE INTO rounds VALUES (?,?,?,?,?,NULL)",
                            (config.round_id, encode(config.to_dict()), "pending", now(), now()))
        return manifest

    def event(self, round_id, kind, payload):
        with self._lock, self.db:
            self.db.execute("INSERT INTO events(round_id,timestamp,kind,payload) VALUES (?,?,?,?)",
                            (round_id, now(), kind, encode(payload)))

    def stage(self, round_id, name):
        with self._lock:
            row = self.db.execute("SELECT * FROM stages WHERE round_id=? AND name=?", (round_id, name)).fetchone()
            return {**dict(row), "payload": json.loads(row["payload"])} if row else None

    def payload(self, round_id, name, fallback=None):
        stage = self.stage(round_id, name)
        return stage["payload"] if stage and stage["status"] == "completed" else fallback

    def set_stage(self, round_id, name, status, payload):
        with self._lock:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO stages VALUES (?,?,?,?,?)",
                                (round_id, name, status, encode(payload), now()))
            self.event(round_id, "stage", {"stage": name, "status": status})

    def set_round(self, round_id, status, summary=None):
        with self._lock, self.db:
            self.db.execute("UPDATE rounds SET status=?,updated=?,summary=? WHERE id=?",
                            (status, now(), encode(summary) if summary is not None else None, round_id))

    def molecule_ids(self):
        with self._lock:
            return {r[0] for r in self.db.execute("SELECT id FROM molecules")}

    def docked_molecule_ids(self):
        """Candidate IDs that consumed a docking attempt (any attempt status).

        Used for screening duplicates: undocked leftovers may be re-proposed.
        """
        with self._lock:
            return {
                r[0]
                for r in self.db.execute("SELECT DISTINCT candidate_id FROM attempts")
                if r[0]
            }

    def add_molecule(self, round_id, row):
        with self._lock, self.db:
            self.db.execute("INSERT OR IGNORE INTO molecules VALUES (?,?,?)",
                            (row["candidate_id"], round_id, encode(row)))

    def remaining(self, limit, round_id=None):
        # None preserves the original run-wide cap; all reserved/failed attempts count.
        with self._lock:
            used = self.db.execute(
                "SELECT COUNT(*) FROM attempts" + (" WHERE round_id=?" if round_id is not None else ""),
                (round_id,) if round_id is not None else (),
            ).fetchone()[0]
            return limit - used

    def attempt(self, key):
        with self._lock:
            row = self.db.execute("SELECT payload FROM attempts WHERE cache_key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else None

    def reserve(self, round_id, key, candidate, limit, *, budget_round_id=None):
        """Atomically check the budget and save a charged slot before docking starts."""
        with self._lock:
            with self.db:
                # Acquire the write lock before checking: another caller cannot spend this slot.
                self.db.execute("BEGIN IMMEDIATE")
                if self.attempt(key) is not None:
                    raise RuntimeError("Attempt already reserved")
                if self.remaining(limit, budget_round_id) <= 0:
                    return None
                payload = {"candidate_id": candidate["candidate_id"],
                           "canonical_smiles": candidate["canonical_smiles"],
                           "round_id": round_id, "status": "running", "measurement": None,
                           "artifacts": {}, "started_at": now()}
                if candidate.get("evaluation_role") == "seed_baseline":
                    payload["evaluation_role"] = "seed_baseline"
                self.db.execute("INSERT INTO attempts VALUES (?,?,?,?,?)",
                                (key, round_id, candidate["candidate_id"], "running", encode(payload)))
            self.event(round_id, "docking_reserved", {"candidate_id": candidate["candidate_id"]})
            return payload

    def finish(self, key, payload):
        with self._lock:
            with self.db:
                self.db.execute("UPDATE attempts SET status=?,payload=? WHERE cache_key=?",
                                (payload["status"], encode(payload), key))
            self.event(payload["round_id"], "docking_finished",
                       {"candidate_id": payload["candidate_id"], "status": payload["status"]})

    def attempts(self):
        with self._lock:
            return [json.loads(r[0]) for r in self.db.execute("SELECT payload FROM attempts ORDER BY rowid")]

    def events(self):
        with self._lock:
            return [{**dict(r), "payload": json.loads(r["payload"])}
                    for r in self.db.execute("SELECT * FROM events ORDER BY id")]

    def close(self):
        with self._lock:
            self.db.close()
