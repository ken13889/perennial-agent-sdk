"""Regression tests for the consolidated execution and observability policies.

These pin the failure modes from the 2026-11-08 structure audit: a default callback
that resists cancellation, an embedding call that outlives its timeout, and warnings
that discard their correlation fields.
"""
from __future__ import annotations

import asyncio
import io
import json
import logging
import time

import pytest

from perennial_agent import (
    AgentConfig,
    AsyncToolConfig,
    Completion,
    DatabaseConfig,
    EmbeddingConfig,
    MemoryConfig,
    SDKConfig,
)
from perennial_agent import schema as s_store
from perennial_agent.errors import ProtocolError, RecoveryRequired
from perennial_agent.json_logging import JsonEventFormatter, safe_error_metadata
from perennial_agent.memory import Memory
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, tool_completion
from tests.test_async_jobs import sdk_for


def foreground_config(tmp_path, *, tool_timeout: float) -> SDKConfig:
    return SDKConfig(
        database=DatabaseConfig(url="sqlite:///" + str(tmp_path / "policy.db"),
                                auto_migrate=True),
        embedding=EmbeddingConfig(dimensions=4),
        memory=MemoryConfig(embedding_workers=0, chunk_chars=400, overlap_chars=40,
                            retry_base_seconds=0),
        agent=AgentConfig(context_window=32768, max_output_tokens=1000,
                          summary_output_tokens=2000, safety_tokens=100,
                          tool_timeout_seconds=tool_timeout),
        async_tools=AsyncToolConfig(enabled=False),
    )


async def test_default_callback_cannot_outlive_its_timeout(tmp_path):
    release = asyncio.Event()
    cancelled = asyncio.Event()
    completed = []

    async def stubborn(arguments, context):
        try:
            await release.wait()
        except asyncio.CancelledError:
            # Deliberately suppress cancellation: the SDK must still bound its own wait.
            cancelled.set()
            await release.wait()
            completed.append("late success")
            return "late success"

    # Long enough for the callback to start on a loaded machine: one that has not started
    # has nothing to cancel.
    config = foreground_config(tmp_path, tool_timeout=0.5)
    model = ScriptedModel([tool_completion("run_command", {"command": "long"})])
    async with sdk_for(config, model, run_command=stubborn) as sdk:
        # `wait_for` bounds the whole test; the assertion is that the run finishes on its
        # own rather than waiting for the callback. The bound must exceed the bounded
        # settlement grace, not the 0.5 s execution budget.
        with pytest.raises(RecoveryRequired):
            await asyncio.wait_for(sdk.as_owner("test-owner").run("c", "task"), 20.0)
        jobs, _ = await sdk.store.list_jobs("c", view="all")
        assert jobs[0]["state"] == "uncertain"
        assert jobs[0]["result"] != "late success"
        # Cancellation reaches the callback, but that is the event loop's scheduling and
        # not something the caller's return ordering proves.
        await asyncio.wait_for(_wait_flag(cancelled), 5.0)
    release.set()
    await asyncio.wait_for(_wait_until(lambda: completed == ["late success"]), 5.0)


async def _wait_flag(event: asyncio.Event) -> None:
    await event.wait()


async def _wait_until(predicate) -> None:
    # 1000 * 10 ms is a 10 s wall-clock budget, matching `wait_for` in the caller. A
    # fixed iteration count would be a weaker guarantee than a duration, so the budget is
    # the count times the sleep and is deliberately generous for a loaded machine.
    for _ in range(1000):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition was not reached")


