"""Upgrade a real populated schema-19 fixture, not a head schema with a fake stamp."""
from __future__ import annotations

import asyncio
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from sqlalchemy import inspect, select

from continuum_agent import Completion, ConfigurationError, MemoryConfig, SDKConfig
from continuum_agent import schema as s
from continuum_agent.migrations import HEAD
from continuum_agent.store import Store
from tests.helpers import ScriptedModel
from tests.orch import PendingExecutor, make_sdk


def load19(database):
    path = database.url.removeprefix("sqlite:///")
    with closing(sqlite3.connect(path)) as connection:
        connection.executescript(Path(__file__).with_name("fixtures").joinpath("schema19.sql").read_text())


async def test_populated_baseline_upgrades_bootstraps_and_resumes_without_reexecution(config):
    load19(config.database)
    store = Store(config.database)
    try:
        await store.migrate()
        await store.check_schema()
        assert await store.call(lambda c: c.scalar(select(s.schema_revision.c.revision))) == HEAD
        assert "schema_versions" not in await store.call(lambda c: inspect(c).get_table_names())
        waiting = await store.control.list_continuations()
        assert len(waiting) == 1 and waiting[0].conversation_id == "legacy"
        assert (await store.control.list_authorizations())[0]["conversation_id"] == "approval"
        with pytest.raises(ConfigurationError, match="bootstrap"):
            await store.feed.read(after=None, kinds=None, limit=100)
        await store.feed.bootstrap()
        page = await store.feed.read(after=None, kinds=None, limit=1000, all_partitions=True)
        assert page.events and len({e.uid for e in page.events}) == len(page.events)
    finally:
        await store.close()
    cfg = SDKConfig(database=config.database, memory=MemoryConfig(embedding_workers=0))
    executor = PendingExecutor()
    async with make_sdk(cfg, ScriptedModel([Completion("resumed after migration")]), run_command=executor) as sdk:
        with pytest.raises(ConfigurationError, match="unadopted"):
            await sdk.as_owner("legacy-owner").resume("legacy")
        await sdk.as_system().adopt_conversation("legacy")
        record = (await sdk.as_owner("legacy-owner").list_pending_tools("legacy"))[0]
        await sdk.as_owner("legacy-owner").submit_tool_result("legacy", execution_key=record.execution_key,
            executor_ref=record.executor_ref, result="external completed")
        result = await sdk.as_owner("legacy-owner").resume("legacy")
        assert result.status == "completed" and result.content == "resumed after migration"
        assert executor.calls == []


async def test_migrators_serialize_and_partial_baseline_is_rejected_without_mutation(config):
    load19(config.database)
    first, second = Store(config.database), Store(config.database)
    try:
        await asyncio.gather(first.migrate(), second.migrate())
        await first.check_schema()
        assert await first.call(lambda c: c.scalar(select(s.schema_revision.c.revision))) == HEAD
    finally:
        await first.close()
        await second.close()


async def test_unsupported_or_damaged_baseline_never_gets_stamped(config):
    load19(config.database)
    store = Store(config.database)
    try:
        await store.call(lambda c: c.exec_driver_sql("ALTER TABLE conversations ADD COLUMN unknown_column TEXT"))
        with pytest.raises(ConfigurationError, match="Incomplete"):
            await store.migrate()
        assert "sdk_schema_revision" not in await store.call(lambda c: inspect(c).get_table_names())
        assert await store.call(lambda c: c.exec_driver_sql("SELECT version FROM schema_versions").scalar()) == 19
    finally:
        await store.close()


async def test_failed_upgrade_rolls_back_ddl_rows_and_version_marker(config, monkeypatch):
    from continuum_agent import migrations
    load19(config.database)
    original = migrations.REVISIONS[20]
    def failing(conn):
        original(conn)
        raise RuntimeError("injected migration failure")
    store = Store(config.database)
    try:
        monkeypatch.setitem(migrations.REVISIONS, 20, failing)
        with pytest.raises(RuntimeError, match="injected"):
            await store.migrate()
        assert "sdk_schema_revision" not in await store.call(lambda c: inspect(c).get_table_names())
        assert await store.call(lambda c: c.exec_driver_sql("SELECT version FROM schema_versions").scalar()) == 19
        assert (await store.control.list_continuations())[0].conversation_id == "legacy"
        monkeypatch.setitem(migrations.REVISIONS, 20, original)
        await store.migrate()
        await store.check_schema()
    finally:
        await store.close()


