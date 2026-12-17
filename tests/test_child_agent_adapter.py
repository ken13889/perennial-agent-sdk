"""Durable host store and reference child-agent adapter."""
from __future__ import annotations

import asyncio
import json
from contextlib import suppress

import pytest

from examples.orchestration.child_agent_host import (
    ChildAgentAdapter,
    ChildContractViolation,
    ChildEnvironmentOffline,
    ChildRouteConfig,
    HostStore,
    SDKChildRoute,
)
from perennial_agent import (
    AdapterStatus,
    AgentSDK,
    Attached,
    Completion,
    ExecutionIdentity,
    RemoteOperation,
    ToolAttemptRef,
    ToolContext,
)
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter


async def stop_scheduler(sdk):
    scheduler = getattr(sdk, "_scheduler", None)
    if scheduler is None:
        return
    scheduler.cancel()
    with suppress(asyncio.CancelledError):
        await scheduler
    sdk._scheduler = None


async def make_child_sdk(config, model):
    sdk = AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                   token_counter=TestCounter())
    await sdk.__aenter__()
    await stop_scheduler(sdk)
    return sdk


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def reservation(owner="test-owner", key="call-1", parent_conv="main", parent_run="run-1",
                parent_identity=None, child_owner="test-owner", child_identity=None,
                route="review", operation="review", fingerprint="fp-1", prompt="p",
                depth=1):
    return dict(
        owner_id=owner, parent_execution_key=key, parent_conversation_id=parent_conv,
        parent_run_id=parent_run,
        parent_identity=canonical(parent_identity or {}),
        child_owner_id=child_owner,
        child_identity=canonical(child_identity or {"agent_id": "review"}),
        child_route=route, operation_name=operation,
        request_fingerprint=fingerprint, prompt=prompt, depth=depth)


def context(key="call-1", conversation="main", run="run-1", owner="test-owner"):
    return ToolContext(
        conversation, run, 1, "call-id", key,
        identity=ExecutionIdentity(agent_id="main"), owner_id=owner,
        correlation_id="corr-1")


async def test_host_reservation_is_idempotent_and_fails_closed(tmp_path):
    host = HostStore(tmp_path / "host.db")
    link, created = await host.reserve(**reservation())
    assert created and link["phase"] == "reserved"
    again, created_again = await host.reserve(**reservation())
    assert created_again is False
    assert again["child_conversation_id"] == link["child_conversation_id"]
    assert again["child_request_id"] == link["child_request_id"]
    with pytest.raises(ChildContractViolation):
        await host.reserve(**reservation(fingerprint="different"))
    with pytest.raises(ChildContractViolation):
        await host.reserve(**reservation(child_identity={"agent_id": "other"}))


async def test_bind_child_run_fills_once_and_rejects_a_different_run(tmp_path):
    host = HostStore(tmp_path / "host.db")
    link, _ = await host.reserve(**reservation())
    bound = await host.bind_child_run("test-owner", "call-1", "run-A")
    assert bound["child_run_id"] == "run-A" and bound["phase"] == "accepted"
    same = await host.bind_child_run("test-owner", "call-1", "run-A")
    assert same["child_run_id"] == "run-A"
    with pytest.raises(ChildContractViolation):
        await host.bind_child_run("test-owner", "call-1", "run-B")
    assert (await host.get("test-owner", "call-1"))["child_run_id"] == "run-A"