async def test_query_embedding_timeout_reaches_bm25_degradation():
    release = asyncio.Event()

    class StubbornEmbedder(FakeEmbedder):
        async def embed(self, texts):
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return [[1.0, 0.0, 0.0, 0.0]]

    config = SDKConfig(
        embedding=EmbeddingConfig(dimensions=4),
        memory=MemoryConfig(query_embedding_timeout=0.05, embedding_workers=0),
    )
    store = _MemoryStore()
    memory = Memory(store, FakeIndex(), StubbornEmbedder(), config.memory,
                    config.embedding, _Events(), 30)

    async def ready(_conversation_id):
        return 1

    store.ready_dense_count = ready  # type: ignore[method-assign]
    started = time.monotonic()
    result = await asyncio.wait_for(memory.search("c", "query", mode="semantic"), 2.0)
    assert time.monotonic() - started < 1.5
    assert result["mode"] == "bm25"
    assert result["degraded_reason"] == "query_embedding_timeout"
    release.set()
    await asyncio.sleep(0)


class _MemoryStore:
    """Only the operations exercised by ``Memory.search``."""

    async def ready_dense_count(self, conversation_id: str) -> int:
        return 0


class _Events:
    async def emit(self, *args, **kwargs):
        return None


async def test_rendered_warning_keeps_correlation_fields():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonEventFormatter())
    logger = logging.getLogger("perennial_agent.policy-test")
    logger.handlers = [handler]
    logger.propagate = False
    try:
        logger.warning("job_authority_revoked", extra={
            "job_execution_key": "job-123", "reason": "lease_rejected",
            "stage": "supervisor"})
        payload = json.loads(stream.getvalue())
    finally:
        logger.handlers = []
    assert payload["job_execution_key"] == "job-123"
    assert payload["reason"] == "lease_rejected"
    assert payload["stage"] == "supervisor"


def test_safe_error_metadata_never_includes_exception_text():
    exc = ValueError("PRIVATE_TRANSCRIPT_MARKER")
    metadata = safe_error_metadata(exc, operation="test")
    assert "PRIVATE_TRANSCRIPT_MARKER" not in json.dumps(metadata)


# -- foreground execution keeps the same durable guarantees ------------------- #
async def test_foreground_run_cannot_finish_before_settlement(tmp_path):
    """An unresolved terminal write must pause the run, never fabricate a reply."""
    config = foreground_config(tmp_path, tool_timeout=5)

    async def handler(arguments, context):
        return "produced output"

    model = ScriptedModel([tool_completion("run_command", {"command": "x"}),
                           Completion("should not be reached")])
    async with sdk_for(config, model, run_command=handler) as sdk:
        original = sdk.store.settle_job

        async def unresolved(*args, **kwargs):
            return None

        sdk.store.settle_job = unresolved  # type: ignore[method-assign]
        try:
            with pytest.raises(RecoveryRequired):
                await asyncio.wait_for(sdk.as_owner("test-owner").run("c", "task"), 3.0)
        finally:
            sdk.store.settle_job = original  # type: ignore[method-assign]
        # The pending journal survives, which is what recovery needs.
        run = await sdk.store.get_run((await sdk.store.conversation("c"))["active_run_id"])
        pending = await sdk.store.pending_tools(run["id"])
        assert len(pending) == 1
        assert pending[0]["status"] == "running"
        assert (await sdk.as_owner("test-owner").status("c"))["status"] == "needs_recovery"


async def test_recovery_never_returns_a_background_handle_without_background_mode(tmp_path):
    """A non-terminal, non-visible job is not a valid foreground reply."""
    from perennial_agent.execution import ExecutionTarget
    from tests.test_structure_hardening import register_job

    config = foreground_config(tmp_path, tool_timeout=5)
    model = ScriptedModel([])
    async with sdk_for(config, model) as sdk:
        lease, run, execution, job = await register_job(sdk.store)
        await sdk.store.mark_tool_running(lease, execution["key"])
        await sdk.store.release(lease)
        target = ExecutionTarget("job", None, None, backend="tool",
                                 background_supported=False)
        with pytest.raises(RecoveryRequired):
            await sdk._resolve_from_job(
                await sdk.store.acquire("run:c", 30), "c", run["id"], execution, job)
        assert target.background_supported is False
        assert (await sdk.store.pending_tools(run["id"]))[0]["status"] == "running"


