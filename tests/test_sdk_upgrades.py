"""Regression cases from the harness's parallel-isolation and SDK upgrade review."""
from __future__ import annotations

import asyncio
import copy
import threading
import time

import pytest
from pydantic import BaseModel
from sqlalchemy import select

from continuum_agent import (
    ALL_PARTITIONS,
    Completion,
    ConfigurationError,
    EventCursorExpired,
    ExecutionIdentity,
    FileRef,
    PendingRun,
    ProtocolError,
    QueuedRequestReceipt,
    RemoteOperation,
    RequestQueueFull,
    SkillSpec,
    ToolContext,
    ToolPending,
    ToolSpec,
)
from continuum_agent import schema as s
from continuum_agent.types import AdapterStatus
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import PendingExecutor, make_sdk


class Empty(BaseModel):
    pass


def role(config, prompt):
    return config.model_copy(update={"agent": config.agent.model_copy(update={"system_prompt": prompt})})


async def test_nested_schema_snapshots_do_not_cross_instances_or_registrations(config):
    arguments = {"type": "object", "properties": {"x": {"type": "string"}}}
    spec = ToolSpec("custom", "private A", arguments, lambda a, c: "ok")
    async with make_sdk(config, ScriptedModel([]), partition="a", tools=[spec]) as a, \
            make_sdk(config, ScriptedModel([]), partition="b") as b:
        original = b.tool_schemas
        snapshot = a.tool_schemas
        snapshot[0]["function"]["description"] = "PRIVATE_A_SCHEMA"
        arguments["properties"]["x"]["type"] = "number"
        assert b.tool_schemas == original
        assert "PRIVATE_A_SCHEMA" not in str(a.tool_schemas)
        assert a.tool_schemas[-1]["function"]["parameters"]["properties"]["x"]["type"] == "string"


async def test_concurrent_registered_contexts_and_model_requests_never_exchange_private_content(config):
    captured = []
    contexts = []
    class Model:
        async def complete(self, messages, **kwargs):
            captured.append(copy.deepcopy(messages))
            if any(m["role"] == "tool" for m in messages):
                return Completion("finished")
            return tool_completion("who", {}, "same-call-id")
    async def handler(arguments, controller, context):
        assert isinstance(context, ToolContext)
        assert controller.idempotency_key == context.idempotency_key
        contexts.append(context)
        await asyncio.sleep(0)
        return "PRIVATE_" + context.agent_id
    async with make_sdk(config, Model(), tools=[ToolSpec("who", "identity", Empty, handler, pass_context=True)]) as sdk:
        results = await asyncio.gather(*[sdk.as_owner("owner").run(name, "PRIVATE_" + name,
            identity=ExecutionIdentity(agent_id=name), correlation_id="corr-" + name) for name in ["A", "B"]])
        assert all(r.status == "completed" for r in results)
        assert {c.agent_id for c in contexts} == {"A", "B"}
        assert all(c.conversation_id == c.agent_id and c.correlation_id == "corr-" + c.agent_id for c in contexts)
        for messages in captured:
            body = str(messages)
            assert not ("PRIVATE_A" in body and "PRIVATE_B" in body)


async def test_sync_context_handler_stays_off_event_loop_and_arity_is_explicit(config):
    loop_thread = threading.get_ident()
    threads = []
    def handler(arguments, controller, context):
        threads.append(threading.get_ident())
        time.sleep(0.04)
        return context.agent_id
    async with make_sdk(config, ScriptedModel([tool_completion("sync", {}), Completion("ok")]),
            tools=[ToolSpec("sync", "sync", Empty, handler, pass_context=True)]) as sdk:
        await sdk.as_owner("owner").run("c", "go", identity=ExecutionIdentity(agent_id="A"))
    assert threads and threads[0] != loop_thread
    with pytest.raises(ValueError, match="must accept"):
        ToolSpec("bad", "bad", Empty, lambda a, c: "x", pass_context=True)
    seen = []
    async def captured_default(arguments, controller, definition="CAPTURED_DEFINITION"):
        seen.append(definition)
        return "ok"
    async with make_sdk(config, ScriptedModel([tool_completion("plain", {}), Completion("ok")]), partition="other",
            tools=[ToolSpec("plain", "plain", Empty, captured_default)]) as sdk:
        await sdk.as_owner("owner").run("other", "go")
    assert seen == ["CAPTURED_DEFINITION"]