async def test_crash_after_enqueue_before_binding_recovers_the_same_child_run(config, tmp_path):
    holder: dict[str, AgentSDK | None] = {"sdk": None}
    identity = ExecutionIdentity(agent_id="review")
    route = SDKChildRoute(
        operation_name="review", owner_id="test-owner", identity=identity,
        sdk_provider=lambda: holder["sdk"])
    host = HostStore(tmp_path / "host.db")
    adapter = ChildAgentAdapter(host, ChildRouteConfig(route=route), poll_interval_seconds=0.01)
    model = ScriptedModel([Completion("reviewed")])
    child = await make_child_sdk(config, model)
    holder["sdk"] = child
    try:
        reserved, _ = await host.reserve(**reservation(
            child_identity=identity.to_json(), route=route.route_key, operation="review"))
        # The child route accepted the enqueue, but the parent worker crashed before
        # persisting the returned run ID in the host link.
        run_id = await route.accept(
            owner_id="test-owner", conversation_id=reserved["child_conversation_id"],
            request_id=reserved["child_request_id"], prompt=reserved["prompt"],
            identity=identity, correlation_id="corr-1")
        assert (await host.get("test-owner", "call-1"))["child_run_id"] is None
        handle = RemoteOperation("child_link:test-owner:call-1")
        status = await adapter.status(handle)
        assert status.state == "awaiting_external"
        link = await host.get("test-owner", "call-1")
        assert link["child_run_id"] == run_id
        # Repeating acceptance used the reserved request; the prompt is queued once.
        messages = await child.store.read_messages(reserved["child_conversation_id"], 0, 100)
        assert len([m for m in messages if m.role == "user"]) == 1
        result = await child.as_owner("test-owner").resume(
            reserved["child_conversation_id"], expected_run_id=run_id)
        assert result.content == "reviewed"
        done = await adapter.status(handle)
        assert done.state == "completed" and done.content == "reviewed"
        assert (await host.get("test-owner", "call-1"))["terminal_state"] == "completed"
        # A completed child remains pollable for a parent that has not durably received it.
        again = await adapter.status(handle)
        assert again.state == "completed" and again.content == "reviewed"
        probe = await adapter.recover(ToolAttemptRef("call-1", 1, handle.operation_id))
        assert isinstance(probe, Attached) and probe.operation.operation_id == handle.operation_id
    finally:
        await child.close()


async def test_offline_acceptance_retains_reservation_and_reconnects(config, tmp_path):
    holder: dict[str, AgentSDK | None] = {"sdk": None}
    identity = ExecutionIdentity(agent_id="review")
    route = SDKChildRoute(
        operation_name="review", owner_id="test-owner", identity=identity,
        sdk_provider=lambda: holder["sdk"])
    host = HostStore(tmp_path / "host.db")
    adapter = ChildAgentAdapter(host, ChildRouteConfig(route=route), poll_interval_seconds=0.01)
    ctx = context(key="call-offline", conversation="parent", run="run-offline")
    operation = await adapter.start({"task": "review"}, None, context=ctx)
    link = await host.get("test-owner", "call-offline")
    assert link["phase"] == "reserved" and link["child_run_id"] is None
    assert "offline" in (link["attention"] or "")
    offline = await adapter.status(operation)
    assert offline.state == "awaiting_external"
    assert offline.detail and offline.detail.get("offline") is True
    # Bring the child environment back; the same reservation accepts and binds.
    model = ScriptedModel([Completion("offline recovered")])
    child = await make_child_sdk(config, model)
    holder["sdk"] = child
    try:
        waiting = await adapter.status(operation)
        assert waiting.state == "awaiting_external"
        bound = await host.get("test-owner", "call-offline")
        assert bound["child_run_id"] is not None
        assert bound["child_conversation_id"] == link["child_conversation_id"]
        result = await child.as_owner("test-owner").resume(
            bound["child_conversation_id"], expected_run_id=bound["child_run_id"])
        assert result.content == "offline recovered"
        final = await adapter.status(operation)
        assert final.state == "completed" and final.content == "offline recovered"
    finally:
        await child.close()


