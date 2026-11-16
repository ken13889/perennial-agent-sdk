"""Regression proofs for durable upgrades and scoped observation frontiers."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest
from continuum_observer.capture.assurance import PublicationScope
from continuum_observer.contracts import Actor, OperationContext, RunLink

from local_testing.assurance import RetainedPublicationProvider
from local_testing.state import AppState, UnsupportedAppSchema

FIXTURE = Path(__file__).resolve().parents[2] / "docs/audits/fixtures/app-state-v1-actual.sql"


def test_original_v1_upgrade_preserves_rows_and_reopens(tmp_path):
    connection = sqlite3.connect(tmp_path / "app-state.db")
    try:
        connection.executescript(FIXTURE.read_text())
        before = connection.execute("SELECT * FROM runs").fetchall()
    finally:
        connection.close()
    for _ in range(2):
        state = AppState(tmp_path, clock=lambda: 0)
        try:
            state.initialize()
        finally:
            state.close()
    connection = sqlite3.connect(tmp_path / "app-state.db")
    try:
        assert connection.execute("SELECT * FROM runs").fetchall() == [(*before[0], 0)]
        assert connection.execute("SELECT checksum, checksum_kind FROM schema_migrations WHERE version=1").fetchone() == ("969", "legacy-length")
    finally:
        connection.close()


@pytest.mark.parametrize("change", [
    "DROP INDEX review_submissions_key; CREATE INDEX review_submissions_key ON review_submissions(submission_key)",
    "DROP INDEX review_submissions_key; CREATE UNIQUE INDEX review_submissions_key ON review_submissions(run_id)",
    "DROP INDEX review_submissions_key; CREATE UNIQUE INDEX review_submissions_key ON review_submissions(submission_key) WHERE state='ready'",
    "ALTER TABLE runs ADD COLUMN unexpected TEXT",
    "CREATE TRIGGER unexpected AFTER INSERT ON runs BEGIN DELETE FROM review_submissions; END",
])
def test_tampered_schema_rejected_without_mutation(tmp_path, change):
    state = AppState(tmp_path)
    state.initialize()
    state.close()
    connection = sqlite3.connect(state.path)
    try:
        connection.executescript(change)
    finally:
        connection.close()
    before = state.path.read_bytes()
    with pytest.raises(UnsupportedAppSchema):
        state.initialize()
    state.close()
    assert state.path.read_bytes() == before


@pytest.mark.parametrize("old,new", [
    ("revision INTEGER NOT NULL DEFAULT 1", "revision TEXT NOT NULL DEFAULT 1"),
    ("phase TEXT NOT NULL", "phase TEXT"),
    ("PRIMARY KEY (run_id, generation)", "PRIMARY KEY (generation, run_id)"),
    ("revision INTEGER NOT NULL DEFAULT 1", "revision INTEGER NOT NULL DEFAULT 0"),
])
def test_original_v1_constraints_are_validated(tmp_path, old, new):
    connection = sqlite3.connect(tmp_path / "app-state.db")
    try:
        connection.executescript(FIXTURE.read_text().replace(old, new))
    finally:
        connection.close()
    before = (tmp_path / "app-state.db").read_bytes()
    state = AppState(tmp_path)
    with pytest.raises(UnsupportedAppSchema):
        state.initialize()
    state.close()
    assert state.path.read_bytes() == before


def test_existing_empty_database_is_not_reinitialized(tmp_path):
    path = tmp_path / "app-state.db"
    path.touch()
    with pytest.raises(UnsupportedAppSchema):
        AppState(tmp_path).initialize()
    assert path.read_bytes() == b""


class RetainedEvents:
    def __init__(self, records):
        self.records = records

    async def list(self, table, owner, **kwargs):
        assert table == "ingested_events" and owner == "owner"
        return [SimpleNamespace(id=str(i), data=data) for i, data in enumerate(self.records)]


def retained_event(sequence, *, environment="env", run="run", uid=None):
    uid = uid or f"uid-{sequence}"
    return {"environment_id": environment, "event_uid": uid,
            "event": {"event_id": uid, "conversation_id": "conversation", "run_id": run,
                      "envelope": {"event_id": uid, "sequence": sequence, "run_id": run}}}


@pytest.mark.asyncio
@pytest.mark.parametrize("defect,expected", [
    ("none", 3), ("foreign_environment", 0), ("foreign_run", 0),
    ("foreign_uid", 0), ("gap", 1), ("duplicate", 0),
])
async def test_only_exact_scoped_contiguous_events_prove_frontier(tmp_path, defect, expected):
    trace = {"environment_id": "env", "conversation_id": "conversation", "run_id": "run",
             "sdk_status": "completed", "publication": {"confirmed": True, "drained": True,
             "pending_count": 0, "delayed_count": 0, "event_cursor": 3, "reason": "drained"},
             "events": [{"id": i, "uid": f"uid-{i}", "run_id": "run"} for i in (1, 2, 3)]}
    path = tmp_path / "agents/trial/trace.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(trace))
    records = [retained_event(i) for i in (1, 2, 3)]
    if defect == "foreign_environment":
        records = [retained_event(i, environment="foreign") for i in (1, 2, 3)]
    elif defect == "foreign_run":
        records = [retained_event(i, run="foreign") for i in (1, 2, 3)]
    elif defect == "foreign_uid":
        records = [retained_event(i, uid=f"other-{i}") for i in (1, 2, 3)]
    elif defect == "gap":
        records = [records[0], records[2], retained_event(4)]
    elif defect == "duplicate":
        records.append(records[0])
    provider = RetainedPublicationProvider(tmp_path, RetainedEvents(records))
    context = OperationContext(operation_id="check", idempotency_key="check",
                               actor=Actor(owner_id="owner", principal_id="host", role="service"),
                               run=RunLink(environment_id="env"))
    scope = PublicationScope(experiment_id="experiment", environment_ids=("env",),
                             conversation_ids=("conversation",), run_ids=("run",))
    evidence = await provider.status(context, scope)
    assert evidence.available and evidence.quiesced
    assert evidence.frontiers[0].ingestion_cursor == expected
    # A different environment cannot borrow this retained receipt.
    other = await provider.status(context, scope.model_copy(update={"environment_ids": ("other",)}))
    assert not other.available