async def test_tool_and_skill_adapters_get_context_and_keep_underlying_ownership(config):
    class Adapter:
        name = "contextual"
        def __init__(self):
            self.contexts, self.closed = [], 0
        async def start(self, arguments, controller, *, context):
            self.contexts.append(context)
            return RemoteOperation(context.idempotency_key)
        async def status(self, operation):
            return AdapterStatus("completed", "ok")
        async def close(self):
            self.closed += 1
    adapter = Adapter()
    async with make_sdk(config, ScriptedModel([tool_completion("remote", {}),
            tool_completion("execute_skill", {"skill": "skill", "arguments": {}}), Completion("done")]),
            tools=[ToolSpec("remote", "remote", Empty, None, adapter=adapter, own_adapter=True)],
            skills=[SkillSpec("skill", adapter=adapter, own_adapter=True)]) as sdk:
        await sdk.as_owner("owner").run("c", "go", identity=ExecutionIdentity(agent_id="A"))
    assert len(adapter.contexts) == 2 and all(c.agent_id == "A" for c in adapter.contexts)
    assert adapter.closed == 1


async def test_partitions_refuse_cross_role_access_and_registry_conflicts(config):
    async with make_sdk(role(config, "PRIVATE_A"), ScriptedModel([]), partition="a") as a, \
            make_sdk(role(config, "PRIVATE_B"), ScriptedModel([]), partition="b", default_tools=frozenset()) as b:
        await a.as_owner("owner").create_conversation("a", identity=ExecutionIdentity(agent_id="agent-a"))
        await a.as_owner("owner").enqueue("a", "a turn")
        assert not await b.as_system().list_runnable()
        with pytest.raises(ConfigurationError):
            await b.as_owner("owner").resume("a")
        assert not b.tool_schemas
        assert "run_command" not in b._system_prompt()
        assert "execute_skill" not in b._system_prompt()
        runnable = await a.as_system().list_runnable()
        assert runnable[0].partition == "a" and runnable[0].agent_id == "agent-a"
        with pytest.raises(ConfigurationError, match="different profile"):
            async with make_sdk(role(config, "different"), ScriptedModel([]), partition="a"):
                pass


async def test_ingress_queues_during_live_generation_and_promotes_once(config):
    started, release = asyncio.Event(), asyncio.Event()
    class BlockingModel:
        async def complete(self, messages, **kwargs):
            if messages[-1]["content"] == "first":
                started.set()
                await release.wait()
            return Completion("done")
    config = config.model_copy(update={"agent": config.agent.model_copy(update={"max_queued_requests": 1})})
    async with make_sdk(config, BlockingModel()) as sdk:
        scope = sdk.as_owner("owner")
        task = asyncio.create_task(scope.run("c", "first", request_id="first"))
        await asyncio.wait_for(started.wait(), 5)
        try:
            receipt = await asyncio.wait_for(scope.enqueue("c", "second", request_id="second", when_busy="queue"), 5)
            assert isinstance(receipt, QueuedRequestReceipt) and receipt.position == 1
            duplicate = await scope.enqueue("c", "second", request_id="second", when_busy="queue")
            assert duplicate.status == "duplicate"
            with pytest.raises(RequestQueueFull):
                await scope.enqueue("c", "third", when_busy="queue")
            with pytest.raises(ProtocolError):
                await scope.enqueue("c", "changed", request_id="second", when_busy="queue")
        finally:
            release.set()
        old = await task
        new = await scope.get_queued_request("c", "second")
        assert old.run_id != new["run_id"] and new["state"] == "promoted"
        assert (await scope.status("c"))["active_run_id"] == new["run_id"]
        assert (await scope.resume("c")).status == "completed"
        replay = await scope.enqueue("c", "second", request_id="second", when_busy="queue")
        assert replay.run_id == new["run_id"]