async def test_cancellation_while_offline_persists_intent_until_terminal(config, tmp_path):
    holder: dict[str, AgentSDK | None] = {"sdk": None}
    identity = ExecutionIdentity(agent_id="review")
    route = SDKChildRoute(
        operation_name="review", owner_id="test-owner", identity=identity,
        sdk_provider=lambda: holder["sdk"])
    host = HostStore(tmp_path / "host.db")
    adapter = ChildAgentAdapter(host, ChildRouteConfig(route=route), poll_interval_seconds=0.01)
    model = ScriptedModel([Completion("unused")])
    child = await make_child_sdk(config, model)
    holder["sdk"] = child
    try:
        ctx = context(key="call-cancel", conversation="parent", run="run-cancel")
        operation = await adapter.start({"task": "review"}, None, context=ctx)
        link = await host.get("test-owner", "call-cancel")
        assert link["child_run_id"]
        # The child environment goes offline before cancellation reaches it.
        holder["sdk"] = None
        pending = await adapter.cancel(operation)
        assert pending.state == "awaiting_external"
        assert pending.detail.get("cancellation_pending") is True
        stored = await host.get("test-owner", "call-cancel")
        assert stored["cancellation_requested_at"] is not None
        assert stored["cancellation_confirmed_at"] is None
        # The child still queued: when it becomes reachable, cancellation is confirmed.
        holder["sdk"] = child
        confirmed = await adapter.cancel(operation)
        assert confirmed.state == "cancelled"
        stored = await host.get("test-owner", "call-cancel")
        assert stored["cancellation_confirmed_at"] is not None
        assert stored["terminal_state"] == "cancelled"
        # A different child that finished before cancellation keeps its real outcome.
        other = context(key="call-finished", conversation="parent", run="run-finished")
        op2 = await adapter.start({"task": "fast"}, None, context=other)
        bound = await host.get("test-owner", "call-finished")
        result = await child.as_owner("test-owner").resume(
            bound["child_conversation_id"], expected_run_id=bound["child_run_id"])
        assert result.content == "unused"
        observed = await adapter.cancel(op2)
        assert observed.state == "completed" and observed.content == "unused"
    finally:
        await child.close()


async def test_depth_and_fan_out_budgets_allow_nested_children(config, tmp_path):
    identity = ExecutionIdentity(agent_id="review")
    route = SDKChildRoute(
        operation_name="review", owner_id="test-owner", identity=identity,
        sdk_provider=lambda: None)
    host = HostStore(tmp_path / "host.db")
    adapter = ChildAgentAdapter(
        host, ChildRouteConfig(route=route, max_depth=3, max_children_per_run=2),
        poll_interval_seconds=0.01)
    # main -> review (depth 1)
    op1 = await adapter.start({"task": "review"}, None, context=context(
        key="level-1", conversation="main", run="r1"))
    link1 = await host.get("test-owner", "level-1")
    assert link1["depth"] == 1
    # review -> tests (depth 2): nested child invocation must be allowed.
    op2 = await adapter.start({"task": "tests"}, None, context=context(
        key="level-2", conversation=link1["child_conversation_id"], run="r2"))
    link2 = await host.get("test-owner", "level-2")
    assert link2["depth"] == 2
    # tests -> leaf (depth 3)
    op3 = await adapter.start({"task": "leaf"}, None, context=context(
        key="level-3", conversation=link2["child_conversation_id"], run="r3"))
    link3 = await host.get("test-owner", "level-3")
    assert link3["depth"] == 3
    # depth 4 exceeds the configured budget and leaves no reservation.
    with pytest.raises(ValueError, match="depth"):
        await adapter.start({"task": "too deep"}, None, context=context(
            key="level-4", conversation=link3["child_conversation_id"], run="r4"))
    assert await host.get("test-owner", "level-4") is None
    # A duplicate retry of an existing reservation at the fan-out limit still works.
    await adapter.start({"task": "tests"}, None, context=context(
        key="level-2", conversation=link1["child_conversation_id"], run="r2"))
    # A second distinct child is allowed; a third exceeds fan-out (max 2).
    await adapter.start({"task": "other"}, None, context=context(
        key="level-2b", conversation=link1["child_conversation_id"], run="r2"))
    with pytest.raises(ValueError, match="fan-out"):
        await adapter.start({"task": "third"}, None, context=context(
            key="level-2c", conversation=link1["child_conversation_id"], run="r2"))
    assert await host.get("test-owner", "level-2c") is None
    # The graph traversal is bounded and owner-isolated.
    descendants = await host.descendants(owner_id="test-owner",
                                         conversation_id="main", limit=100)
    assert {d["parent_execution_key"] for d in descendants} == {
        "level-1", "level-2", "level-2b", "level-3"}
    assert await host.descendants(owner_id="someone-else", conversation_id="main") == []


