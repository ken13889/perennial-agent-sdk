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
