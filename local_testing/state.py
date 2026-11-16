"""Durable, ordered, data-preserving application state.

The local lab is single-process, but an asyncio lock is not durable: a crash between a
quality comparison and a review submission must be recoverable, and ``state == running`` is
not a truthful description of what the controller is doing. This module keeps the
authoritative phase, a workflow revision for compare-and-swap, process ownership of the
active operation, and the retained review-submission identity in one small SQLite store.

Migrations are ordered and append-only. They never drop or rewrite retained rows.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Literal

# Phases are persisted strings, shared by the API, the CLI and the browser.
PHASES = (
    "queued",               # accepted; work has not started
    "evaluating",           # inference / trials / comparison in progress
    "finalizing_observation",  # flush + reconcile observation before review
    "review_submitting",    # review package bound and submission in flight
    "awaiting_review",      # an immutable action exists and is pending a decision
    "not_eligible",         # terminal: the comparison cannot be promoted
    "blocked",              # terminal: required evidence is missing; fail closed
    "review_retryable",     # recoverable: review submission/finalization can be retried
    "interrupted",          # recoverable: the process stopped mid-operation
    "failed",               # terminal: execution failed
    "denied",               # terminal: reviewer denied
    "succeeded",            # terminal: the local effect was applied exactly once
    "effect_uncertain",     # terminal: approval exists but the effect outcome is unknown
)
TERMINAL_PHASES = frozenset({"not_eligible", "blocked", "failed", "denied", "succeeded",
                             "effect_uncertain"})
# Phases in which the evalution produced a durable comparison checkpoint. An evaluated
# comparison is a checkpoint, not the terminal state of the run-to-review operation.
EVALUATED_PHASES = frozenset({"finalizing_observation", "review_submitting",
                              "awaiting_review", "review_retryable", "interrupted",
                              "blocked", "not_eligible", "denied", "succeeded",
                              "effect_uncertain"})

Phase = Literal["queued", "evaluating", "finalizing_observation", "review_submitting",
                "awaiting_review", "not_eligible", "blocked", "review_retryable",
                "interrupted", "failed", "denied", "succeeded", "effect_uncertain"]


class WorkflowConflict(RuntimeError):
    """Another live operation owns this run, or the revision moved underneath us."""


_MIGRATIONS: tuple[tuple[int, str], ...] = (
    (
        1,
        """
        CREATE TABLE runs (
            run_id TEXT PRIMARY KEY,
            phase TEXT NOT NULL,
            revision INTEGER NOT NULL DEFAULT 1,
            operation_owner TEXT,
            operation_kind TEXT,
            operation_started_at REAL,
            operation_expires_at REAL,
            reason TEXT,
            review_error TEXT,
            updated_at REAL NOT NULL
        );
        CREATE TABLE review_submissions (
            run_id TEXT NOT NULL,
            generation INTEGER NOT NULL,
            submission_key TEXT NOT NULL,
            expected_request_id TEXT NOT NULL,
            binding_sha256 TEXT NOT NULL,
            request_id TEXT,
            action_sha256 TEXT,
            state TEXT NOT NULL,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL,
            PRIMARY KEY (run_id, generation)
        );
        CREATE UNIQUE INDEX review_submissions_key ON review_submissions(submission_key);
        """,
    ),
)


class AppState:
    """Authoritative durable workflow state for retained runs."""

    def __init__(self, root: Path, *, lease_seconds: float = 900.0) -> None:
        self.root = root
        self.path = root / "app-state.db"
        self.lease_seconds = lease_seconds
        self._conn: sqlite3.Connection | None = None
        self._instance = uuid.uuid4().hex
        # The store is called from the default executor, so a single connection is
        # shared across worker threads and serialized explicitly.
        self._lock = threading.RLock()

    # -- connection and migrations ----------------------------------------
    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            self.root.mkdir(parents=True, exist_ok=True)
            connection = sqlite3.connect(self.path, timeout=30, isolation_level=None,
                                         check_same_thread=False)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("PRAGMA foreign_keys=ON")
            self._conn = connection
        return self._conn

    def initialize(self) -> list[str]:
        """Apply pending migrations, then recover operations this process did not finish.

        Returns the run IDs whose active operation was recovered. Recovery never
        regenerates inference, approves a review or dispatches an effect.
        """
        connection = self._connect()
        connection.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version INTEGER PRIMARY KEY, applied_at REAL NOT NULL, checksum TEXT NOT NULL)"
        )
        applied = {row["version"] for row in connection.execute(
            "SELECT version FROM schema_migrations")}
        for version, statements in _MIGRATIONS:
            if version in applied:
                continue
            with self._transaction(connection):
                for statement in statements.split(";"):
                    if statement.strip():
                        connection.execute(statement)
                connection.execute(
                    "INSERT INTO schema_migrations(version, applied_at, checksum) VALUES (?, ?, ?)",
                    (version, time.time(), str(len(statements))))
        return self._recover(connection)

    def _recover(self, connection: sqlite3.Connection) -> list[str]:
        now = time.time()
        recovered: list[str] = []
        with self._transaction(connection):
            rows = connection.execute(
                "SELECT run_id, phase, operation_owner FROM runs "
                "WHERE operation_owner IS NOT NULL").fetchall()
            for row in rows:
                phase = self._recovered_phase(str(row["phase"]))
                connection.execute(
                    "UPDATE runs SET phase=?, operation_owner=NULL, operation_kind=NULL, "
                    "operation_started_at=NULL, operation_expires_at=NULL, revision=revision+1, "
                    "updated_at=? WHERE run_id=?",
                    (phase, now, row["run_id"]))
                recovered.append(str(row["run_id"]))
        return recovered

    @staticmethod
    def _recovered_phase(phase: str) -> str:
        if phase == "evaluating":
            return "interrupted"
        if phase in {"finalizing_observation", "review_submitting"}:
            return "review_retryable"
        return phase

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

    # -- runs --------------------------------------------------------------
    def create(self, run_id: str, phase: Phase = "queued", *, reason: str | None = None) -> None:
        connection = self._connect()
        with self._transaction(connection):
            connection.execute(
                "INSERT OR IGNORE INTO runs(run_id, phase, revision, reason, updated_at) "
                "VALUES (?, ?, 1, ?, ?)", (run_id, phase, reason, time.time()))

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

    def adopt(self, run_id: str, phase: str, *, reason: str | None = None) -> None:
        """Create or upgrade a run row from a retained summary (data-preserving)."""
        connection = self._connect()
        with self._transaction(connection):
            connection.execute(
                "INSERT INTO runs(run_id, phase, revision, reason, updated_at) VALUES (?, ?, 1, ?, ?) "
                "ON CONFLICT(run_id) DO NOTHING", (run_id, phase, reason, time.time()))

    def claim(self, run_id: str, *, kind: str, owner: str | None = None) -> str:
        """Take durable ownership of the run's active operation, or raise Conflict."""
        owner = owner or self._instance
        now = time.time()
        connection = self._connect()
        with self._transaction(connection):
            row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise WorkflowConflict("Unknown retained run")
            current_owner = row["operation_owner"]
            expires = row["operation_expires_at"] or 0.0
            if current_owner is not None and expires > now:
                if current_owner != owner:
                    raise WorkflowConflict("Another operation owns this run")
            connection.execute(
                "UPDATE runs SET operation_owner=?, operation_kind=?, operation_started_at=?, "
                "operation_expires_at=?, revision=revision+1, updated_at=? WHERE run_id=?",
                (owner, kind, now, now + self.lease_seconds, now, run_id))
        return owner

    def release(self, run_id: str, owner: str, *, phase: Phase | None = None,
                reason: str | None = None, review_error: str | None = None) -> None:
        now = time.time()
        connection = self._connect()
        with self._transaction(connection):
            row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise WorkflowConflict("Unknown retained run")
            if row["operation_owner"] not in (None, owner):
                raise WorkflowConflict("Operation ownership changed")
            values: dict[str, Any] = {
                "operation_owner": None, "operation_kind": None,
                "operation_started_at": None, "operation_expires_at": None,
                "revision": int(row["revision"]) + 1, "updated_at": now,
            }
            if phase is not None:
                values["phase"] = phase
            if reason is not None:
                values["reason"] = reason
            if review_error is not None:
                values["review_error"] = review_error
            assignments = ", ".join(f"{name}=?" for name in values)
            connection.execute(f"UPDATE runs SET {assignments} WHERE run_id=?",
                               (*values.values(), run_id))

    def set_phase(self, run_id: str, phase: Phase, *, reason: str | None = None,
                  review_error: str | None = None, expect_owner: str | None = None) -> None:
        now = time.time()
        connection = self._connect()
        with self._transaction(connection):
            row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise WorkflowConflict("Unknown retained run")
            if expect_owner is not None and row["operation_owner"] != expect_owner:
                raise WorkflowConflict("Operation ownership changed")
            connection.execute(
                "UPDATE runs SET phase=?, revision=revision+1, updated_at=?, "
                "reason=COALESCE(?, reason), review_error=COALESCE(?, review_error) "
                "WHERE run_id=?", (phase, now, reason, review_error, run_id))

    def operation_active(self, run_id: str) -> bool:
        row = self.get(run_id)
        if row is None or row["operation_owner"] is None:
            return False
        return (row["operation_expires_at"] or 0.0) > time.time()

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
                "SELECT * FROM review_submissions WHERE run_id=? ORDER BY generation DESC LIMIT 1",
                (run_id,)).fetchone()
        return dict(row) if row else None

    def bind_submission(self, run_id: str, generation: int, *, submission_key: str,
                        expected_request_id: str, binding_sha256: str) -> dict[str, Any]:
        """Persist the exact submission identity before the request leaves this process."""
        now = time.time()
        connection = self._connect()
        with self._transaction(connection):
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
                (run_id, generation, submission_key, expected_request_id, binding_sha256, now, now))
            return dict(connection.execute(
                "SELECT * FROM review_submissions WHERE run_id=? AND generation=?",
                (run_id, generation)).fetchone())

    def record_submission(self, run_id: str, generation: int, *, request_id: str,
                          action_sha256: str, state: str) -> None:
        connection = self._connect()
        with self._transaction(connection):
            connection.execute(
                "UPDATE review_submissions SET request_id=?, action_sha256=?, state=?, updated_at=? "
                "WHERE run_id=? AND generation=?",
                (request_id, action_sha256, state, time.time(), run_id, generation))

    def set_submission_state(self, run_id: str, generation: int, state: str) -> None:
        connection = self._connect()
        with self._transaction(connection):
            connection.execute(
                "UPDATE review_submissions SET state=?, updated_at=? WHERE run_id=? AND generation=?",
                (state, time.time(), run_id, generation))

    # -- introspection -----------------------------------------------------
    def stats(self) -> dict[str, Any]:
        connection = self._connect()
        with self._lock:
            phases = {row["phase"]: row["count"] for row in connection.execute(
                "SELECT phase, COUNT(*) AS count FROM runs GROUP BY phase")}
        return {"runs": sum(phases.values()), "phases": phases}


def describe_phase(phase: str) -> dict[str, Any]:
    """Public phase contract shared by the API, CLI and browser."""
    active = phase in {"queued", "evaluating", "finalizing_observation", "review_submitting"}
    return {
        "phase": phase,
        "operation_active": active,
        "can_retry_review": phase == "review_retryable",
        "terminal": phase in TERMINAL_PHASES,
        "evaluated": phase in EVALUATED_PHASES,
    }


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
