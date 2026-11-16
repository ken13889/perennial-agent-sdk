"""Durable, ordered, data-preserving application workflow state.

The local lab is single-process in normal use, but an asyncio lock is not durable: a crash
between a quality comparison and a review submission must be recoverable, and two
processes must not race a JSON replace. This store owns the authoritative phase, a
monotonic operation fence, process ownership of the active operation, and the retained
review-submission identity.

Rules this module enforces:

* Opening a second instance never revokes a live, unexpired lease. Recovery applies only
  to expired leases; a random instance token is not proof of process death.
* Claim, renew, transition and release are all fenced: a stale worker whose lease was
  taken over cannot change phase, submission state or a derived summary.
* Unsupported, partial, tampered or future-versioned stores are rejected read-only,
  before any CREATE, ALTER, bookkeeping write or persistent PRAGMA change.
* Migrations are ordered, checksummed and atomic. A recognized legacy store is upgraded
  deliberately; historical markers are never silently recomputed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

PHASES = (
    "queued",                  # accepted; work has not started
    "evaluating",              # inference / trials / comparison in progress
    "finalizing_observation",  # flush + reconcile observation before review
    "review_submitting",       # review package bound and submission in flight
    "awaiting_review",         # pending human/test decision
    "approved_ready",          # approved, effect not started
    "executing",               # approval claimed / effect in progress
    "not_eligible",            # terminal: the comparison cannot be promoted
    "blocked",                 # terminal: required evidence is missing; fail closed
    "review_retryable",        # recoverable: review submission/finalization can be retried
    "interrupted",             # recoverable: the process stopped mid-operation
    "failed",                  # terminal: execution failed
    "cancelled",               # terminal: the review request was cancelled
    "expired",                 # terminal: the review request expired
    "denied",                  # terminal: reviewer denied
    "succeeded",               # terminal: the local effect was applied exactly once
    "effect_uncertain",        # terminal: approval exists but the effect outcome is unknown
)
TERMINAL_PHASES = frozenset({"not_eligible", "blocked", "failed", "denied", "succeeded",
                             "effect_uncertain", "cancelled", "expired"})
# Phases for which a durable comparison checkpoint exists.
EVALUATED_PHASES = frozenset({
    "finalizing_observation", "review_submitting", "awaiting_review", "approved_ready",
    "executing", "review_retryable", "interrupted", "blocked", "not_eligible", "denied",
    "succeeded", "effect_uncertain", "cancelled", "expired"})

Phase = Literal["queued", "evaluating", "finalizing_observation", "review_submitting",
                "awaiting_review", "approved_ready", "executing", "not_eligible", "blocked",
                "review_retryable", "interrupted", "failed", "cancelled", "expired", "denied",
                "succeeded", "effect_uncertain"]

# Which phase a recovered operation becomes, per its interrupted phase.
_RECOVERY = {
    "evaluating": "interrupted",
    "finalizing_observation": "review_retryable",
    "review_submitting": "review_retryable",
    "executing": "review_retryable",
}

# Ordered, append-only migrations. Version 1 is the historical shape; version 2 adds the
# operation fence. Checksums are sha256 of the exact statements below.
_MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (
        1,
        (
            "CREATE TABLE runs ("
            " run_id TEXT PRIMARY KEY,"
            " phase TEXT NOT NULL,"
            " revision INTEGER NOT NULL DEFAULT 1,"
            " operation_owner TEXT,"
            " operation_kind TEXT,"
            " operation_started_at REAL,"
            " operation_expires_at REAL,"
            " reason TEXT,"
            " review_error TEXT,"
            " updated_at REAL NOT NULL)",
            "CREATE TABLE review_submissions ("
            " run_id TEXT NOT NULL,"
            " generation INTEGER NOT NULL,"
            " submission_key TEXT NOT NULL,"
            " expected_request_id TEXT NOT NULL,"
            " binding_sha256 TEXT NOT NULL,"
            " request_id TEXT,"
            " action_sha256 TEXT,"
            " state TEXT NOT NULL,"
            " created_at REAL NOT NULL,"
            " updated_at REAL NOT NULL,"
            " PRIMARY KEY (run_id, generation))",
            "CREATE UNIQUE INDEX review_submissions_key ON review_submissions(submission_key)",
        ),
    ),
    (
        2,
        (
            "ALTER TABLE runs ADD COLUMN fence INTEGER NOT NULL DEFAULT 0",
        ),
    ),
)
_HEAD = _MIGRATIONS[-1][0]
_EXPECTED_CHECKSUMS = {
    version: hashlib.sha256("\n".join(statements).encode()).hexdigest()
    for version, statements in _MIGRATIONS
}
# The original v1 implementation stored the length of its exact multiline script.
# Freeze the recorded value; recomputing it from reformatted SQL rejects real stores.
_V1_LENGTH_MARKER = "969"

_METADATA = (
    "CREATE TABLE IF NOT EXISTS schema_migrations ("
    " version INTEGER PRIMARY KEY,"
    " applied_at REAL NOT NULL,"
    " checksum TEXT NOT NULL,"
    " checksum_kind TEXT NOT NULL DEFAULT 'sha256')"
)
_APP_TABLES = frozenset({"runs", "review_submissions", "schema_migrations"})


class UnsupportedAppSchema(RuntimeError):
    """The store is not a supported complete app-state schema; nothing was mutated."""


class WorkflowConflict(RuntimeError):
    """Another live operation owns this run, or the fence/revision moved underneath us."""


@dataclass(frozen=True)
class Token:
    """Fenced ownership of one run's active operation."""

    run_id: str
    owner: str
    fence: int


