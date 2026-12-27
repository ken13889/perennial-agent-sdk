"""Real PostgreSQL commit order, migration, role isolation and live queue ingress."""
from __future__ import annotations

import asyncio
import threading
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, insert, select
from sqlalchemy.engine import make_url

from perennial_agent import (
    Completion,
    ConfigurationError,
    DatabaseConfig,
    ExecutionIdentity,
    ToolPending,
    ToolSpec,
    migrations,
)
from perennial_agent import schema as s
from perennial_agent.store import Store
from tests.helpers import ScriptedModel, tool_completion
from tests.integration.guards import require_env, require_module
from tests.orch import make_sdk
from tests.test_sdk_upgrades import Empty, role

pytestmark = pytest.mark.integration


@pytest.fixture
def pg_config(config):
    require_module("psycopg")
    base = make_url(require_env("TEST_DATABASE_URL"))
    admin = create_engine(base, isolation_level="AUTOCOMMIT")
    name = "sdk_upgrade_" + uuid4().hex
    with admin.connect() as conn:
        conn.exec_driver_sql('CREATE DATABASE "' + name + '"')
    try:
        yield config.model_copy(update={"database": DatabaseConfig(
            url=base.set(database=name).render_as_string(hide_password=False), auto_migrate=True)})
    finally:
        with admin.connect() as conn:
            conn.exec_driver_sql('DROP DATABASE "' + name + '" WITH (FORCE)')
        admin.dispose()


async def test_commit_inversion_never_advances_past_an_uncommitted_event(pg_config):
    store = Store(pg_config.database)
    inserted, release = threading.Event(), threading.Event()
    try:
        await store.migrate()
        for cid in ["a", "b"]:
            await store.create_conversation(cid, "p", owner_id="owner")
        def slow(conn):
            store._event(conn, "a", "tool.completed", {"case": "slow"}, None)
            inserted.set()
            if not release.wait(10):
                raise RuntimeError("test release missing")
        task = asyncio.create_task(store.call(slow))
        assert await asyncio.to_thread(inserted.wait, 5)
        try:
            await store.emit("b", "tool.completed", {"case": "fast"})
            between = await store.feed.read(after=None, kinds=None, limit=10, all_partitions=True)
            assert between.events == [] and between.next_cursor is None
            assert between.blocked_event_age_seconds is not None
            assert between.blocked_event_age_seconds >= 0
        finally:
            release.set()
            await task
        first = await store.feed.read(after=None, kinds=None, limit=1, all_partitions=True)
        second = await store.feed.read(after=first.next_cursor, kinds=None, limit=1, all_partitions=True)
        assert [first.events[0].data["case"], second.events[0].data["case"]] == ["slow", "fast"]
        assert first.events[0].uid != second.events[0].uid
        assert second.blocked_event_age_seconds is None
    finally:
        release.set()
        await store.close()


async def test_feed_rollbacks_savepoints_and_many_conversations_replay_without_gaps(pg_config):
    store = Store(pg_config.database)
    try:
        await store.migrate()
        for n in range(50):
            await store.create_conversation(str(n), "p", owner_id="owner")
        def aborted(conn):
            store._event(conn, "0", "test.aborted", {}, None)
            raise RuntimeError("rollback")
        with pytest.raises(RuntimeError, match="rollback"):
            await store.call(aborted)
        def committed(conn):
            store._event(conn, "0", "test.first", {}, None)
            nested = conn.begin_nested()
            store._event(conn, "0", "test.savepoint_rollback", {}, None)
            nested.rollback()
            for n in range(50):
                with conn.begin_nested():
                    store._event(conn, str(n), "test.committed", {"n": n}, None)
        await store.call(committed)
        cursor, events = None, []
        while True:
            page = await store.feed.read(after=cursor, kinds=None, limit=7, all_partitions=True)
            if not page.events:
                break
            events.extend(page.events)
            cursor = page.next_cursor
        assert len(events) == len({event.uid for event in events}) == 51
        assert events[0].kind == "test.first"
        assert [event.data["n"] for event in events[1:]] == list(range(50))
        assert [event.id for event in events if event.conversation_id == "0"] == [1, 2]
    finally:
        await store.close()