async def test_host_resolution_updates_job_and_journal_together(tmp_path):
    """resolve_tool must leave one consistent outcome, not a completed run beside a
    still-uncertain job carrying its old failure."""
    config = foreground_config(tmp_path, tool_timeout=30)

    async def unknown(arguments, context):
        raise RuntimeError("response lost after the effect")

    model = ScriptedModel([tool_completion("run_command", {"command": "effect"}),
                           Completion("resolved")])
    async with sdk_for(config, model, run_command=unknown) as sdk:
        with pytest.raises(RecoveryRequired) as error:
            await sdk.as_owner("test-owner").run("c", "task")
        jobs, _ = await sdk.store.list_jobs("c", view="all")
        assert jobs[0]["state"] == "uncertain"
        await sdk.as_owner("test-owner").resolve_tool("c", error.value.execution_key, "host-confirmed result")
        job = await sdk.store.get_job("c", jobs[0]["id"])
        assert job["state"] == "completed"
        assert job["result"] == "host-confirmed result"
        assert job["side_effects_certain"] is True
        assert job["transcript_message_id"] is not None
        tool = await sdk.store.tool_execution(error.value.execution_key)
        assert tool["status"] == "completed"
        assert (await sdk.as_owner("test-owner").resume("c")).content == "resolved"