def _columns(connection: sqlite3.Connection, table: str) -> dict[str, str]:
    return {row[1]: (row[2] or "").upper()
            for row in connection.execute(f"PRAGMA table_info({table})")}


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _ddl_tokens(sql: str) -> tuple[str, ...]:
    """Ignore layout/identifier quoting while preserving SQL string literals."""
    tokens = re.findall(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`[^`]*`|\[[^\]]*\]|\w+|[^\s]", sql)
    return tuple(token if token.startswith("'") else (
        token[1:-1].casefold() if token.startswith(('"', '`', '[')) else token.casefold()
    ) for token in tokens)


def _schema_signature(connection: sqlite3.Connection, table: str) -> tuple:
    columns = tuple(tuple(row)[1:] for row in connection.execute(f"PRAGMA table_info({table})"))
    indexes = []
    for row in connection.execute(f"PRAGMA index_list({table})"):
        name, unique, origin, partial = row[1:5]
        # Index identifiers are inspected, never interpolated without SQL quoting.
        quoted = '"' + name.replace('"', '""') + '"'
        keys = tuple((item[2], item[3], item[4]) for item in
                     connection.execute(f"PRAGMA index_xinfo({quoted})") if item[5])
        indexes.append((name if origin == "c" else origin, unique, partial, keys))
    sql = connection.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return columns, tuple(sorted(indexes)), _ddl_tokens(sql[0]) if sql else ()


def _signature_matches(connection: sqlite3.Connection, version: int) -> bool:
    """Compare complete definitions against SQLite's interpretation of known DDL."""
    expected = sqlite3.connect(":memory:")
    try:
        for number, statements in _MIGRATIONS:
            if number <= version:
                for statement in statements:
                    expected.execute(statement)
        for table in ("runs", "review_submissions"):
            if _schema_signature(connection, table) != _schema_signature(expected, table):
                return False
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' LIMIT 1").fetchone():
            return False
        actual = _schema_signature(connection, "schema_migrations")
        # Both the original metadata and its explicit additive upgrade are known.
        metadata_variants = (
            "CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at REAL NOT NULL, checksum TEXT NOT NULL)",
            _METADATA,
            _METADATA.replace("'sha256'", "'legacy-length'"),
        )
        for statement in metadata_variants:
            expected.execute("DROP TABLE IF EXISTS schema_migrations")
            expected.execute(statement)
            if actual == _schema_signature(expected, "schema_migrations"):
                return True
        return False
    finally:
        expected.close()


