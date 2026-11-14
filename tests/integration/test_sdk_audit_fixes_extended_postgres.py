"""PostgreSQL regressions for storage, queue replay, and snapshot isolation."""
from __future__ import annotations

import asyncio
import threading

import pytest
from sqlalchemy import event

from continuum_agent import ConfigurationError, DatabaseConfig
from continuum_agent.store import Store
from tests import test_sdk_audit_fixes_extended as probes
from tests.helpers import ScriptedModel
from tests.integration.test_sdk_audit_fixes_postgres import wait_for_database_lock
from tests.orch import make_sdk
from tests.test_sdk_audit_fixes import stop_scheduler
from tests.test_sdk_upgrades import role

pytestmark = pytest.mark.integration


@pytest.fixture
def triple_pg_config(isolated_database_url, config):
    return config.model_copy(update={"database": DatabaseConfig(
        url=isolated_database_url, auto_migrate=True)})


@pytest.mark.parametrize(("name", "directories"), [
    ("test_hidden_history_tool_is_absent_from_truncation_guidance", False),
    ("test_hidden_history_call_is_rejected", False),
    ("test_infrastructure_rejects_different_effective_storage_roots", True),
    ("test_embedding_maintenance_is_private_to_its_profile", False),
])
async def test_on_postgres(name, directories, triple_pg_config, tmp_path, monkeypatch):
    await getattr(probes, name)(triple_pg_config,
        **({"tmp_path": tmp_path, "monkeypatch": monkeypatch} if directories else {}))


@pytest.mark.parametrize("terminal", ["completed", "cancelled"])
async def test_terminal_reassertion_on_postgres(triple_pg_config, terminal):
    store = Store(triple_pg_config.database)
    try:
        await store.migrate()
        await probes.test_terminal_reassertion_preserves_the_promoted_run(store, terminal)
    finally:
        await store.close()


async def test_queue_page_snapshot_serializes_with_profile_reassignment(triple_pg_config, monkeypatch):
    checked, release = threading.Event(), threading.Event()
    async with make_sdk(triple_pg_config, ScriptedModel([]), partition="a") as a, \
            make_sdk(role(triple_pg_config, "role B"), ScriptedModel([]), partition="b") as b:
        await stop_scheduler(a)
        await stop_scheduler(b)
        await a.as_owner("owner").create_conversation("c")
        original = a.store.requests.page
        def pause_after_profile_check(conn, cursor, statement, parameters, context, many):
            if "FROM conversations" in statement:
                checked.set()
                if not release.wait(10):
                    raise RuntimeError("audit barrier was not released")
        async def page(*args, **kwargs):
            # Installed only after OwnerScope's preflight has finished. This pauses
            # the real repository's own profile query inside its data transaction.
            event.listen(a.store.engine, "after_cursor_execute", pause_after_profile_check)
            try:
                return await original(*args, **kwargs)
            finally:
                event.remove(a.store.engine, "after_cursor_execute", pause_after_profile_check)
        monkeypatch.setattr(a.store.requests, "page", page)
        reader = asyncio.create_task(a.as_owner("owner").list_queued_requests("c"))
        moving = None
        try:
            assert await asyncio.to_thread(checked.wait, 5)
            moving = asyncio.create_task(b.as_system().reconfigure_partition("c", expected_partition="a",
                                                    expected_fingerprint=a.profile_fingerprint))
            await asyncio.wait_for(wait_for_database_lock(b.store), 5)
            release.set()
            assert "PRIVATE_B_QUEUED_TEXT" not in str(await reader)
            await moving
            await b.as_owner("owner").enqueue("c", "PRIVATE_B_QUEUED_TEXT",
                                             request_id="b", when_busy="queue")
            with pytest.raises(ConfigurationError):
                await a.as_owner("owner").list_queued_requests("c")
        finally:
            release.set()
            if moving is not None:
                await asyncio.gather(moving, return_exceptions=True)
            await asyncio.gather(reader, return_exceptions=True)
