from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import TypeVar

from .errors import ConversationBusy, LeaseLost
from .store import Store
from .types import Lease

T = TypeVar("T")


async def run_leased(
    store: Store,
    resource: str,
    ttl: float,
    operation: Callable[[Lease], Awaitable[T]],
    *,
    wait_seconds: float = 0,
) -> T:
    """Run one operation with a renewable DB lease; stop work immediately on lease loss.

    SQL writes also check fencing tokens. External callbacks receive idempotency keys,
    since no lease can make an arbitrary remote side effect exactly-once.
    """
    deadline = asyncio.get_running_loop().time() + wait_seconds
    lease = await store.acquire(resource, ttl)
    while lease is None and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(min(0.1, max(0, deadline - asyncio.get_running_loop().time())))
        lease = await store.acquire(resource, ttl)
    if lease is None:
        raise ConversationBusy("Resource is owned by another live operation")

    async def keepalive() -> None:
        while True:
            await asyncio.sleep(ttl / 3)
            try:
                if not await store.renew(lease):
                    raise LeaseLost("Lease renewal was rejected")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                raise LeaseLost("Lease renewal failed; stopping the operation") from exc

    work = asyncio.create_task(operation(lease), name="continuum-operation")
    heartbeat = asyncio.create_task(keepalive(), name="continuum-lease-heartbeat")
    try:
        done, _ = await asyncio.wait({work, heartbeat}, return_when=asyncio.FIRST_COMPLETED)
        if heartbeat in done:
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
            return await heartbeat  # raises LeaseLost
        return await work
    finally:
        work.cancel()
        heartbeat.cancel()
        await asyncio.gather(work, heartbeat, return_exceptions=True)
        try:
            await asyncio.shield(store.release(lease))
        except Exception:
            # Expiry still permits takeover if the database is unavailable at shutdown.
            pass