class AppState:
    """Authoritative durable workflow state for retained runs."""

    def __init__(self, root: Path, *, lease_seconds: float = 900.0,
                 clock: Callable[[], float] = time.time) -> None:
        self.root = root
        self.path = root / "app-state.db"
        self.lease_seconds = lease_seconds
        self._clock = clock
        self._conn: sqlite3.Connection | None = None
        self._instance = uuid.uuid4().hex
        self._lock = threading.RLock()

    # -- preflight and migration ------------------------------------------
    def initialize(self) -> list[str]:
        """Validate or create the store, then recover only expired operations.

        Raises :class:`UnsupportedAppSchema` without mutation for an unknown, partial or
        tampered store. Returns the run IDs whose expired operation was recovered.
        """
        self.root.mkdir(parents=True, exist_ok=True)
        with self._file_lock():
            exists = self.path.exists()
            if exists:
                self._preflight()
            connection = self._connect()
            try:
                # Metadata upgrades and ordered schema steps commit together. A failed
                # step leaves the recognized input store exactly as it was.
                with self._transaction(connection):
                    connection.execute(_METADATA)
                    if "checksum_kind" not in _columns(connection, "schema_migrations"):
                        connection.execute(
                            "ALTER TABLE schema_migrations ADD COLUMN "
                            "checksum_kind TEXT NOT NULL DEFAULT 'legacy-length'")
                    self._apply_pending(connection)
                    self._verify_head(connection)
                return self._recover(connection)
            except BaseException:
                self.close()
                raise

    def _preflight(self) -> None:
        """Read-only validation. Never writes, never changes a PRAGMA."""
        uri = f"file:{self.path.as_posix()}?mode=ro"
        try:
            connection = sqlite3.connect(uri, uri=True, timeout=10)
        except sqlite3.Error as exc:  # pragma: no cover - unreadable file
            raise UnsupportedAppSchema("app-state store cannot be opened read-only") from exc
        try:
            tables = _tables(connection)
            if not tables:
                raise UnsupportedAppSchema("existing app-state store has no schema")
            missing = _APP_TABLES - tables
            extra = tables - _APP_TABLES
            if missing or extra:
                raise UnsupportedAppSchema(
                    "app-state store has an unsupported table set: "
                    + ", ".join(sorted(missing | extra)))
            if "checksum_kind" in {row[1] for row in connection.execute(
                    "PRAGMA table_info(schema_migrations)")}:
                rows = list(connection.execute(
                    "SELECT version, checksum, checksum_kind FROM schema_migrations "
                    "ORDER BY version"))
            else:
                rows = [(version, checksum, None) for version, checksum in connection.execute(
                    "SELECT version, checksum FROM schema_migrations ORDER BY version")]
            versions = [int(row[0]) for row in rows]
            if not versions:
                raise UnsupportedAppSchema("app-state store has no migration history")
            if versions[-1] > _HEAD:
                raise UnsupportedAppSchema(
                    f"app-state store declares unsupported version {versions[-1]}")
            if versions != list(range(1, versions[-1] + 1)):
                raise UnsupportedAppSchema("app-state migration history has gaps or is unordered")
            for version, checksum, kind in rows:
                version = int(version)
                if checksum == _EXPECTED_CHECKSUMS[version] and kind == "sha256":
                    continue
                if version == 1 and checksum == _V1_LENGTH_MARKER and kind in (None, "legacy-length"):
                    continue
                raise UnsupportedAppSchema(
                    f"app-state migration {version} definition was changed or is unknown")
            if not _signature_matches(connection, versions[-1]):
                raise UnsupportedAppSchema("app-state store is structurally incomplete")
        except sqlite3.DatabaseError as exc:
            raise UnsupportedAppSchema("app-state metadata or schema is incomplete") from exc
        finally:
            connection.close()

    def _apply_pending(self, connection: sqlite3.Connection) -> None:
        applied = {int(row[0]) for row in connection.execute(
            "SELECT version FROM schema_migrations")}
        for version, statements in _MIGRATIONS:
            if version in applied:
                continue
            for statement in statements:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO schema_migrations(version, applied_at, checksum, checksum_kind) "
                "VALUES (?, ?, ?, 'sha256')",
                (version, self._clock(), _EXPECTED_CHECKSUMS[version]))

    def _verify_head(self, connection: sqlite3.Connection) -> None:
        versions = [int(row[0]) for row in connection.execute(
            "SELECT version FROM schema_migrations ORDER BY version")]
        if versions != list(range(1, _HEAD + 1)):
            raise UnsupportedAppSchema("app-state migration history is incomplete after upgrade")
        if not _signature_matches(connection, _HEAD):
            raise UnsupportedAppSchema("app-state store is structurally incomplete after upgrade")

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        """Serialize initialization and migration across processes."""
        path = self.path.with_suffix(".lock")
        handle = open(path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:  # pragma: no cover - POSIX
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield
        finally:
            try:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:  # pragma: no cover - POSIX
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            finally:
                handle.close()

    # -- connection --------------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            connection = sqlite3.connect(self.path, timeout=30, isolation_level=None,
                                         check_same_thread=False)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA foreign_keys=ON")
            self._conn = connection
        return self._conn

    @contextmanager
    def _transaction(self, connection: sqlite3.Connection) -> Iterator[None]:
        with self._lock:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                connection.execute("ROLLBACK")
                raise
            else:
                connection.execute("COMMIT")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # -- recovery ----------------------------------------------------------
    def _recover(self, connection: sqlite3.Connection) -> list[str]:
        """Recover only genuinely expired leases; live owners are left alone."""
        now = self._clock()
        recovered: list[str] = []
        with self._transaction(connection):
            rows = list(connection.execute(
                "SELECT run_id, phase, operation_expires_at FROM runs "
                "WHERE operation_owner IS NOT NULL"))
        for row in rows:
            expires = row["operation_expires_at"]
            if expires is not None and expires > now:
                continue
            phase = _RECOVERY.get(str(row["phase"]))
            if phase is None:
                phase = str(row["phase"])
            with self._transaction(connection):
                connection.execute(
                    "UPDATE runs SET phase=?, operation_owner=NULL, operation_kind=NULL, "
                    "operation_started_at=NULL, operation_expires_at=NULL, "
                    "revision=revision+1, fence=fence+1, updated_at=? "
                    "WHERE run_id=? AND operation_owner IS NOT NULL "
                    "AND (operation_expires_at IS NULL OR operation_expires_at <= ?)",
                    (phase, now, row["run_id"], now))
            recovered.append(str(row["run_id"]))
        return recovered

    def recover_expired(self) -> list[str]:
        """Explicit recovery entry point for an operator or a new process start."""
        return self._recover(self._connect())

    # -- runs --------------------------------------------------------------
    def create(self, run_id: str, phase: Phase = "queued", *, reason: str | None = None) -> None:
        connection = self._connect()
        with self._transaction(connection):
            connection.execute(
                "INSERT OR IGNORE INTO runs(run_id, phase, revision, fence, reason, updated_at) "
                "VALUES (?, ?, 1, 0, ?, ?)", (run_id, phase, reason, self._clock()))

    def adopt(self, run_id: str, phase: str, *, reason: str | None = None) -> None:
        """Read-only adoption of a retained summary. Never disturbs an owned operation."""
        connection = self._connect()
        with self._transaction(connection):
            connection.execute(
                "INSERT OR IGNORE INTO runs(run_id, phase, revision, fence, reason, updated_at) "
                "VALUES (?, ?, 1, 0, ?, ?)", (run_id, phase, reason, self._clock()))

    def get(self, run_id: str) -> dict[str, Any] | None:
        connection = self._connect()
        with self._lock:
            row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        return dict(row) if row else None

    def list(self) -> list[dict[str, Any]]:
        connection = self._connect()
        with self._lock:
            return [dict(row) for row in connection.execute(
                "SELECT * FROM runs ORDER BY updated_at DESC").fetchall()]

    def acquire(self, run_id: str, *, kind: str, owner: str | None = None) -> Token:
        """Take fenced ownership of the run's operation, or raise a conflict.

        A live unexpired lease owned by anyone else is never taken over; only an expired
        lease may be re-acquired, and that bumps the fence so the stale worker's writes
        are rejected.
        """
        owner = owner or self._instance
        now = self._clock()
        connection = self._connect()
        with self._transaction(connection):
            row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise WorkflowConflict("Unknown retained run")
            current_owner = row["operation_owner"]
            expires = row["operation_expires_at"] or 0.0
            if current_owner is not None and expires > now and current_owner != owner:
                raise WorkflowConflict("Another live operation owns this run")
            fence = int(row["fence"]) + 1
            connection.execute(
                "UPDATE runs SET operation_owner=?, operation_kind=?, operation_started_at=?, "
                "operation_expires_at=?, fence=?, revision=revision+1, updated_at=? "
                "WHERE run_id=?",
                (owner, kind, now, now + self.lease_seconds, fence, now, run_id))
        return Token(run_id, owner, fence)

    def renew(self, token: Token) -> bool:
        """Extend a live lease. A stale fence or expired lease is refused."""
        now = self._clock()
        connection = self._connect()
        with self._transaction(connection):
            result = connection.execute(
                "UPDATE runs SET operation_expires_at=?, updated_at=? "
                "WHERE run_id=? AND operation_owner=? AND fence=? "
                "AND (operation_expires_at IS NULL OR operation_expires_at > ?)",
                (now + self.lease_seconds, now, token.run_id, token.owner, token.fence, now))
        return result.rowcount == 1

    def _assert_token(self, connection: sqlite3.Connection, token: Token) -> sqlite3.Row:
        now = self._clock()
        row = connection.execute(
            "SELECT * FROM runs WHERE run_id=? AND operation_owner=? AND fence=? "
            "AND (operation_expires_at IS NULL OR operation_expires_at > ?)",
            (token.run_id, token.owner, token.fence, now)).fetchone()
        if row is None:
            raise WorkflowConflict("Operation lease is stale, expired or owned by another worker")
        return row

    def transition(self, token: Token, phase: Phase, *, reason: str | None = None,
                   review_error: str | None = None) -> None:
        """Fenced phase change. Only the current fence holder may write it."""
        now = self._clock()
        connection = self._connect()
        with self._transaction(connection):
            self._assert_token(connection, token)
            connection.execute(
                "UPDATE runs SET phase=?, revision=revision+1, updated_at=?, "
                "reason=COALESCE(?, reason), review_error=COALESCE(?, review_error) "
                "WHERE run_id=? AND fence=?",
                (phase, now, reason, review_error, token.run_id, token.fence))

    def release(self, token: Token, *, phase: Phase | None = None,
                reason: str | None = None, review_error: str | None = None) -> None:
        now = self._clock()
        connection = self._connect()
        with self._transaction(connection):
            self._assert_token(connection, token)
            sets = ["operation_owner=NULL", "operation_kind=NULL",
                    "operation_started_at=NULL", "operation_expires_at=NULL",
                    "revision=revision+1", "updated_at=?"]
            parameters: list[Any] = [now]
            if phase is not None:
                sets.append("phase=?")
                parameters.append(phase)
            if reason is not None:
                sets.append("reason=?")
                parameters.append(reason)
            if review_error is not None:
                sets.append("review_error=?")
                parameters.append(review_error)
            parameters.extend([token.run_id, token.fence])
            connection.execute(
                f"UPDATE runs SET {', '.join(sets)} WHERE run_id=? AND fence=?",
                tuple(parameters))

    @contextmanager
    def guarded(self, token: Token) -> Iterator[None]:
        """Hold the fence while writing derived state such as ``summary.json``.

        The write happens inside the same exclusive transaction that verifies the fence,
        so a stale worker cannot overwrite a derived summary after takeover.
        """
        connection = self._connect()
        with self._transaction(connection):
            self._assert_token(connection, token)
            yield

    def operation_active(self, run_id: str) -> bool:
        row = self.get(run_id)
        if row is None or row["operation_owner"] is None:
            return False
        return (row["operation_expires_at"] or 0.0) > self._clock()

    # -- review submissions ------------------------------------------------
    def get_submission(self, run_id: str, generation: int) -> dict[str, Any] | None:
        connection = self._connect()
        with self._lock:
            row = connection.execute(
                "SELECT * FROM review_submissions WHERE run_id=? AND generation=?",
                (run_id, generation)).fetchone()
        return dict(row) if row else None

    def latest_submission(self, run_id: str) -> dict[str, Any] | None:
        connection = self._connect()
        with self._lock:
            row = connection.execute(
                "SELECT * FROM review_submissions WHERE run_id=? "
                "ORDER BY generation DESC LIMIT 1", (run_id,)).fetchone()
        return dict(row) if row else None

    def bind_submission(self, token: Token | None, run_id: str, generation: int, *,
                        submission_key: str, expected_request_id: str,
                        binding_sha256: str) -> dict[str, Any]:
        """Persist the exact submission identity before the request leaves the process."""
        now = self._clock()
        connection = self._connect()
        with self._transaction(connection):
            if token is not None:
                self._assert_token(connection, token)
            existing = connection.execute(
                "SELECT * FROM review_submissions WHERE run_id=? AND generation=?",
                (run_id, generation)).fetchone()
            if existing is not None:
                if (existing["submission_key"] != submission_key
                        or existing["expected_request_id"] != expected_request_id
                        or existing["binding_sha256"] != binding_sha256):
                    raise WorkflowConflict(
                        "Review generation was already bound to different evidence")
                return dict(existing)
            connection.execute(
                "INSERT INTO review_submissions(run_id, generation, submission_key, "
                "expected_request_id, binding_sha256, state, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 'prepared', ?, ?)",
                (run_id, generation, submission_key, expected_request_id, binding_sha256,
                 now, now))
            return dict(connection.execute(
                "SELECT * FROM review_submissions WHERE run_id=? AND generation=?",
                (run_id, generation)).fetchone())

    def record_submission(self, token: Token | None, run_id: str, generation: int, *,
                          request_id: str, action_sha256: str, state: str) -> None:
        connection = self._connect()
        with self._transaction(connection):
            if token is not None:
                self._assert_token(connection, token)
            connection.execute(
                "UPDATE review_submissions SET request_id=?, action_sha256=?, state=?, "
                "updated_at=? WHERE run_id=? AND generation=?",
                (request_id, action_sha256, state, self._clock(), run_id, generation))

    def set_submission_state(self, token: Token | None, run_id: str, generation: int,
                             state: str) -> None:
        connection = self._connect()
        with self._transaction(connection):
            if token is not None:
                self._assert_token(connection, token)
            connection.execute(
                "UPDATE review_submissions SET state=?, updated_at=? "
                "WHERE run_id=? AND generation=?",
                (state, self._clock(), run_id, generation))

    # -- introspection -----------------------------------------------------
    def stats(self) -> dict[str, Any]:
        connection = self._connect()
        with self._lock:
            phases = {row["phase"]: row["count"] for row in connection.execute(
                "SELECT phase, COUNT(*) AS count FROM runs GROUP BY phase")}
            live = connection.execute(
                "SELECT COUNT(*) FROM runs WHERE operation_owner IS NOT NULL "
                "AND operation_expires_at > ?", (self._clock(),)).fetchone()[0]
        return {"runs": sum(phases.values()), "phases": phases, "live_operations": int(live),
                "schema_version": _HEAD}


def describe_phase(phase: str) -> dict[str, Any]:
    """Public phase contract shared by the API, CLI and browser."""
    active = phase in {"queued", "evaluating", "finalizing_observation", "review_submitting",
                       "executing"}
    return {
        "phase": phase,
        "operation_active": active,
        "can_retry_review": phase in {"review_retryable", "approved_ready", "interrupted"},
        "terminal": phase in TERMINAL_PHASES,
        "evaluated": phase in EVALUATED_PHASES,
    }


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
