"""Overlapping PostgreSQL transactions for supervised claims and consumption."""
from __future__ import annotations

import asyncio
import threading

import pytest
from sqlalchemy import delete, event, inspect
from sqlalchemy.exc import DBAPIError

from continuum_agent import schema as s
from continuum_agent.config import DatabaseConfig
from continuum_agent.errors import ExecutionIdentityError, ProtocolError
from continuum_agent.migrations import HEAD
from continuum_agent.store import MAX_REMOTE_OPERATION_ID, Store
from continuum_agent.types import Completion
from tests.integration.test_live_services import live as live
from tests.test_fix2_regressions import registered

pytestmark = pytest.mark.integration


async def test_postgres_stale_schema_is_rejected_and_handle_column_is_lossless(live):
    from continuum_agent import ConfigurationError

    config, store, _, _ = live
    conversation = config.memory.collection + "-schema"
    lease, _, job = await registered(store, conversation, finish=False)
    await store.release(lease)

    def rewind(conn):
        conn.execute(delete(s.schema_revision))
        conn.execute(s.schema_revision.insert().values(id=1, revision=7))

    await store.call(rewind)
    with pytest.raises(ConfigurationError, match="revision|schema|Unsupported"):
        await store.migrate()
    # Restore the current stamp so the shared live fixture stays usable.
    await store.call(lambda conn: (
        conn.execute(delete(s.schema_revision)),
        conn.execute(s.schema_revision.insert().values(id=1, revision=HEAD))))
    await store.check_schema()
    claim = await store.claim_job(job["id"], "owner", 30)
    handle = "opaque-" + "é" * 400
    await store.set_remote_operation(job["id"], "owner", claim["claim_generation"], handle)
    columns = await store.call(lambda conn: {c["name"]: c for c in inspect(conn).get_columns("async_jobs")},
                               write=False)
    assert columns["remote_operation_id"]["type"].length is None
    other = Store(config.database)
    try:
        assert (await other.get_job(conversation, job["id"]))["remote_operation_id"] == handle
    finally:
        await other.close()


async def test_postgres_statement_deadline_interrupts_native_work_and_connection_recovers(live):
    config, _, _, _ = live
    store = Store(DatabaseConfig(url=config.database.url, statement_timeout_seconds=0.05))
    try:
        with pytest.raises(DBAPIError) as error:
            await store.call(lambda conn: conn.exec_driver_sql("SELECT pg_sleep(0.2)"))
        assert error.value.orig.sqlstate == "57014"
        assert await store.call(lambda conn: conn.exec_driver_sql("SELECT 1").scalar()) == 1
        assert store.pending_native_operations == 0
    finally:
        await store.close()


async def test_postgres_current_schema_allows_same_boundary_refinement(live):
    config, store, _, _ = live
    conversation = config.memory.collection + "-refinement"
    await store.create_conversation(conversation, "system", owner_id="test-owner")
    lease = await store.acquire("run:" + conversation, 30)
    run = await store.start_run(lease, conversation, "task", "request")
    await store.append_message(lease, conversation, role="user", content="tail")
    attempt = await store.record_summary_attempt(lease, conversation, run["id"], 1,
                                                 "full", {}, None, 1)
    first = await store.commit_summary(lease, conversation, 1, "original", attempt, None)
    second = await store.commit_summary(lease, conversation, 1, "refined", attempt, None,
                                        expected_id=first, allow_same_boundary=True)
    assert second != first
    await store.release(lease)