async def test_foreground_execution_does_not_exhaust_retained_capacity(tmp_path):
    """Foreground jobs must be archived and purged even with background disabled."""
    config = foreground_config(tmp_path, tool_timeout=5).model_copy(update={
        "async_tools": AsyncToolConfig(
            enabled=False, max_retained_jobs_per_conversation=1,
            retrieved_retention_seconds=0, archived_retention_seconds=0,
            cleanup_batch_size=50, scheduler_poll_seconds=0.05,
        )})

    async def handler(arguments, context):
        return "ok " + arguments["command"]

    model = ScriptedModel([
        tool_completion("run_command", {"command": "one"}, "c1"), Completion("first done"),
        tool_completion("run_command", {"command": "two"}, "c2"), Completion("second done"),
    ])
    async with sdk_for(config, model, run_command=handler) as sdk:
        first = await sdk.as_owner("test-owner").run("c", "task one")
        assert first.status == "completed"

        # Hold the maintenance lock across the second call. The scheduler publishes on its
        # own interval, so this contention is the normal case, not a contrived one: a
        # retry that skipped the cycle because the lock was busy would leave the capacity
        # refusal standing and the second call would be refused for no real reason.
        holding = asyncio.Event()
        release = asyncio.Event()

        async def occupy() -> None:
            async with sdk.supervisor._maintenance_lock:
                holding.set()
                await release.wait()

        holder = asyncio.create_task(occupy())
        await asyncio.wait_for(holding.wait(), 5)
        second_call = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task two"))
        await asyncio.sleep(0.05)
        assert not second_call.done(), (
            "the admission retry must wait for the in-flight cycle, not skip it")
        release.set()
        second = await asyncio.wait_for(second_call, 15)
        await holder
        assert second.status == "completed"
        replies = [m.content for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert replies == ["ok one", "ok two"]
        assert not any("Capacity:" in text for text in replies)


async def test_resolution_of_an_already_answered_tool_anchors_the_new_outcome(tmp_path):
    """A foreground failure in async mode already committed an `uncertain` reply.

    Resolving it must append the confirmed outcome and anchor *that* revision; reusing
    the old message left `archive_revision` naming a revision the transcript never held.
    """
    config = foreground_config(tmp_path, tool_timeout=30).model_copy(update={
        "async_tools": AsyncToolConfig(
            enabled=True, foreground_yield_after_seconds=5, execution_timeout_seconds=30,
            heartbeat_seconds=0.05, scheduler_poll_seconds=0.01, unread_grace_turns=0,
            wait_default_seconds=1, wait_max_seconds=2, shutdown_grace_seconds=1,
        )})

    async def failing(arguments, context):
        raise RuntimeError("response lost after the effect")

    model = ScriptedModel([tool_completion("run_command", {"command": "effect"}),
                           Completion("draft")])
    async with sdk_for(config, model, run_command=failing) as sdk:
        sdk._scheduler.cancel()
        await asyncio.gather(sdk._scheduler, return_exceptions=True)
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.status == "paused" and result.reason == "awaiting_reconciliation"
        jobs, _ = await sdk.store.list_jobs("c", view="all")
        job = jobs[0]
        assert job["state"] == "uncertain"
        execution_key = job["execution_key"]
        # The old uncertainty reply is already the journal's answer.
        tool = await sdk.store.tool_execution(execution_key)
        assert tool["status"] == "completed"
        old_reply_id = tool["result_message_id"]

        await sdk.as_owner("test-owner").resolve_tool("c", execution_key, "HOST_CONFIRMED_RESULT")

        resolved = await sdk.store.get_job("c", job["id"])
        assert resolved["state"] == "completed"
        assert resolved["result"] == "HOST_CONFIRMED_RESULT"
        assert resolved["transcript_message_id"] != old_reply_id
        assert resolved["archive_revision"] == resolved["result_revision"]
        messages = await sdk.store.read_messages("c")
        anchored = [m for m in messages if m.id == resolved["transcript_message_id"]]
        assert len(anchored) == 1
        # The confirmed outcome is carried by its own record, and that record is model
        # visible: a hidden copy could never be rendered or acknowledged.
        assert "HOST_CONFIRMED_RESULT" in anchored[0].content
        assert anchored[0].raw.get("context_hidden") is not True
        assert anchored[0].raw.get("revision") == resolved["result_revision"]
        spans = anchored[0].raw.get("result_spans") or []
        assert len(spans) == 1, "the confirmed revision must be acknowledged by coverage"
        assert spans[0]["job_id"] == resolved["id"]
        assert spans[0]["revision"] == resolved["result_revision"]
        assert spans[0]["end"] == len("HOST_CONFIRMED_RESULT")
        # The original reply stays immutable and untouched.
        original = [m for m in messages if m.id == old_reply_id][0]
        assert "HOST_CONFIRMED_RESULT" not in original.content
        # Repeating the same authoritative outcome is idempotent, not a second record.
        await sdk.as_owner("test-owner").resolve_tool("c", execution_key, "HOST_CONFIRMED_RESULT")
        assert len([m for m in await sdk.store.read_messages("c")
                    if "HOST_CONFIRMED_RESULT" in m.content]) == 1


async def test_resolution_cannot_overtake_a_live_owner_or_late_settlement(tmp_path):
    """A still-running job must reject resolution while the owner is live, and fence it
    once the claim has expired so a late settlement cannot overwrite the host answer."""
    config = foreground_config(tmp_path, tool_timeout=30)

    async def unknown(arguments, context):
        raise RuntimeError("response lost after the effect")

    model = ScriptedModel([tool_completion("run_command", {"command": "effect"})])
    async with sdk_for(config, model, run_command=unknown) as sdk:
        original = sdk.store.settle_job

        async def unresolved(*args, **kwargs):
            # Delayed settlement: the terminal write never lands, so the job stays running.
            return None

        sdk.store.settle_job = unresolved  # type: ignore[method-assign]
        try:
            with pytest.raises(RecoveryRequired) as error:
                await sdk.as_owner("test-owner").run("c", "task")
        finally:
            sdk.store.settle_job = original  # type: ignore[method-assign]

        jobs, _ = await sdk.store.list_jobs("c", view="all")
        job_id = jobs[0]["id"]
        running = await sdk.store.get_job("c", job_id)
        assert running["state"] == "running"
        old_owner, old_generation = running["owner"], int(running["claim_generation"])
        assert old_owner is not None

        # The claim is still live: resolution would race with the owner's own write.
        with pytest.raises(ProtocolError, match="ownership is still active"):
            await sdk.as_owner("test-owner").resolve_tool("c", error.value.execution_key, "HOST_RESULT")
        assert (await sdk.store.get_job("c", job_id))["state"] == "running"

        # The owner's claim has expired. Resolution fences it and lands the answer.
        await sdk.store.call(lambda conn: conn.execute(
            s_store.async_jobs.update().where(s_store.async_jobs.c.id == job_id)
            .values(lease_until=0)))
        await sdk.as_owner("test-owner").resolve_tool("c", error.value.execution_key, "HOST_RESULT")
        resolved = await sdk.store.get_job("c", job_id)
        assert resolved["state"] == "completed"
        assert resolved["result"] == "HOST_RESULT"
        assert int(resolved["claim_generation"]) == old_generation + 1

        # A late settlement from the previous owner cannot overwrite the host answer.
        settled_revision = int(resolved["result_revision"])
        late = await original(job_id, old_owner, old_generation,
                              state="completed", content="BACKEND_RESULT",
                              is_error=False)
        assert late is None or late["result"] == "HOST_RESULT"
        after = await sdk.store.get_job("c", job_id)
        assert after["state"] == "completed"
        assert after["result"] == "HOST_RESULT"
        assert int(after["result_revision"]) == settled_revision
        tool = await sdk.store.tool_execution(error.value.execution_key)
        reply = [m for m in await sdk.store.read_messages("c")
                 if m.id == tool["result_message_id"]][0]
        assert reply.content == "HOST_RESULT"


# -- resolution → resume → retention ------------------------------------------ #
def _retaining_config(tmp_path) -> SDKConfig:
    """Foreground-only, zero retention windows, so archival/purge is observable."""
    config = foreground_config(tmp_path, tool_timeout=30)
    return config.model_copy(update={"async_tools": AsyncToolConfig(
        enabled=False, retrieved_retention_seconds=0, archived_retention_seconds=0,
        max_retained_jobs_per_conversation=1, cleanup_batch_size=50,
        scheduler_poll_seconds=0.05, outbox_publish_seconds=0.05)})


async def test_resolved_result_reaches_the_model_and_is_then_purged(tmp_path):
    """An already-answered foreground call must still surface the host's confirmation.

    The reconciliation record is model visible and carries result spans, so resuming
    acknowledges the confirmed revision instead of pausing again at `awaiting_result_read`
    with the result unseen, and the record can then be archived and purged.
    """
    config = _retaining_config(tmp_path).model_copy(update={"async_tools": AsyncToolConfig(
        enabled=True, foreground_yield_after_seconds=5, execution_timeout_seconds=30,
        heartbeat_seconds=0.05, scheduler_poll_seconds=0.01, unread_grace_turns=0,
        wait_default_seconds=1, wait_max_seconds=2, shutdown_grace_seconds=1,
        retrieved_retention_seconds=0, archived_retention_seconds=0,
        max_retained_jobs_per_conversation=1, cleanup_batch_size=50,
        outbox_publish_seconds=0.05)})

    async def failing(arguments, context):
        raise RuntimeError("response lost after the effect")

    model = ScriptedModel([tool_completion("run_command", {"command": "effect"}),
                           Completion("draft"), Completion("final answer")])
    async with sdk_for(config, model, run_command=failing) as sdk:
        sdk._scheduler.cancel()
        await asyncio.gather(sdk._scheduler, return_exceptions=True)
        sdk._scheduler = None
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.reason == "awaiting_reconciliation"
        jobs, _ = await sdk.store.list_jobs("c", view="all")
        job_id = jobs[0]["id"]
        await sdk.as_owner("test-owner").resolve_tool("c", jobs[0]["execution_key"], "CONFIRMED_PAYLOAD")

        resumed = await sdk.as_owner("test-owner").resume("c")
        assert resumed.status == "completed", (
            "the confirmed result must be readable, not a repeated unread pause")
        # The model was actually shown the confirmed outcome.
        rendered = json.dumps(model.calls[-1]["messages"], ensure_ascii=False)
        assert "CONFIRMED_PAYLOAD" in rendered
        job = await sdk.store.get_job("c", job_id)
        assert job["retrieved_at"] is not None, (
            "consumption of the confirmed revision must be acknowledged")
        # One maintenance cycle must publish the owed event and release the row.
        await sdk.supervisor.maintain()
        assert await sdk.store.retained_job_count("c") == 0
        assert (await sdk.store.get_job("c", job_id)) is None
        historical = await sdk.store.historical_job("c", job_id=job_id)
        assert historical is not None and historical["expired"] is True


async def test_pending_resolution_reply_is_acknowledged_and_purged(tmp_path):
    """A resolved still-pending call must be readable *and* acknowledged.

    The new reply has to carry result spans: without them the run completed but
    `retrieved_at` stayed unset, so the record could never be retained or purged.
    """
    config = _retaining_config(tmp_path)

    async def unknown(arguments, context):
        raise RuntimeError("response lost after the effect")

    model = ScriptedModel([tool_completion("run_command", {"command": "effect"}),
                           Completion("final answer")])
    async with sdk_for(config, model, run_command=unknown) as sdk:
        sdk._scheduler.cancel()
        await asyncio.gather(sdk._scheduler, return_exceptions=True)
        sdk._scheduler = None
        original = sdk.store.settle_job

        async def unresolved(*args, **kwargs):
            return None

        sdk.store.settle_job = unresolved  # type: ignore[method-assign]
        try:
            with pytest.raises(RecoveryRequired) as error:
                await sdk.as_owner("test-owner").run("c", "task")
        finally:
            sdk.store.settle_job = original  # type: ignore[method-assign]

        jobs, _ = await sdk.store.list_jobs("c", view="all")
        job_id = jobs[0]["id"]
        await sdk.store.call(lambda conn: conn.execute(
            s_store.async_jobs.update().where(s_store.async_jobs.c.id == job_id)
            .values(lease_until=0)))
        await sdk.as_owner("test-owner").resolve_tool("c", error.value.execution_key, "PENDING_CONFIRMED")

        resumed = await sdk.as_owner("test-owner").resume("c")
        assert resumed.status == "completed"
        rendered = json.dumps(model.calls[-1]["messages"], ensure_ascii=False)
        assert "PENDING_CONFIRMED" in rendered
        job = await sdk.store.get_job("c", job_id)
        assert job["retrieved_at"] is not None
        tool = await sdk.store.tool_execution(error.value.execution_key)
        spans = [m for m in await sdk.store.read_messages("c")
                 if m.id == tool["result_message_id"]][0].raw.get("result_spans")
        assert spans, "a resolved pending reply must carry result spans"
        await sdk.supervisor.maintain()
        assert await sdk.store.retained_job_count("c") == 0


async def test_retention_cannot_release_a_row_whose_event_is_still_owed(tmp_path):
    """Pin the publication/archival/purge ordering the scheduler must respect.

    Retention before publication archives the row and then refuses to purge it, which is
    exactly how foreground capacity recovery became timing dependent.
    """
    config = _retaining_config(tmp_path)

    async def handler(arguments, context):
        return "ok"

    model = ScriptedModel([tool_completion("run_command", {"command": "x"}),
                           Completion("done")])
    async with sdk_for(config, model, run_command=handler) as sdk:
        sdk._scheduler.cancel()
        await asyncio.gather(sdk._scheduler, return_exceptions=True)
        sdk._scheduler = None
        assert (await sdk.as_owner("test-owner").run("c", "task")).status == "completed"
        jobs, _ = await sdk.store.list_jobs("c", view="all")
        job_id = jobs[0]["id"]
        assert (await sdk.store.get_job("c", job_id))["retrieved_at"] is not None

        # Retention alone cannot release it: the completion event is still owed.
        await sdk.supervisor.run_retention()
        assert await sdk.store.retained_job_count("c") == 1

        # One serialized cycle publishes first, then archives and purges.
        await sdk.supervisor.maintain()
        assert await sdk.store.retained_job_count("c") == 0
        assert (await sdk.store.get_job("c", job_id)) is None
