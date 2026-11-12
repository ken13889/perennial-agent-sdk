"""Operational surface: runner loss, run results, retention, and the management command."""
from __future__ import annotations

import asyncio

import pytest

from continuum_agent import Completion, ExternalSignal, ToolResult, UnknownConversation
from continuum_agent.manage import orchestration_command
from tests.helpers import ScriptedModel
from tests.orch import PendingExecutor, build_then_answer, make_sdk


async def test_a_dead_runner_is_discoverable_and_taken_over_by_another_worker(config):
    async with make_sdk(config, ScriptedModel([])) as scheduler:
        await scheduler.as_owner("test-owner").create_conversation("c")
        lease = await scheduler.store.acquire("run:c", 30)
        assert lease is not None
        started = await scheduler.store.start_run(lease, "c", "do it", "r1")
        # Live runner: not available to anyone else.
        assert await scheduler.as_system().list_runnable() == []
        assert (await scheduler.as_owner("test-owner").pending_work("c")).reason == "running"
        await scheduler.store.release(lease)  # the worker died; its lease ran out
        runnable = await scheduler.as_system().list_runnable()
        assert [(r.conversation_id, r.reason) for r in runnable] == [("c", "runner_lost")]
        work = await scheduler.as_owner("test-owner").pending_work("c")
        assert work.runnable and work.reason == "runner_lost" and not work.runner_live
    async with make_sdk(config, ScriptedModel([Completion("taken over")])) as worker:
        result = await worker.as_owner("test-owner").resume("c")
        assert result.status == "completed" and result.run_id == started["id"]
        assert result.content == "taken over"


async def test_run_results_can_be_fetched_by_id(config):
    async with make_sdk(config, ScriptedModel([Completion("first"), Completion("second")])) as sdk:
        one = await sdk.as_owner("test-owner").run("c", "a", request_id="r1")
        two = await sdk.as_owner("test-owner").run("c", "b", request_id="r2")
        assert (await sdk.as_owner("test-owner").get_run_result("c", one.run_id)).content == "first"
        assert (await sdk.as_owner("test-owner").get_run_result("c", two.run_id)).content == "second"
        with pytest.raises(UnknownConversation):
            await sdk.as_owner("test-owner").get_run_result("other", one.run_id)


async def test_prune_removes_only_closed_bookkeeping(config):
    executor = PendingExecutor()
    async with make_sdk(config, build_then_answer("ok"), run_command=executor) as sdk:
        key = (await sdk.as_owner("test-owner").run("c", "go")).waiting_on[0]
        await sdk.as_owner("test-owner").create_conversation("idle")
        await sdk.as_owner("test-owner").submit_signal("idle", ExternalSignal(
            event_id="open", event_type="timer.triggered", source="clock"))
        await sdk.as_owner("test-owner").submit_signal("c", ExternalSignal(
            event_id="seen", event_type="timer.triggered", source="clock"))
        # Nothing is closed yet: a wait, an unseen signal and a pending signal all stay.
        assert await sdk.as_system().prune_orchestration_records(older_than_seconds=0) == {
            "dry_run": False, "continuations": 0, "authorizations": 0, "signals": 0}
        await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result=ToolResult("done"),
                                     executor_ref="docker-gw")
        await sdk.as_owner("test-owner").resume("c")
        await asyncio.sleep(0.01)
        preview = await sdk.as_system().prune_orchestration_records(older_than_seconds=0, dry_run=True)
        assert preview["continuations"] == 1 and preview["signals"] == 1
        assert await sdk.store.control.get_continuation(key) is not None, "dry run deletes nothing"
        done = await sdk.as_system().prune_orchestration_records(older_than_seconds=0)
        assert done["continuations"] == 1 and done["signals"] == 1
        assert await sdk.store.control.get_continuation(key) is None
        # The transcript and the unseen signal are untouched.
        assert [m.content for m in await sdk.store.read_messages("c") if m.role == "tool"] == ["done"]
        assert [s["event_id"] for s in await sdk.as_owner("test-owner").pending_signals("idle")] == ["open"]
        assert (await sdk.as_owner("test-owner").read_events("c", 0)).events


async def test_management_command_reports_runnable_and_waiting_work(config):
    executor = PendingExecutor()
    async with make_sdk(config, build_then_answer("ok"), run_command=executor) as sdk:
        await sdk.as_owner("test-owner").run("waiting", "go")
        await sdk.as_owner("test-owner").enqueue("queued", "later")
        report = await orchestration_command(config, ["status"])
        assert [r["conversation_id"] for r in report["runnable"]] == ["queued"]  # type: ignore[index]
        assert [w["conversation_id"] for w in report["waiting_tools"]] == ["waiting"]  # type: ignore[index]
        pruned = await orchestration_command(config, ["prune", "--dry-run",
                                                      "--older-than-seconds", "3600"])
        assert pruned["dry_run"] is True and pruned["signals"] == 0
        with pytest.raises(ValueError):
            await orchestration_command(config, ["explode"])