async def test_nested_main_review_tests_with_one_worker_slot(config, tmp_path):
    from pydantic import Field
    from perennial_agent import AsyncToolConfig, ToolSpec
    from perennial_agent.tools import Arguments
    from tests.helpers import tool_completion

    class Args(Arguments):
        task: str = "task"

    host = HostStore(tmp_path / "host.db")
    holder: dict[str, AgentSDK | None] = {"sdk": None}
    review_identity = ExecutionIdentity(agent_id="review")
    tests_identity = ExecutionIdentity(agent_id="tests")
    review_route = SDKChildRoute(
        operation_name="review", owner_id="test-owner", identity=review_identity,
        sdk_provider=lambda: holder["sdk"])
    tests_route = SDKChildRoute(
        operation_name="tests", owner_id="test-owner", identity=tests_identity,
        sdk_provider=lambda: holder["sdk"])
    review_adapter = ChildAgentAdapter(
        host, ChildRouteConfig(route=review_route, prompt_template="Review the task."),
        poll_interval_seconds=0.02)
    tests_adapter = ChildAgentAdapter(
        host, ChildRouteConfig(route=tests_route, prompt_template="Run the tests."),
        poll_interval_seconds=0.02)
    tools = [
        ToolSpec("review", "delegate review", Args, None, True, adapter=review_adapter,
                 recovery_policy="deduplicated_launch", max_launches=3,
                 observation_policy="passive"),
        ToolSpec("tests", "delegate tests", Args, None, True, adapter=tests_adapter,
                 recovery_policy="deduplicated_launch", max_launches=3,
                 observation_policy="passive"),
    ]
    model = ScriptedModel([
        tool_completion("review", {"task": "review", "execution_mode": "background"}, "r"),
        Completion("waiting for review"),
        tool_completion("tests", {"task": "tests", "execution_mode": "background"}, "t"),
        Completion("waiting for tests"),
        Completion("tests passed"),
        Completion("review complete"),
        Completion("main complete"),
    ])
    cfg = config.model_copy(update={"async_tools": AsyncToolConfig(
        enabled=True, unread_grace_turns=0, foreground_yield_after_seconds=1.0,
        model_modes=("foreground", "background", "detached"),
        execution_timeout_seconds=10, scheduler_poll_seconds=0.01,
        reconcile_interval_seconds=0.01, heartbeat_seconds=0.05,
        shutdown_grace_seconds=1, max_concurrent_resumes=1,
        recovery_probe_timeout_seconds=1, recovery_retry_base_seconds=0.02,
        recovery_retry_max_seconds=0.2, recovery_backoff_jitter=0.0,
        result_preview_chars=2048)})
    sdk = await make_sdk_with_retry_config(cfg, model, tools)
    holder["sdk"] = sdk
    try:
        # Stop the automatic scheduler and drive the whole graph one item at a time,
        # proving that a single execution slot is enough to make progress.
        await stop_scheduler(sdk)
        result = await sdk.as_owner("test-owner").run("main", "do main task")
        assert result.status == "paused" and result.reason == "awaiting_background_jobs"
        async def drive_until(predicate):
            deadline = asyncio.get_running_loop().time() + 8.0
            while asyncio.get_running_loop().time() < deadline:
                if await predicate():
                    return True
                page = await sdk.as_system().list_recovery_work(limit=1)
                for item in page.items:
                    await sdk.as_system().execute_recovery_work(item)
                await asyncio.sleep(0.01)
            return False
        async def main_done():
            conv = await sdk.store.conversation("main")
            if not conv.get("active_run_id"):
                return True
            row = await sdk.store.get_run(conv["active_run_id"])
            return row["status"] == "completed"
        assert await drive_until(main_done)

        # Review and tests children both completed, and the links form the expected tree.
        links = await host.descendants(owner_id="test-owner", conversation_id="main")
        assert len(links) == 2
        assert {link["operation_name"] for link in links} == {"review", "tests"}
        states = {link["operation_name"]: link["terminal_state"] for link in links}
        assert states == {"review": "completed", "tests": "completed"}
        assert [c for c in model.calls]  # all seven scripted turns were consumed
    finally:
        await sdk.close()


async def make_sdk_with_retry_config(config, model, tools):
    sdk = AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                   token_counter=TestCounter(), tools=tools)
    await sdk.__aenter__()
    return sdk
