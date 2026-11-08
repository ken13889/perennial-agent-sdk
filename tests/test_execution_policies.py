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

from continuum_agent import (
    AgentConfig,
    AsyncToolConfig,
    Completion,
    DatabaseConfig,
    EmbeddingConfig,
    MemoryConfig,
    SDKConfig,
)
from continuum_agent.errors import RecoveryRequired
from continuum_agent.json_logging import JsonEventFormatter, safe_error_metadata
from continuum_agent.memory import Memory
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

    config = foreground_config(tmp_path, tool_timeout=0.05)
    model = ScriptedModel([tool_completion("run_command", {"command": "long"})])
    started = time.monotonic()
    async with sdk_for(config, model, run_command=stubborn) as sdk:
        # Keep an untouched tool budget on the scripted model: the callback is the work.
        with pytest.raises(RecoveryRequired):
            await asyncio.wait_for(sdk.run("c", "task"), 2.0)
        elapsed = time.monotonic() - started
        assert cancelled.is_set()
        assert elapsed < 1.5, "the SDK waited past its configured bound"
        jobs, _ = await sdk.store.list_jobs("c", view="all")
        assert jobs[0]["state"] == "uncertain"
        assert jobs[0]["result"] != "late success"
    release.set()
    await asyncio.sleep(0)
    assert completed == ["late success"], "the synthetic callback must be released"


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
    logger = logging.getLogger("continuum_agent.policy-test")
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
                await asyncio.wait_for(sdk.run("c", "task"), 3.0)
        finally:
            sdk.store.settle_job = original  # type: ignore[method-assign]
        # The pending journal survives, which is what recovery needs.
        run = await sdk.store.get_run((await sdk.store.conversation("c"))["active_run_id"])
        pending = await sdk.store.pending_tools(run["id"])
        assert len(pending) == 1
        assert pending[0]["status"] == "running"
        assert (await sdk.status("c"))["status"] == "needs_recovery"


async def test_recovery_never_returns_a_background_handle_without_background_mode(tmp_path):
    """A non-terminal, non-visible job is not a valid foreground reply."""
    from continuum_agent.execution import ExecutionTarget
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
            await sdk.run("c", "task")
        jobs, _ = await sdk.store.list_jobs("c", view="all")
        assert jobs[0]["state"] == "uncertain"
        await sdk.resolve_tool("c", error.value.execution_key, "host-confirmed result")
        job = await sdk.store.get_job("c", jobs[0]["id"])
        assert job["state"] == "completed"
        assert job["result"] == "host-confirmed result"
        assert job["side_effects_certain"] is True
        assert job["transcript_message_id"] is not None
        tool = await sdk.store.tool_execution(error.value.execution_key)
        assert tool["status"] == "completed"
        assert (await sdk.resume("c")).content == "resolved"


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
        first = await sdk.run("c", "task one")
        assert first.status == "completed"
        second = await sdk.run("c", "task two")
        assert second.status == "completed"
        replies = [m.content for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert replies == ["ok one", "ok two"]
        assert not any("Capacity:" in text for text in replies)