async def test_fresh_and_migrated_schema_have_the_same_columns_defaults_and_indexes(config, tmp_path):
    from continuum_agent import DatabaseConfig
    load19(config.database)
    upgraded = Store(config.database)
    fresh = Store(DatabaseConfig(url="sqlite:///" + str(tmp_path / "fresh.db")))
    def snapshot(conn):
        inspector = inspect(conn)
        return {table: {
            "columns": sorted((col["name"], str(col["type"]), col["nullable"], col["default"])
                              for col in inspector.get_columns(table)),
            "pk": inspector.get_pk_constraint(table)["constrained_columns"],
            "indexes": sorted((tuple(i["column_names"]), bool(i["unique"])) for i in inspector.get_indexes(table)),
            "unique": sorted(tuple(u["column_names"]) for u in inspector.get_unique_constraints(table)),
        } for table in inspector.get_table_names()}
    try:
        await upgraded.migrate()
        await fresh.migrate()
        assert await upgraded.call(snapshot) == await fresh.call(snapshot)
    finally:
        await upgraded.close()
        await fresh.close()


async def test_bootstrap_explicit_from_now_reports_limited_coverage(config):
    load19(config.database)
    store = Store(config.database)
    try:
        await store.migrate()
        await store.feed.bootstrap(from_now=True)
        page = await store.feed.read(after=None, kinds=None, limit=100)
        assert page.events == [] and page.coverage == "from_now"
        await store.emit("legacy", "test.after_bootstrap")
        assert (await store.feed.read(after=None, kinds=None, limit=100)).events[0].kind == "test.after_bootstrap"
    finally:
        await store.close()


async def test_bootstrap_reads_baseline_archives_and_retries_after_corruption(config, tmp_path):
    import hashlib
    import json

    from continuum_agent import ArchiveUnavailable, FilesystemBlobStore
    from continuum_agent.archive import ArchiveReader, encode_segment

    load19(config.database)
    blobs = FilesystemBlobStore(tmp_path / "archives")
    path = config.database.url.removeprefix("sqlite:///")
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = [dict(row) for row in conn.execute(
            "SELECT * FROM events WHERE conversation_id='legacy' ORDER BY id LIMIT 2")]
        for row in rows:
            row["data"] = json.loads(row["data"])
        payload = encode_segment("legacy", "events", rows, [])
        key = "baseline-events.gz"
        blobs.put(key, b"corrupt")
        conn.execute("INSERT INTO archive_segments VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
            "legacy", "events", 0, rows[0]["id"], rows[-1]["id"], key,
            hashlib.sha256(payload).hexdigest(), len(payload), len(rows), 1.0))
        conn.execute("DELETE FROM events WHERE conversation_id='legacy' AND id<=?", (rows[-1]["id"],))
        conn.execute("UPDATE conversations SET events_archived_until=? WHERE id='legacy'", (rows[-1]["id"],))
        conn.commit()
        expected = {row["uid"] for row in rows}
        expected.update(row[0] for row in conn.execute("SELECT uid FROM events"))
    store = Store(config.database)
    store.archive_reader = ArchiveReader(blobs)
    try:
        await store.migrate()
        with pytest.raises(ArchiveUnavailable):
            await store.feed.bootstrap()
        with pytest.raises(ConfigurationError, match="bootstrap"):
            await store.feed.read(after=None, kinds=None, limit=1000, all_partitions=True)
        blobs.put(key, payload)
        await store.feed.bootstrap()
        page = await store.feed.read(after=None, kinds=None, limit=1000, all_partitions=True)
        assert {event.uid for event in page.events} == expected
        assert len(page.events) == len(expected)
    finally:
        await store.close()


async def test_concurrent_bootstrap_and_epoch_rotation_cannot_publish_early(config, monkeypatch):
    from continuum_agent import ConversationBusy

    load19(config.database)
    first, second = Store(config.database), Store(config.database)
    entered, release = asyncio.Event(), asyncio.Event()
    original = first._history_rows
    async def blocked(*args, **kwargs):
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(first, "_history_rows", blocked)
    task = None
    try:
        await first.migrate()
        task = asyncio.create_task(first.feed.bootstrap())
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(ConversationBusy):
            await second.feed.bootstrap(from_now=True)
        with pytest.raises(ConversationBusy):
            await second.feed.rotate_epoch()
        with pytest.raises(ConfigurationError, match="bootstrap"):
            await second.feed.read(after=None, kinds=None, limit=100)
        release.set()
        await task
        with pytest.raises(ConfigurationError, match="already initialized"):
            await second.feed.bootstrap(from_now=True)
    finally:
        release.set()
        if task is not None:
            await task
        await first.close()
        await second.close()
