"""Full-library adapter, migration and retention regressions on PostgreSQL."""
from __future__ import annotations

import asyncio
import inspect
import threading

import pytest
from sqlalchemy import event

from perennial_agent import Completion, DatabaseConfig
from tests import test_library_review as probes
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import make_sdk
from tests.test_sdk_audit_fixes import stop_scheduler

pytestmark = pytest.mark.integration


@pytest.fixture
def review_pg_config(isolated_database_url, config):
    return config.model_copy(update={"database": DatabaseConfig(
        url=isolated_database_url, auto_migrate=True)})


@pytest.mark.parametrize("name", [name for name in vars(probes) if name.startswith("test_")])
async def test_on_postgres(name, review_pg_config, tmp_path, monkeypatch):
    probe = getattr(probes, name)
    available = {"config": review_pg_config, "tmp_path": tmp_path, "monkeypatch": monkeypatch}
    await probe(**{key: available[key] for key in inspect.signature(probe).parameters})


async def test_concurrent_purges_report_only_rows_actually_removed(review_pg_config):
    async def execute(arguments, context):
        return "done"
    async with make_sdk(review_pg_config, ScriptedModel([
        tool_completion("run_command", {"command": "go"}), Completion("done")]), run_command=execute) as a, \
            make_sdk(review_pg_config, ScriptedModel([]), run_command=execute) as b:
        await stop_scheduler(a)
        await stop_scheduler(b)
        await a.as_owner("owner").run("c", "go")
        await a.supervisor.publish_outbox()
        await a.store.backfill_job_archive_anchors()
        archived = await a.store.archive_eligible_jobs("c", older_than_seconds=0)
        assert archived
        barrier = threading.Barrier(2)
        def selected(conn, cursor, statement, parameters, context, many):
            if "FROM async_jobs" in statement and "archived_at <=" in statement and "async_job_outbox" in statement:
                barrier.wait(timeout=10)
        for store in (a.store, b.store):
            event.listen(store.engine, "after_cursor_execute", selected)
        try:
            results = await asyncio.wait_for(asyncio.gather(
                a.store.purge_archived_jobs(older_than_seconds=0),
                b.store.purge_archived_jobs(older_than_seconds=0)), 20)
            assert sorted(item["count"] for item in results) == [0, 1]
            assert sum(item["by_conversation"].get("c", 0) for item in results) == 1
        finally:
            for store in (a.store, b.store):
                event.remove(store.engine, "after_cursor_execute", selected)

async def test_delete_waits_for_concurrent_staged_file_reservation(review_pg_config, tmp_path):
    from sqlalchemy import select

    from perennial_agent import FileRef
    from perennial_agent import schema as s
    from tests.integration.test_sdk_audit_fixes_postgres import wait_for_database_lock
    reserved, release = threading.Event(), threading.Event()
    config = probes.attached(review_pg_config, tmp_path)
    async with make_sdk(config, ScriptedModel([Completion("done")])) as a, \
            make_sdk(config, ScriptedModel([])) as b:
        await stop_scheduler(a)
        await stop_scheduler(b)
        scope = a.as_owner("owner")
        file = await scope.upload_file(b"CONCURRENT_STAGING_FILE", filename="proof.txt", media_type="text/plain")
        await scope.run("a", "go", attachments=[FileRef(file["id"])])
        await b.as_owner("owner").create_conversation("c")
        def locked(conn, cursor, statement, parameters, context, many):
            if "FROM files" in statement and "FOR UPDATE" in statement:
                reserved.set()
                if not release.wait(10):
                    raise RuntimeError("reservation barrier was not released")
        event.listen(b.store.engine, "after_cursor_execute", locked)
        creating = asyncio.create_task(b.store.responses.create(
            principal_id="owner", conversation_id="c", model="perennial-local", input_text="inspect",
            background=True, metadata={}, request_hash="fixture", previous_response_id=None,
            idempotency_key=None, files=[file]))
        deleting = None
        try:
            assert await asyncio.to_thread(reserved.wait, 5)
            deleting = asyncio.create_task(scope.delete_conversation("a"))
            await asyncio.wait_for(wait_for_database_lock(b.store), 5)
            release.set()
            row = (await creating)["row"]
            await deleting
            assert await scope.get_file(file["id"])
            assert await b.store.call(lambda conn: conn.scalar(select(s.response_input_files.c.file_id)
                .where(s.response_input_files.c.response_id == row["id"]))) == file["id"]
        finally:
            release.set()
            await asyncio.gather(creating, *([deleting] if deleting else []), return_exceptions=True)
            event.remove(b.store.engine, "after_cursor_execute", locked)


async def test_file_reservation_waits_for_blob_cleanup(review_pg_config, tmp_path):
    import hashlib

    from perennial_agent.attachments import owner_prefix
    from tests.integration.test_sdk_audit_fixes_postgres import wait_for_database_lock

    config = probes.attached(review_pg_config, tmp_path)
    async with make_sdk(config, ScriptedModel([])) as sdk:
        await stop_scheduler(sdk)
        data = b"same owner and bytes"
        key = sdk.files.keyring.blob_name(owner_prefix("owner"), hashlib.sha256(data).hexdigest())
        entered, release = threading.Event(), threading.Event()
        original = sdk.attachment_store.blobs.delete

        def blocked(key):
            entered.set()
            assert release.wait(10)
            original(key)

        sdk.attachment_store.blobs.delete = blocked
        cleanup = asyncio.create_task(sdk.files.remove_if_unreferenced(key))
        upload = None
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            upload = asyncio.create_task(sdk.files.as_owner("owner").upload(
                data, media_type="application/octet-stream"))
            await asyncio.wait_for(wait_for_database_lock(sdk.store), 5)
            release.set()
            assert await cleanup
            row = await asyncio.wait_for(upload, 10)
            assert await sdk.files.as_owner("owner").read(row["id"]) == data
        finally:
            release.set()
            await asyncio.gather(cleanup, *([upload] if upload else []), return_exceptions=True)


@pytest.mark.parametrize("name", [
    "test_stale_scan_does_not_remove_upload_that_became_ready",
    "test_adopt_old_file_is_not_stale_while_uploading",
])
async def test_file_cleanup_regressions_on_postgres(name, review_pg_config, tmp_path, monkeypatch):
    from tests import test_attachments

    probe = getattr(test_attachments, name)
    available = {"config": review_pg_config, "tmp_path": tmp_path, "monkeypatch": monkeypatch}
    await probe(**{key: available[key] for key in inspect.signature(probe).parameters})


@pytest.mark.parametrize("refused", [False, True])
async def test_file_cleanup_retry_on_postgres(review_pg_config, tmp_path, monkeypatch, refused):
    from tests.test_attachments import test_failed_file_cleanup_is_retried

    await test_failed_file_cleanup_is_retried(review_pg_config, tmp_path, monkeypatch, refused)
