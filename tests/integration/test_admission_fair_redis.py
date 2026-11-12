"""Owner fairness through the real Redis admission gate."""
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

pytestmark = pytest.mark.integration


async def test_ten_queued_requests_do_not_push_a_new_owner_to_last_place():
    pytest.importorskip("essential_rate_limiter")
    url = os.getenv("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL is required")
    endpoint = EndpointConfig(rpm=120)
    namespace = "continuum-fair-" + uuid4().hex
    gate = RedisAdmissionGate(
        AdmissionConfig(redis_url=SecretStr(url), namespace=namespace), [endpoint])
    key = queue_key_for(endpoint)
    client = gate._limiter._backend._client
    order: list[str] = []

    async def enqueue(tenant: str, job_id: str):
        lease = await gate.acquire(
            AdmissionRequest(key, 10, False, job_id, tenant=tenant),
            lambda estimate: None)
        order.append(tenant)
        await lease.complete(AdmissionOutcome("success"))
        return lease

    try:
        base = await gate.acquire(AdmissionRequest(key, 10, False, "base", tenant="bootstrap"),
                                  lambda estimate: None)
        await base.complete(AdmissionOutcome("success"))
        tasks = []
        for index in range(10):
            tasks.append(asyncio.create_task(enqueue("owner-a", f"a{index}")))
            await asyncio.sleep(0.01)
        tasks.append(asyncio.create_task(enqueue("owner-b", "b")))
        await asyncio.gather(*[asyncio.wait_for(task, 30) for task in tasks])
        assert order[0] == "owner-a"
        assert order[1] == "owner-b"
    finally:
        keys = [item async for item in client.scan_iter(match=namespace + ":*")]
        if keys:
            await client.delete(*keys)
        await gate.aclose()
