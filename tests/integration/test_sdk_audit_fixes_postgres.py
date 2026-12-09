"""PostgreSQL regressions for audited authorization and concurrency failures."""
from __future__ import annotations

import asyncio
import threading

import pytest
from sqlalchemy import event, update

from perennial_agent import DatabaseConfig
from perennial_agent import schema as s
from tests import test_sdk_audit_fixes as probes
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import PendingExecutor, make_sdk
from tests.test_sdk_audit_fixes import stop_scheduler

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(("name", "needs_patch"), [
    ("test_outbox_is_private_to_the_registered_profile", False),
    ("test_pending_tool_expiry_is_scoped_to_its_profile", False),
    ("test_retention_preserves_other_profiles_jobs", False),
    ("test_event_reads_reject_reassignment_after_authorization", True),
    ("test_signal_reads_reject_reassignment_after_authorization", True),
    ("test_signal_reads_reject_conversation_generation_reuse", True),
    ("test_signal_writes_reject_conversation_generation_reuse", True),
    ("test_current_schema_check_rejects_an_unconstrained_feed", False),
])
async def test_on_postgres(name, needs_patch, isolated_database_url, config, monkeypatch):
    config = config.model_copy(update={"database": DatabaseConfig(
        url=isolated_database_url, auto_migrate=True)})
    await getattr(probes, name)(config, **({"monkeypatch": monkeypatch} if needs_patch else {}))


async def wait_for_database_lock(store):
    from sqlalchemy import text
    for _ in range(500):
        if await store.call(lambda conn: conn.scalar(text(
            "SELECT count(*) FROM pg_stat_activity WHERE datname=current_database() "
            "AND wait_event_type='Lock' AND pid<>pg_backend_pid()")), write=False):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("Competing transaction did not wait for a lock")


@pytest.mark.parametrize("first", ["expiry", "completion"])
async def test_expiry_and_completion_serialize_without_deadlock(first, isolated_database_url, config):
    config = config.model_copy(update={"database": DatabaseConfig(
        url=isolated_database_url, auto_migrate=True)})
    executor = PendingExecutor()
    async with make_sdk(config, ScriptedModel([
        tool_completion("run_command", {"command": "wait"})]), run_command=executor) as sdk:
        await stop_scheduler(sdk)
        scope = sdk.as_owner("owner")
        await scope.run("c", "go")
        pending = (await scope.list_pending_tools("c"))[0]
        await sdk.store.call(lambda conn: conn.execute(update(s.tool_continuations).values(deadline_at=0)))
        locked, release = threading.Event(), threading.Event()
        def after_cursor(conn, cursor, statement, parameters, context, many):
            if "FROM conversations" in statement and "FOR UPDATE" in statement and not locked.is_set():
                locked.set()
                if not release.wait(10):
                    raise RuntimeError("regression barrier not released")
        event.listen(sdk.store.engine, "after_cursor_execute", after_cursor)
        async def complete():
            return await scope.submit_tool_result("c", execution_key=pending.execution_key,
                executor_ref=pending.executor_ref, result="finished")
        work = []
        try:
            work.append(asyncio.create_task(sdk.store.control.expire_overdue() if first == "expiry" else complete()))
            assert await asyncio.to_thread(locked.wait, 5)
            work.append(asyncio.create_task(complete() if first == "expiry" else sdk.store.control.expire_overdue()))
            await asyncio.wait_for(wait_for_database_lock(sdk.store), 5)
            release.set()
            results = await asyncio.wait_for(asyncio.gather(*work), 10)
            receipt = results[1] if first == "expiry" else results[0]
            assert receipt.status == ("late_ignored" if first == "expiry" else "accepted")
        finally:
            release.set()
            await asyncio.gather(*work, return_exceptions=True)
            event.remove(sdk.store.engine, "after_cursor_execute", after_cursor)