async def test_reconfiguration_cannot_miss_an_uncommitted_first_runner_lease(pg_config):
    from sqlalchemy import text

    from perennial_agent import PendingRun

    inserted, release = threading.Event(), threading.Event()
    async with make_sdk(pg_config, ScriptedModel([]), partition="a") as source, \
            make_sdk(role(pg_config, "other"), ScriptedModel([]), partition="b") as target:
        await source.as_owner("owner").create_conversation("new")
        # Existing upgraded conversations may predate idle lease materialization.
        from sqlalchemy import delete
        await source.store.call(lambda conn: conn.execute(delete(s.leases).where(s.leases.c.resource == "run:new")))
        def acquiring(conn):
            conn.execute(insert(s.leases).values(resource="run:new", owner="runner", fence=1,
                                               expires_at=source.store._now(conn) + 30))
            conn.execute(select(s.conversations).where(s.conversations.c.id == "new").with_for_update()).one()
            inserted.set()
            if not release.wait(10):
                raise RuntimeError("test release missing")
        runner = asyncio.create_task(source.store.call(acquiring))
        moving = None
        try:
            assert await asyncio.to_thread(inserted.wait, 5)
            moving = asyncio.create_task(target.as_system().reconfigure_partition(
                "new", expected_partition="a", expected_fingerprint=source.profile_fingerprint))
            # Wait until the competing transaction is actually blocked by the runner,
            # not merely scheduled. No timing guess about thread dispatch is needed.
            async def wait_until_blocked():
                for _ in range(500):
                    if await source.store.call(lambda conn: conn.scalar(text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
                        "AND wait_event_type='Lock' AND pid<>pg_backend_pid()")), write=False):
                        return
                    await asyncio.sleep(0.01)
                raise AssertionError("Competing reconfiguration never waited for a lock")
            await asyncio.wait_for(wait_until_blocked(), 5)
            release.set()
            await runner
            with pytest.raises(PendingRun, match="live runner"):
                await moving
            assert (await source.store.conversation("new"))["partition"] == "a"
        finally:
            release.set()
            await runner
            if moving is not None:
                await asyncio.gather(moving, return_exceptions=True)


async def test_live_runner_accepts_duplicate_concurrent_ingress_once(pg_config):
    entered, release = asyncio.Event(), asyncio.Event()
    class Model:
        async def complete(self, messages, **kwargs):
            entered.set()
            await release.wait()
            return Completion("done")
    async with make_sdk(pg_config, Model()) as sdk:
        scope = sdk.as_owner("owner")
        runner = asyncio.create_task(scope.run("c", "active"))
        await asyncio.wait_for(entered.wait(), 5)
        try:
            receipts = await asyncio.wait_for(asyncio.gather(*[
                scope.enqueue("c", "next", request_id="same", when_busy="queue") for _ in range(8)]), 10)
            assert len([r for r in receipts if r.status == "queued_behind_run"]) == 1
        finally:
            release.set()
        original = await runner
        row = await scope.get_queued_request("c", "same")
        assert row["state"] == "promoted" and row["run_id"] != original.run_id
        assert len((await scope.list_queued_requests("c")).requests) == 1


async def test_partition_queries_filter_before_limit_and_preserve_identity(pg_config):
    async with make_sdk(role(pg_config, "A"), ScriptedModel([]), partition="a") as a, \
            make_sdk(role(pg_config, "B"), ScriptedModel([]), partition="b") as b:
        for i in range(8):
            await b.as_owner("owner").enqueue("b" + str(i), "private B")
        await a.as_owner("owner").enqueue("a", "private A", identity=ExecutionIdentity(agent_id="agent-a"))
        runnable = await a.as_system().list_runnable(limit=1)
        assert len(runnable) == 1 and runnable[0].agent_id == "agent-a"
        own = await a.as_system().read_all_events(limit=100)
        assert own.events and all(e.conversation_id == "a" for e in own.events)