async def test_cancel_promotes_fifo_and_queue_cancellation_never_cancels_promoted_run(config):
    executor = PendingExecutor()
    async with make_sdk(config, ScriptedModel([tool_completion("run_command", {"command": "wait"}), Completion("next")]),
            run_command=executor) as sdk:
        scope = sdk.as_owner("owner")
        assert (await scope.run("c", "first")).status == "waiting_tool"
        for n in [2, 3, 4]:
            await scope.enqueue("c", str(n), request_id=str(n), when_busy="queue")
        assert (await scope.cancel_queued_request("c", "3")).status == "cancelled"
        await scope.cancel("c")
        assert (await scope.get_queued_request("c", "2"))["state"] == "promoted"
        assert (await scope.cancel_queued_request("c", "2")).status == "already_promoted"
        assert (await scope.resume("c")).status == "completed"
        assert (await scope.get_queued_request("c", "4"))["state"] == "promoted"


async def test_atomic_fork_identity_and_idle_partition_reassignment(config):
    async with make_sdk(config, ScriptedModel([Completion("base")]), partition="a", profile_revision="A@1") as a, \
            make_sdk(role(config, "role B"), ScriptedModel([Completion("moved")]), partition="b", profile_revision="B@2") as b:
        scope = a.as_owner("owner")
        await scope.run("parent", "go", identity=ExecutionIdentity(agent_id="parent"))
        await scope.fork_conversation("parent", "fork", identity=ExecutionIdentity(agent_id="child"))
        assert (await scope.status("fork"))["identity"]["agent_id"] == "child"
        await b.as_system().reconfigure_partition("fork", expected_partition="a", expected_fingerprint=a.profile_fingerprint)
        with pytest.raises(ConfigurationError):
            await scope.resume("fork")
        assert (await b.as_owner("owner").run("fork", "new")).status == "completed"
        assert (await b.as_owner("owner").status("fork"))["identity"]["agent_profile_revision"] == "B@2"


async def test_feed_survives_deletion_filters_progress_and_epoch_rotation(config):
    async with make_sdk(config, ScriptedModel([Completion("done")]), partition="a") as sdk:
        await sdk.as_owner("owner").run("c", "private body")
        empty = await sdk.as_system().read_all_events(kinds=["never.matches"], limit=1)
        assert empty.events == [] and empty.next_cursor
        with pytest.raises(ValueError, match="scope"):
            await sdk.as_system().read_all_events(after=empty.next_cursor)
        before = await sdk.as_system().read_all_events(partition=ALL_PARTITIONS)
        await sdk.as_owner("owner").delete_conversation("c")
        after = await sdk.as_system().read_all_events(partition=ALL_PARTITIONS)
        assert {e.uid for e in before.events} <= {e.uid for e in after.events}
        assert "private body" not in str([e.envelope() for e in after.events])
        await sdk.store.feed.rotate_epoch()
        with pytest.raises(EventCursorExpired):
            await sdk.as_system().read_all_events(after=after.next_cursor, partition=ALL_PARTITIONS)


async def test_reserved_queued_files_are_invisible_to_active_turn_and_protected(config, tmp_path):
    config = config.model_copy(update={"attachments": config.attachments.model_copy(update={"directory": str(tmp_path / "files")})})
    async with make_sdk(config, ScriptedModel([tool_completion("run_command", {"command": "wait"})]),
                        run_command=PendingExecutor()) as sdk:
        scope = sdk.as_owner("owner")
        await scope.run("c", "first")
        file = await scope.upload_file(b"PRIVATE_FUTURE_TURN", media_type="text/plain", filename="future.txt")
        await scope.enqueue("c", "future", request_id="future", attachments=[FileRef(file["id"])], when_busy="queue")
        messages = await sdk.store.read_messages("c")
        assert not any(file["id"] in m.attachments for m in messages)
        await sdk.store.delete_file_rows([file["id"]])
        assert await scope.get_file(file["id"])
        with pytest.raises(PendingRun):
            await scope.delete_conversation("c")
        await scope.cancel_queued_request("c", "future")
        assert await sdk.store.call(lambda conn: conn.scalar(select(s.run_request_files.c.file_id))) is None


