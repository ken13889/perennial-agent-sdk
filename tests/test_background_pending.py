"""The three execution behaviours side by side, and external completion of detached jobs."""
from __future__ import annotations

import asyncio

import pytest

from perennial_agent import Completion, RecoveryRequired, ToolResult
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import PendingExecutor, callback_hooks, events_of, kinds, make_sdk
from tests.test_async_jobs import async_config


async def until(predicate, limit=10.0):
    deadline = asyncio.get_running_loop().time() + limit
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(0.02)
    return False


async def test_a_detached_job_completed_externally_wakes_the_run_automatically(config):
    """Behaviour B with an external executor: the model continues, the result arrives later."""
    cfg = async_config(config)
    executor = PendingExecutor()
    model = ScriptedModel([
        tool_completion("run_command", {"command": "long build", "execution_mode": "background"},
                        "bg"),
        Completion("started the build; waiting for it"),  # draft while the job is in flight
        Completion("the build result was integrated")])
    async with make_sdk(cfg, model, run_command=executor) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "build in the background")
        assert result.status == "paused" and result.reason == "awaiting_background_jobs"
        # The detached handler runs in its own task; wait for the executor's answer.
        assert await until(lambda: _has_pending(sdk, "c"))
        pending = await sdk.as_owner("test-owner").list_pending_tools("c")
        assert len(pending) == 1 and pending[0].blocking is False
        job = await sdk.store.get_job_by_execution_key("c", pending[0].execution_key)
        assert job["state"] == "pending" and job["background_visible"] is True
        # The model-facing job list still shows it as active work.
        listed = await sdk.as_owner("test-owner").jobs("c")
        assert [j["state"] for j in listed["jobs"]] == ["pending"]
        receipt = await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=pending[0].execution_key,
                                               result="image sha256:ff", executor_ref="docker-gw")
        assert receipt.status == "accepted"
        # The SDK's own scheduler resumes it: a detached job needs no external wake-up.
        assert await until(lambda: _completed(sdk, "c"))
        last = (await sdk.store.read_messages("c"))[-1]
        assert last.role == "assistant" and last.content == "the build result was integrated"
        assert any("image sha256:ff" in m["content"] for m in model.calls[-1]["messages"])
        assert len(executor.calls) == 1


async def _has_pending(sdk, conversation_id):
    return bool(await sdk.as_owner("test-owner").list_pending_tools(conversation_id))


async def _count_pending(sdk, conversation_id, count):
    return len(await sdk.as_owner("test-owner").list_pending_tools(conversation_id)) == count


async def _completed(sdk, conversation_id):
    return (await sdk.as_owner("test-owner").status(conversation_id))["status"] == "completed"


async def test_all_three_behaviours_in_one_conversation(config):
    cfg = async_config(config)
    executor = PendingExecutor()
    seen = []

    async def mixed(arguments, context):
        seen.append(arguments["command"])
        if arguments["command"] == "quick":
            return "immediate result"          # A: immediate
        return await executor(arguments, context)  # B / C: executor accepts and answers later

    model = ScriptedModel([
        tool_completion("run_command", {"command": "quick"}, "a"),
        tool_completion("run_command", {"command": "slow background",
                                        "execution_mode": "background"}, "b"),
        tool_completion("run_command", {"command": "blocking build"}, "c"),
        Completion("everything is done")])
    async with make_sdk(cfg, model, run_command=mixed) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "do all three")
        # The blocking call (C) held the run; A completed and B is detached.
        assert result.status == "waiting_tool" and len(result.waiting_on) == 1
        assert await until(lambda: _count_pending(sdk, "c", 2))
        pending = {p.tool_call_id: p for p in await sdk.as_owner("test-owner").list_pending_tools("c")}
        assert set(pending) == {"b", "c"}
        assert pending["b"].blocking is False and pending["c"].blocking is True
        replies = {m.tool_call_id: m.content for m in await sdk.store.read_messages("c")
                   if m.role == "tool"}
        assert replies["a"] == "immediate result" and "job_id" in replies["b"]
        assert "c" not in replies, "the blocking call has no reply until its result arrives"
        for call_id, text in (("b", "background done"), ("c", "build done")):
            await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=pending[call_id].execution_key,
                                         result=text, executor_ref="docker-gw")
        # The external completion of the blocking call is what makes the run resumable.
        assert (await sdk.as_owner("test-owner").status("c"))["run_state"] == "queued"
        done = await sdk.as_owner("test-owner").resume("c")
        if done.status != "completed":
            assert await until(lambda: _completed(sdk, "c"))
        assert (await sdk.as_owner("test-owner").status("c"))["status"] == "completed"
        assert seen == ["quick", "slow background", "blocking build"]


async def test_timeout_is_reported_as_timeout_and_never_retried(config):
    categories = []

    async def slow(arguments, context):
        await asyncio.sleep(5)
        return "too late"

    async def on_error(error):
        categories.append((error.category, error.error_type))

    cfg = config.model_copy(update={"agent": config.agent.model_copy(
        update={"tool_timeout_seconds": 0.2})})
    model = ScriptedModel([tool_completion("run_command", {"command": "sleep"}, "s")])
    async with make_sdk(cfg, model, run_command=slow,
                        tool_hooks=callback_hooks(on_error=on_error)) as sdk:
        with pytest.raises(RecoveryRequired) as error:
            await sdk.as_owner("test-owner").run("c", "go")
        assert categories == [("timeout", "ExecutionTimeout")]
        assert (await sdk.as_owner("test-owner").status("c"))["run_state"] == "needs_recovery"
        names = kinds(await events_of(sdk, "c"))
        assert "tool.requires_recovery" in names and "agent.run.needs_recovery" in names
        model.responses.append(Completion("reconciled"))
        await sdk.as_owner("test-owner").resolve_tool("c", error.value.execution_key, ToolResult("it did run"))
        assert (await sdk.as_owner("test-owner").resume("c")).content == "reconciled"


async def test_executor_unavailable_is_uncertain_not_silently_retried(config):
    calls = []

    async def unavailable(arguments, context):
        calls.append(1)
        raise ConnectionRefusedError("gateway down")
    model = ScriptedModel([tool_completion("run_command", {"command": "x"}, "x")])
    async with make_sdk(config, model, run_command=unavailable) as sdk:
        with pytest.raises(RecoveryRequired):
            await sdk.as_owner("test-owner").run("c", "go")
        with pytest.raises(RecoveryRequired):
            await sdk.as_owner("test-owner").resume("c")
    assert calls == [1], "an HTTP-style failure is never retried automatically"
