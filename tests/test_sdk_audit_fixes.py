"""Regression tests for authorization, maintenance and schema audit findings."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select, update

from perennial_agent import Completion, ConfigurationError, ExternalSignal, UnknownConversation
from perennial_agent import schema as s
from perennial_agent.store import Store
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import PendingExecutor, make_sdk
from tests.test_sdk_upgrades import role


async def stop_scheduler(sdk):
    task, sdk._scheduler = sdk._scheduler, None
    if task:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_outbox_is_private_to_the_registered_profile(config):
    observed = []
    async def observer(event):
        observed.append(event)
    async def execute(arguments, context):
        return "PRIVATE_A_TOOL_RESULT"
    async with make_sdk(config, ScriptedModel([
        tool_completion("run_command", {"command": "PRIVATE_A_COMMAND"}), Completion("done")]),
        partition="a", run_command=execute) as a, make_sdk(
            role(config, "role B"), ScriptedModel([]), partition="b", on_event=observer) as b:
        await stop_scheduler(a)
        await stop_scheduler(b)
        await a.as_owner("owner").run("a", "go")
        assert await b.supervisor.publish_outbox() == 0
        assert await a.supervisor.publish_outbox() > 0
        foreign = [event for event in observed if event.conversation_id == "a"]
        assert not foreign


async def test_pending_tool_expiry_is_scoped_to_its_profile(config):
    observed = []
    async def observer(event):
        observed.append(event)
    async with make_sdk(config, ScriptedModel([
        tool_completion("run_command", {"command": "wait"})]), partition="a",
        run_command=PendingExecutor()) as a, make_sdk(role(config, "role B"),
            ScriptedModel([]), partition="b", on_event=observer) as b:
        await stop_scheduler(a)
        await stop_scheduler(b)
        await a.as_owner("owner").run("a", "go")
        await a.store.call(lambda conn: conn.execute(update(s.tool_continuations).values(
            deadline_at=0, external_job_id="PRIVATE_A_EXTERNAL_JOB")))
        assert await b.as_system().reconcile_pending_tools() == 0
        assert not observed
        assert (await a.as_owner("owner").status("a"))["run_state"] == "waiting_tool"
        assert await a.as_system().reconcile_pending_tools() == 1
        assert (await a.as_owner("owner").status("a"))["run_state"] == "needs_recovery"


async def test_retention_preserves_other_profiles_jobs(config):
    async def execute(arguments, context):
        return "done"
    short = config.model_copy(update={"async_tools": config.async_tools.model_copy(
        update={"retrieved_retention_seconds": 0, "archived_retention_seconds": 0})})
    async with make_sdk(config, ScriptedModel([
        tool_completion("run_command", {"command": "go"}), Completion("done")]),
        partition="a", run_command=execute) as a, make_sdk(role(short, "role B"),
            ScriptedModel([]), partition="b") as b:
        await stop_scheduler(a)
        await stop_scheduler(b)
        await a.as_owner("owner").run("a", "go")
        await a.supervisor.publish_outbox()
        await a.store.backfill_job_archive_anchors()
        before = await a.store.call(lambda conn: conn.execute(select(s.async_jobs)).mappings().all())
        assert before and before[0]["archived_at"] is None
        await b.supervisor.run_retention()
        after = await a.store.call(lambda conn: conn.execute(select(s.async_jobs)).mappings().all())
        assert after and after[0]["archived_at"] is None


async def test_event_reads_reject_reassignment_after_authorization(config, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    async with make_sdk(config, ScriptedModel([]), partition="a") as a, make_sdk(
        role(config, "role B"), ScriptedModel([]), partition="b") as b:
        await stop_scheduler(a)
        await stop_scheduler(b)
        await a.as_owner("owner").create_conversation("c")
        original = a.store.list_events
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        monkeypatch.setattr(a.store, "list_events", delayed)
        reader = asyncio.create_task(a.as_owner("owner").read_events("c"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await b.as_system().reconfigure_partition("c", expected_partition="a",
                                                    expected_fingerprint=a.profile_fingerprint)
            await b.events_bus.emit("c", "test.private", {"secret": "PRIVATE_B_AFTER_REASSIGNMENT"})
        finally:
            release.set()
        with pytest.raises(ConfigurationError):
            await reader


async def test_signal_reads_reject_reassignment_after_authorization(config, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    async with make_sdk(config, ScriptedModel([]), partition="a") as a, make_sdk(
        role(config, "role B"), ScriptedModel([]), partition="b") as b:
        await stop_scheduler(a)
        await stop_scheduler(b)
        await a.as_owner("owner").create_conversation("c")
        original = a.store.signals.list
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        monkeypatch.setattr(a.store.signals, "list", delayed)
        reader = asyncio.create_task(a.as_owner("owner").pending_signals("c"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await b.as_system().reconfigure_partition("c", expected_partition="a",
                                                    expected_fingerprint=a.profile_fingerprint)
            await b.as_owner("owner").submit_signal("c", ExternalSignal(
                event_id="private-b", event_type="message.received", source="host",
                payload={"message": "PRIVATE_B_SIGNAL_PAYLOAD"}))
        finally:
            release.set()
        with pytest.raises(ConfigurationError):
            await reader


async def test_signal_reads_reject_conversation_generation_reuse(config, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    async with make_sdk(config, ScriptedModel([])) as sdk:
        await stop_scheduler(sdk)
        first = sdk.as_owner("first-owner")
        await first.create_conversation("c")
        original = sdk.store.signals.list
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        monkeypatch.setattr(sdk.store.signals, "list", delayed)
        reader = asyncio.create_task(first.pending_signals("c"))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await first.delete_conversation("c")
            second = sdk.as_owner("second-owner")
            await second.create_conversation("c")
            await second.submit_signal("c", ExternalSignal(event_id="private-second-owner",
                event_type="message.received", source="host",
                payload={"message": "PRIVATE_SECOND_OWNER_PAYLOAD"}))
        finally:
            release.set()
        with pytest.raises(UnknownConversation):
            await reader


async def test_signal_writes_reject_conversation_generation_reuse(config, monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    async with make_sdk(config, ScriptedModel([])) as sdk:
        await stop_scheduler(sdk)
        first = sdk.as_owner("first-owner")
        await first.create_conversation("c")
        original = sdk.store.signals.submit
        async def delayed(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)
        monkeypatch.setattr(sdk.store.signals, "submit", delayed)
        writer = asyncio.create_task(first.submit_signal("c", ExternalSignal(
            event_id="from-old-owner", event_type="message.received", source="host",
            payload={"message": "INJECTED_FIRST_OWNER_PAYLOAD"})))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            await first.delete_conversation("c")
            second = sdk.as_owner("second-owner")
            await second.create_conversation("c")
        finally:
            release.set()
        with pytest.raises(UnknownConversation):
            await writer
        assert await second.pending_signals("c") == []


async def test_current_schema_check_rejects_an_unconstrained_feed(config):
    store = Store(config.database)
    try:
        await store.migrate()
        def damage(conn):
            conn.exec_driver_sql("CREATE TABLE feed_unconstrained AS SELECT * FROM event_feed")
            conn.exec_driver_sql("DROP TABLE event_feed")
            conn.exec_driver_sql("ALTER TABLE feed_unconstrained RENAME TO event_feed")
        await store.call(damage)
        with pytest.raises(ConfigurationError, match="invalid"):
            await store.check_schema()
    finally:
        await store.close()