async def test_pinned_control_retry_cannot_cancel_or_suspend_a_promoted_turn(config):
    async with make_sdk(config, ScriptedModel([tool_completion("run_command", {"command": "wait"})]),
                        run_command=PendingExecutor()) as sdk:
        scope = sdk.as_owner("owner")
        old = await scope.run("c", "first")
        await scope.enqueue("c", "next", request_id="next", when_busy="queue")
        await scope.cancel("c", run_id=old.run_id)
        promoted = (await scope.get_queued_request("c", "next"))["run_id"]
        assert (await scope.cancel("c", run_id=old.run_id)).state == "cancelled"
        assert (await scope.suspend("c", run_id=old.run_id)).state == "cancelled"
        status = await scope.status("c")
        assert status["active_run_id"] == promoted and status["run_state"] == "queued"


async def test_pending_lookup_literal_metadata_and_pagination_on_sqlite(config):
    async def pending(arguments, controller, context):
        return ToolPending("same-external", metadata={'odd."key': "value", "typed": 1 if context.agent_id == "numeric" else "1"})
    async with make_sdk(config, ScriptedModel([tool_completion("pending", {}) for _ in range(3)]),
            tools=[ToolSpec("pending", "pending", Empty, pending, pass_context=True)]) as sdk:
        scope = sdk.as_owner("owner")
        for cid in ["one", "two", "numeric"]:
            await scope.run(cid, "go", identity=ExecutionIdentity(agent_id=cid))
        first = await scope.page_pending_tools(external_job_id="same-external", metadata_equals={"typed": "1"}, limit=1)
        second = await scope.page_pending_tools(external_job_id="same-external", metadata_equals={"typed": "1"}, after=first.next_cursor, limit=1)
        assert len(first.records) == len(second.records) == 1
        assert first.records[0].execution_key != second.records[0].execution_key
        assert len(await scope.list_pending_tools(metadata_equals={'odd."key': "value"})) == 3
        with pytest.raises(ValueError, match="scope"):
            await scope.page_pending_tools(after=first.next_cursor, metadata_equals={"typed": "different"})
        assert await sdk.as_owner("other-owner").list_pending_tools(external_job_id="same-external") == []


async def test_feed_survives_actual_event_archival(config, tmp_path):
    from sqlalchemy import func
    archive = config.archive.model_copy(update={"directory": str(tmp_path / "archive"), "cold_after_days": 0})
    config = config.model_copy(update={"archive": archive})
    async with make_sdk(config, ScriptedModel([Completion("done")])) as sdk:
        await sdk.as_owner("owner").run("c", "go")
        before = await sdk.as_system().read_all_events()
        assert await sdk.archive.archive("c", "events")
        original_ids = {e.uid for e in before.events}
        hot = await sdk.store.call(lambda conn: conn.scalar(select(func.count()).select_from(s.events).where(s.events.c.uid.in_(original_ids))))
        assert hot == 0
        after = await sdk.as_system().read_all_events()
        assert original_ids <= {e.uid for e in after.events}