async def test_postgres_string_metadata_filters_and_keyset_pages(pg_config):
    async def pending(arguments, controller, context):
        return ToolPending("shared-external", executor_ref="private-reference",
                           metadata={'odd."key': "value", "typed": "1" if context.agent_id != "numeric" else 1})
    async with make_sdk(pg_config, ScriptedModel([tool_completion("pending", {}) for _ in range(3)]),
            tools=[ToolSpec("pending", "pending", Empty, pending, pass_context=True)]) as sdk:
        scope = sdk.as_owner("owner")
        for cid in ["first", "second", "numeric"]:
            await scope.run(cid, "go", identity=ExecutionIdentity(agent_id=cid))
        first = await scope.page_pending_tools(external_job_id="shared-external", metadata_equals={"typed": "1"}, limit=1)
        second = await scope.page_pending_tools(external_job_id="shared-external", metadata_equals={"typed": "1"}, after=first.next_cursor, limit=1)
        assert len(first.records) == len(second.records) == 1
        assert first.records[0].conversation_id != second.records[0].conversation_id
        assert len(await scope.list_pending_tools(metadata_equals={'odd."key': "value"})) == 3
        events = await sdk.as_system().read_all_events()
        assert "private-reference" not in str(events)


async def test_concurrent_empty_schema_setup_on_postgres(pg_config):
    a, b = Store(pg_config.database), Store(pg_config.database)
    try:
        await asyncio.gather(a.migrate(), b.migrate())
        await a.check_schema()
        assert await a.call(lambda c: c.scalar(select(s.schema_revision.c.revision))) == migrations.HEAD
    finally:
        await a.close()
        await b.close()


def load_postgres_fixture(config, revision: int) -> None:
    from tests.test_schema_upgrades import FIXTURES
    engine = create_engine(config.database.url)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql((FIXTURES / f"schema{revision}.postgres.sql").read_text(encoding="utf-8"))
    finally:
        engine.dispose()


@pytest.mark.parametrize("revision", [22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35])
async def test_postgres_older_database_written_by_that_revision_upgrades(pg_config, revision):
    from tests.test_schema_upgrades import exercise_upgraded_database
    load_postgres_fixture(pg_config, revision)
    await exercise_upgraded_database(pg_config, revision)


@pytest.mark.parametrize("damage", [
    "DROP INDEX ix_pending_external_job",
    "UPDATE sdk_state SET feed_ready = false, feed_origin = 'pending'",
    "DROP TABLE run_request_files",
])
async def test_postgres_damaged_revision_22_upgrade_rolls_back_completely(pg_config, damage):
    from tests.test_schema_upgrades import snapshot
    load_postgres_fixture(pg_config, 22)
    engine = create_engine(pg_config.database.url)
    try:
        with engine.begin() as conn:
            conn.exec_driver_sql(damage)
    finally:
        engine.dispose()
    store = Store(pg_config.database)
    try:
        before = await store.call(snapshot, write=False)
        with pytest.raises(ConfigurationError, match=f"22 to {migrations.HEAD} failed and was rolled back; nothing was changed"):
            await store.migrate()
        assert await store.call(snapshot, write=False) == before
    finally:
        await store.close()


@pytest.mark.parametrize(("ddl", "found"), [
    (["CREATE TABLE sdk_schema_revision (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)",
      "INSERT INTO sdk_schema_revision VALUES (1, 21)"], "21"),
    (["CREATE TABLE schema_versions (version INTEGER)", "INSERT INTO schema_versions VALUES (19)"], "None"),
    (["CREATE TABLE sample (value TEXT)", "INSERT INTO sample VALUES ('unchanged')"], "None"),
    (["CREATE TABLE sdk_schema_revision (partial INTEGER)", "INSERT INTO sdk_schema_revision VALUES (1)"], "None"),
])
async def test_postgres_unsupported_schema_is_refused_without_mutation(pg_config, ddl, found):
    from tests.test_schema_upgrades import test_unsupported_database_is_refused_without_modification
    await test_unsupported_database_is_refused_without_modification(pg_config, ddl, found)
