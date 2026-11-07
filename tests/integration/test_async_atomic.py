"""Overlapping PostgreSQL transactions for supervised claims and consumption."""
from __future__ import annotations

import asyncio
import threading

import pytest
from sqlalchemy import delete, event, update
from sqlalchemy.schema import DropTable

from continuum_agent import schema as s
from continuum_agent.store import Store
from continuum_agent.types import Completion
from tests.integration.test_live_services import live as live
from tests.test_context_hardening import verify_v7_migration
from tests.test_fix2_regressions import registered

pytestmark = pytest.mark.integration


async def test_postgres_v6_migration_allows_same_boundary_refinement(live):
    config, store, _, _ = live
    await verify_v7_migration(store, config.memory.collection + "-refinement")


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
        historical = await store.historical_job(conversation, job["id"])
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


async def test_postgres_v3_migration_preserves_result_and_revokes_unsafe_ack(live):
    config, store, _, _ = live
    conversation = config.memory.collection + "-migration"
    lease, _, job = await registered(store, conversation)
    await store.release(lease)
    def snapshot(conn):
        conn.execute(DropTable(s.model_requests))
        for table, columns in {
            "async_jobs": ["archive_revision"], "tool_executions": ["job_anchor"],
            "async_job_deliveries": ["content_start", "encoding"],
            "async_job_outbox": ["owner", "event_id"],
        }.items():
            for column in columns:
                conn.exec_driver_sql(f"ALTER TABLE {table} DROP COLUMN {column}")
        conn.execute(update(s.async_jobs).values(retrieved_at=1, retrieved_revision=1, archived_at=1))
        conn.execute(delete(s.versions))
        conn.execute(s.versions.insert().values(version=3))
    await store.call(snapshot)
    await store.migrate()
    await store.migrate()
    await store.check_schema()
    current = await store.get_job(conversation, job["id"])
    assert current["result"] == "payload"
    assert current["retrieved_at"] is None
    assert current["archived_at"] is None