async def test_wrong_role_cannot_claim_recovery_and_restarted_context_keeps_identity(config):
    from tests.test_async_jobs import async_config
    config = async_config(config)
    seen = []
    async def contextual(arguments, controller, context):
        seen.append(context)
        return "recovered"
    spec = ToolSpec("contextual", "contextual", Empty, contextual, background_supported=True, pass_context=True)
    async with make_sdk(config, ScriptedModel([]), partition="a", tools=[spec]) as first:
        first._scheduler.cancel()
        await asyncio.gather(first._scheduler, return_exceptions=True)
        first._scheduler = None
        await first.as_owner("owner").create_conversation("c", identity=ExecutionIdentity(agent_id="agent-a", sandbox_id="sandbox-a"))
        lease = await first.store.acquire("run:c", 30)
        run = await first.store.start_run(lease, "c", "go", "request", correlation_id="correlation-a")
        await first.store.record_completion(lease, "c", run["id"], tool_completion("contextual", {}))
        tool = (await first.store.pending_tools(run["id"]))[0]
        await first.store.mark_tool_running(lease, tool["key"])
        target = first._static_target("contextual", spec)
        job = await first.store.register_execution(lease, "c", run_id=run["id"], execution_key=tool["key"],
            tool_name="contextual", arguments={}, requested_mode="foreground", backend=target.backend,
            handler_version="1", identity_hash=target.identity_hash, timeout_seconds=10)
        await first.store.release(lease)
        async with make_sdk(role(config, "different role"), ScriptedModel([]), partition="b", default_tools=frozenset()) as wrong:
            assert await wrong.store.expired_jobs(limit=1) == []
            await wrong.supervisor.reconcile_expired()
            unchanged = await first.store.get_job("c", job["id"])
            assert unchanged["state"] == "queued" and unchanged["error_type"] is None
    async with make_sdk(config, ScriptedModel([Completion("done")]), partition="a", tools=[spec]) as recovered:
        result = await recovered.as_owner("owner").resume("c")
        assert result.status == "completed"
        assert len(seen) == 1 and seen[0].agent_id == "agent-a"
        assert seen[0].sandbox_id == "sandbox-a" and seen[0].correlation_id == "correlation-a"


async def test_null_partition_is_not_a_wildcard_and_operator_cannot_execute(config):
    async with make_sdk(config, ScriptedModel([])) as null, \
            make_sdk(role(config, "named"), ScriptedModel([]), partition="named") as named:
        await named.as_owner("owner").enqueue("named", "go")
        assert await null.as_system().list_runnable() == []
        with pytest.raises(ConfigurationError):
            await null.as_owner("owner").submit_signal("named", __import__("continuum_agent").ExternalSignal(
                event_id="e", event_type="test.signal", source="host"))
    async with make_sdk(config, ScriptedModel([]), operator_only=True) as operator:
        with pytest.raises(ConfigurationError, match="Operator"):
            await operator.as_owner("owner").enqueue("new", "go")
        assert operator._scheduler is None and not operator.memory._workers


async def test_public_configuration_and_registry_cannot_be_hot_swapped(config):
    arguments = {"type": "object", "properties": {"x": {"type": "string"}}}
    spec = ToolSpec("custom", "custom", arguments, lambda a, c: "ok")
    async with make_sdk(config, ScriptedModel([]), tools=[spec]) as sdk:
        fingerprint = sdk.profile_fingerprint
        sdk.tool_specs[0].arguments["properties"]["x"]["type"] = "number"
        sdk.config.model.extra_body["private"] = "PRIVATE_CONFIG_MUTATION"
        assert sdk._tool_index["custom"].arguments["properties"]["x"]["type"] == "string"
        assert "private" not in sdk.config.model.extra_body and sdk.profile_fingerprint == fingerprint
        for name, value in [("operator_only", True), ("partition", "other"), ("callbacks", {}), ("config", config)]:
            with pytest.raises(AttributeError):
                setattr(sdk, name, value)


async def test_request_hash_cannot_confuse_text_with_attachments_and_queue_cursor_is_validated(config):
    from continuum_agent import cursors
    from continuum_agent.requests import input_hash

    digest = "a" * 64
    with pytest.raises(ValueError, match="NUL"):
        input_hash("text\0" + digest, [{"sha256": "b" * 64}])
    assert input_hash("text", [{"sha256": digest}, {"sha256": "b" * 64}])
    async with make_sdk(config, ScriptedModel([])) as sdk:
        scope = sdk.as_owner("owner")
        await scope.create_conversation("c")
        for key in [[], [0, 1], [True], [-1]]:
            with pytest.raises(ValueError, match="queue cursor"):
                await scope.list_queued_requests("c", after=cursors.encode("queue:c", key))
