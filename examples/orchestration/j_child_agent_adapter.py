"""Durable child-agent delegation with a host-owned reservation store.

Demonstrates the reference adapter in ``child_agent_host.py``:

1. A child environment is offline when the parent first delegates. The host commits a
   reservation and returns a remote operation handle; the reservation survives until a
   child worker becomes reachable again.
2. Main -> review -> tests runs as ordinary, independently discoverable runs and tool
   jobs. A single host worker slot drives recovery work one exact item at a time:
   queued runs, passive child observations and durable wakeups. Blocking ancestors park
   and results unblock them exactly once.

Everything runs offline against a throwaway SQLite database.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import suppress
from pathlib import Path

from pydantic import Field

from common import (
    NullEmbedder,
    NullIndex,
    ScriptedModel,
    CharCounter,
    make_config,
    make_worker,
    scratch_directory,
    tool_call,
)
from child_agent_host import (
    Attached,
    ChildAgentAdapter,
    ChildRouteConfig,
    HostStore,
    SDKChildRoute,
)
from perennial_agent import (
    AsyncToolConfig,
    Completion,
    ExecutionIdentity,
    RemoteOperation,
    ToolAttemptRef,
    ToolContext,
    ToolSpec,
)
from perennial_agent.tools import Arguments


class DelegateArgs(Arguments):
    task: str = Field(default="task")


async def stop_scheduler(sdk) -> None:
    scheduler = getattr(sdk, "_scheduler", None)
    if scheduler is None:
        return
    scheduler.cancel()
    with suppress(asyncio.CancelledError):
        await scheduler
    sdk._scheduler = None


async def _child_sdk(config, model):
    sdk = make_worker(config, model)
    await sdk.__aenter__()
    await stop_scheduler(sdk)
    return sdk


async def offline_then_recovered(directory: Path) -> dict:
    config = make_config(directory)
    host = HostStore(directory / "offline-host.db")
    holder: dict = {"sdk": None}
    identity = ExecutionIdentity(agent_id="review")
    route = SDKChildRoute(
        operation_name="review", owner_id="test-owner", identity=identity,
        sdk_provider=lambda: holder["sdk"])
    adapter = ChildAgentAdapter(host, ChildRouteConfig(route=route), poll_interval_seconds=0.02)
    context = ToolContext(
        "main", "run-1", 1, "call-1", "offline-call",
        identity=ExecutionIdentity(agent_id="main"), owner_id="test-owner",
        correlation_id="example-correlation")
    operation = await adapter.start({"task": "review offline"}, None, context=context)
    reserved = await host.get("test-owner", "offline-call")
    # The child environment is offline: the reservation remains as the durable handle.
    offline_status = await adapter.status(operation)
    child = await _child_sdk(config, ScriptedModel([Completion("reviewed after offline")]))
    try:
        holder["sdk"] = child
        waiting = await adapter.status(operation)
        bound = await host.get("test-owner", "offline-call")
        result = await child.as_owner("test-owner").resume(
            bound["child_conversation_id"], expected_run_id=bound["child_run_id"])
        final = await adapter.status(operation)
        probe = await adapter.recover(ToolAttemptRef("offline-call", 1, operation.operation_id))
        return {
            "offline_phase": reserved["phase"],
            "offline_child_run_id": reserved["child_run_id"],
            "offline_detail": dict(offline_status.detail or {}).get("offline"),
            "reconnected": waiting.detail is not None and bound["child_run_id"] is not None,
            "child_result": result.content,
            "terminal": final.content,
            "recoverable": isinstance(probe, Attached),
        }
    finally:
        await child.close()


async def nested_graph(directory: Path) -> dict:
    host = HostStore(directory / "nested-host.db")
    holder: dict = {"sdk": None}
    review = SDKChildRoute(
        operation_name="review", owner_id="test-owner",
        identity=ExecutionIdentity(agent_id="review"),
        sdk_provider=lambda: holder["sdk"])
    tests = SDKChildRoute(
        operation_name="tests", owner_id="test-owner",
        identity=ExecutionIdentity(agent_id="tests"),
        sdk_provider=lambda: holder["sdk"])
    review_adapter = ChildAgentAdapter(
        host, ChildRouteConfig(route=review, prompt_template="Review the task."),
        poll_interval_seconds=0.02)
    tests_adapter = ChildAgentAdapter(
        host, ChildRouteConfig(route=tests, prompt_template="Run the tests."),
        poll_interval_seconds=0.02)
    tools = [
        ToolSpec("review", "delegate review", DelegateArgs, None, True,
                 adapter=review_adapter, recovery_policy="deduplicated_launch",
                 max_launches=3, observation_policy="passive"),
        ToolSpec("tests", "delegate tests", DelegateArgs, None, True,
                 adapter=tests_adapter, recovery_policy="deduplicated_launch",
                 max_launches=3, observation_policy="passive"),
    ]
    model = ScriptedModel([
        tool_call("review", {"task": "review", "execution_mode": "background"}, "r"),
        Completion("waiting for review"),
        tool_call("tests", {"task": "tests", "execution_mode": "background"}, "t"),
        Completion("waiting for tests"),
        Completion("tests passed"),
        Completion("review complete"),
        Completion("main complete"),
    ])
    config = make_config(directory).model_copy(update={"async_tools": AsyncToolConfig(
        enabled=True, unread_grace_turns=0, foreground_yield_after_seconds=1.0,
        model_modes=("foreground", "background", "detached"),
        execution_timeout_seconds=10, scheduler_poll_seconds=0.01,
        reconcile_interval_seconds=0.01, heartbeat_seconds=0.05,
        shutdown_grace_seconds=1, max_concurrent_resumes=1,
        recovery_probe_timeout_seconds=1, recovery_retry_base_seconds=0.02,
        recovery_retry_max_seconds=0.2, recovery_backoff_jitter=0.0,
        result_preview_chars=2048)})
    sdk = make_worker(config, model, tools=tools)
    await sdk.__aenter__()
    holder["sdk"] = sdk
    try:
        await stop_scheduler(sdk)
        first = await sdk.as_owner("test-owner").run("main", "do main task")
        assert first.status == "paused" and first.reason == "awaiting_background_jobs"

        async def main_completed() -> bool:
            conversation = await sdk.store.conversation("main")
            if not conversation.get("active_run_id"):
                return True
            run = await sdk.store.get_run(conversation["active_run_id"])
            return run["status"] == "completed"

        deadline = asyncio.get_running_loop().time() + 10.0
        while not await main_completed() and asyncio.get_running_loop().time() < deadline:
            # One worker slot: discover one exact item and execute it. Queued runs,
            # passive observations and wakes all use the same public primitives.
            page = await sdk.as_system().list_recovery_work(limit=1)
            for item in page.items:
                await sdk.as_system().execute_recovery_work(item)
            await asyncio.sleep(0.01)
        assert await main_completed(), "main did not complete within the example budget"
        links = await host.descendants(owner_id="test-owner", conversation_id="main")
        main_messages = await sdk.store.read_messages("main", 0, 100)
        tool_replies = [m for m in main_messages if m.role == "tool"]
        return {
            "main_completed": True,
            "graph": sorted(
                (link["operation_name"], link["depth"], link["terminal_state"])
                for link in links),
            "tool_replies_on_main": len(tool_replies),
            "model_turns": len(model.requests),
        }
    finally:
        await sdk.close()


async def main() -> dict:
    directory = scratch_directory()
    offline_dir = directory / "offline"
    nested_dir = directory / "nested"
    offline_dir.mkdir()
    nested_dir.mkdir()
    offline = await offline_then_recovered(offline_dir)
    nested = await nested_graph(nested_dir)
    return {"offline": offline, "nested": nested}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(main()), indent=2))
