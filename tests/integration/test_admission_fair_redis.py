"""Owner fairness through the real Redis admission gate."""
import asyncio
import os
from uuid import uuid4

import pytest
from pydantic import SecretStr

from perennial_agent import (
    AdmissionConfig,
    AdmissionOutcome,
    AdmissionRequest,
    EndpointConfig,
    RedisAdmissionGate,
)
from perennial_agent.admission import queue_key_for
from tests.integration.guards import require_env, require_module

pytestmark = pytest.mark.integration


def _require_redis_adapter() -> None:
    require_module("essential_rate_limiter")
    require_env("TEST_REDIS_URL")


async def test_ten_queued_requests_do_not_push_a_new_owner_to_last_place():
    _require_redis_adapter()
    url = os.getenv("TEST_REDIS_URL")
    assert url is not None
    endpoint = EndpointConfig(rpm=120)
    namespace = "perennial-fair-" + uuid4().hex
    gate = RedisAdmissionGate(
        AdmissionConfig(redis_url=SecretStr(url), namespace=namespace), [endpoint])
    key = queue_key_for(endpoint)
    client = gate._limiter._backend._client
    order: list[str] = []

    async def enqueue(tenant: str, job_id: str) -> asyncio.Task[None]:
        """Start an acquire and return once Redis has queued it for a wait.

        Waiting for the callback is what makes enqueue order deterministic; a sleep
        would race a slower Redis round trip and reorder the queue.
        """
        waiting = asyncio.Event()

        def on_wait(_estimate) -> None:
            waiting.set()

        async def run() -> None:
            lease = await gate.acquire(
                AdmissionRequest(key, 10, False, job_id, tenant=tenant), on_wait)
            order.append(tenant)
            await lease.complete(AdmissionOutcome("success"))

        task = asyncio.create_task(run())
        await asyncio.wait_for(waiting.wait(), 5)
        return task

    try:
        # A held lease forces every later request to wait, which fires on_wait.
        base = await gate.acquire(AdmissionRequest(key, 10, False, "base", tenant="bootstrap"),
                                  lambda estimate: None)
        tasks = [await enqueue("owner-a", f"a{index}") for index in range(10)]
        tasks.append(await enqueue("owner-b", "b"))
        await base.complete(AdmissionOutcome("success"))
        await asyncio.gather(*[asyncio.wait_for(task, 30) for task in tasks])
        assert order[0] == "owner-a"
        assert order[1] == "owner-b"
    finally:
        keys = [item async for item in client.scan_iter(match=namespace + ":*")]
        if keys:
            await client.delete(*keys)
        await gate.aclose()
