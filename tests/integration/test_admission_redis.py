"""Optional adapter integration against real Redis, isolated by namespace."""
import asyncio
import os
from uuid import uuid4

import pytest
from pydantic import SecretStr

from continuum_agent import (
    AdmissionConfig,
    AdmissionOutcome,
    AdmissionRequest,
    EndpointConfig,
    RedisAdmissionGate,
)
from continuum_agent.admission import queue_key_for
from tests.integration.guards import require_env, require_module

pytestmark = pytest.mark.integration


def _require_redis_adapter() -> None:
    require_module("essential_rate_limiter")
    require_env("TEST_REDIS_URL")


async def test_redis_gate_callbacks_feedback_and_snapshots():
    _require_redis_adapter()
    url = os.getenv("TEST_REDIS_URL")
    assert url is not None
    endpoint = EndpointConfig(rpm=60)
    namespace = "continuum-adapter-" + uuid4().hex
    gate = RedisAdmissionGate(AdmissionConfig(redis_url=SecretStr(url), namespace=namespace), [endpoint])
    key = queue_key_for(endpoint)
    client = gate._limiter._backend._client
    try:
        first = await gate.acquire(AdmissionRequest(key, 10, False, "first"), lambda estimate: None)
        await first.complete(AdmissionOutcome("success", total_tokens=8, output_tokens=2))
        state_key = gate._limiter._backend._keys(key)[0]
        seconds, micros = await client.time()
        await client.hset(state_key, "request_next_free_ms", int(seconds) * 1000 + int(micros) // 1000 + 10_000)
        waiting, estimates = asyncio.Event(), []
        def update(estimate):
            estimates.append(estimate)
            waiting.set()
        task = asyncio.create_task(gate.acquire(AdmissionRequest(key, 10, False, "second"), update))
        await asyncio.wait_for(waiting.wait(), 5)
        await client.hset(state_key, "request_next_free_ms", 0)
        second = await asyncio.wait_for(task, 5)
        await second.complete(AdmissionOutcome("rate_limited", retry_after_seconds=2))
        snapshot = await gate.stats(key)
        assert snapshot.admitted_total == 2 and snapshot.running_count == 0
        assert estimates[0].queue_position == 1
        assert snapshot.backoff_seconds is not None and snapshot.backoff_seconds > 0
    finally:
        keys = [key async for key in client.scan_iter(match=namespace + ":*")]
        if keys:
            await client.delete(*keys)
        await gate.aclose()