async def test_postgres_supervised_claim_has_one_winner_under_overlap(live):
    config, store, _, _ = live
    other = Store(config.database)
    conversation = config.memory.collection + "-claim"
    lease, _, job = await registered(store, conversation, finish=False)
    first_locked, second_entered = threading.Event(), threading.Event()
    held = False

    def after_first(conn, cursor, statement, parameters, context, executemany):
        nonlocal held
        if not held and statement.lstrip().startswith("SELECT") and "FROM async_jobs" in statement:
            held = True
            first_locked.set()
            assert second_entered.wait(5), "second transaction did not overlap"

    def before_second(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().startswith("SELECT") and "FROM async_jobs" in statement:
            second_entered.set()

    event.listen(store.engine, "after_cursor_execute", after_first)
    event.listen(other.engine, "before_cursor_execute", before_second)
    try:
        first = asyncio.create_task(store.claim_job(job["id"], "first", 30))
        assert await asyncio.to_thread(first_locked.wait, 5)
        second = asyncio.create_task(other.claim_job(job["id"], "second", 30))
        results = await asyncio.gather(first, second)
        assert sum(result is not None for result in results) == 1
        assert results[0]["owner"] == "first"
        assert results[1] is None
    finally:
        second_entered.set()
        event.remove(store.engine, "after_cursor_execute", after_first)
        event.remove(other.engine, "before_cursor_execute", before_second)
        await store.release(lease)
        await other.close()


async def test_postgres_consumption_and_full_archive_survive_purge(live):
    config, store, _, _ = live
    conversation = config.memory.collection + "-coverage"
    body = "prefix-" + "x" * 4000 + "-tail"
    lease, run, job = await registered(store, conversation, body)
    try:
        pointer = await store.materialize_job_archive(lease, conversation, job["id"])
        request = await store.prepare_model_request(lease, conversation, run["id"], [
            {"job_id": job["id"], "revision": job["result_revision"],
             "start": 0, "end": len(body)}])
        await store.record_completion(lease, conversation, run["id"], Completion("read"), request_id=request)
        assert (await store.get_job(conversation, job["id"]))["retrieved_at"]
        assert (await store.archive_jobs(conversation, [job["id"]]))["archived"]
        for row in await store.claim_outbox("publisher"):
            await store.publish_outbox_event(row)
        await store.purge_archived_jobs(older_than_seconds=0)
        historical = await store.historical_job(conversation, job_id=job["id"])
        assert historical["history_message_id"] == pointer
        assert (await store.read_messages(conversation, pointer, pointer))[0].content == body
    finally:
        await store.release(lease)


async def test_postgres_concurrent_terminal_writes_keep_one_outcome(live):
    config, store, _, _ = live
    other = Store(config.database)
    conversation = config.memory.collection + "-terminal"
    lease, _, job = await registered(store, conversation, finish=False)
    try:
        claim = await store.claim_job(job["id"], "owner", 30)
        results = await asyncio.gather(
            store.settle_job(job["id"], "owner", claim["claim_generation"],
                             state="completed", content="first"),
            other.settle_job(job["id"], "owner", claim["claim_generation"],
                             state="failed", content="second", is_error=True))
        assert results[0]["result"] == results[1]["result"]
        current = await store.get_job(conversation, job["id"])
        assert current["result_revision"] == 1
    finally:
        await store.release(lease)
        await other.close()


async def test_postgres_stale_v3_schema_preserves_job_without_mutation(live):
    from continuum_agent import ConfigurationError

    config, store, _, _ = live
    conversation = config.memory.collection + "-migration"
    lease, _, job = await registered(store, conversation)
    await store.release(lease)

    def snapshot(conn):
        conn.execute(delete(s.schema_revision))
        conn.execute(s.schema_revision.insert().values(id=1, revision=3))

    await store.call(snapshot)
    with pytest.raises(ConfigurationError, match="revision|schema|Unsupported"):
        await store.migrate()
    current = await store.get_job(conversation, job["id"])
    assert current["result"] == "payload"
    # Restore the shared live fixture.
    await store.call(lambda conn: (
        conn.execute(delete(s.schema_revision)),
        conn.execute(s.schema_revision.insert().values(id=1, revision=HEAD))))


async def test_postgres_remote_handle_round_trips_exactly(live):
    """An opaque backend handle must survive the v8 TEXT column unchanged."""
    config, store, _, _ = live
    conversation = config.memory.collection + "-handle"
    lease, _, job = await registered(store, conversation, finish=False)
    try:
        claim = await store.claim_job(job["id"], "owner", 30)
        handle = "op-" + "h" * 310 + "-tail-\u00e9"
        await store.set_remote_operation(job["id"], "owner",
                                         claim["claim_generation"], handle)
        current = await store.get_job(conversation, job["id"])
        assert current["remote_operation_id"] == handle
        with pytest.raises(ProtocolError):
            await store.set_remote_operation(job["id"], "owner",
                                             claim["claim_generation"],
                                             "x" * (MAX_REMOTE_OPERATION_ID + 1))
    finally:
        await store.release(lease)


async def test_postgres_identity_mismatch_is_refused(live):
    """Re-registering the same journal entry with another identity must not relabel it."""
    config, store, _, _ = live
    conversation = config.memory.collection + "-identity"
    lease, run, job = await registered(store, conversation, finish=False)
    try:
        with pytest.raises(ExecutionIdentityError):
            await store.register_execution(
                lease, conversation, run_id=run["id"],
                execution_key=job["execution_key"], tool_name="job", arguments={},
                requested_mode="background", backend="different-backend")
        current = await store.get_job(conversation, job["id"])
        assert current["backend"] == job["backend"]
        assert current["state"] == "queued"
    finally:
        await store.release(lease)
