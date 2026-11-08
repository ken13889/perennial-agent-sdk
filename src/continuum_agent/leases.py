from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from .async_utils import bounded
from .errors import ConversationBusy, LeaseLost
from .store import Store
from .types import Lease

# Every cleanup wait is bounded. Detaching an operation is not proof that it stopped,
# but it must never prevent the caller from learning that ownership was lost.
_DRAIN_SECONDS = 1.0


async def _drain(*futures: asyncio.Future[Any], seconds: float = _DRAIN_SECONDS) -> None:
    pending = [future for future in futures if not future.done()]
    if not pending:
        return
    try:
        await bounded(asyncio.gather(*pending, return_exceptions=True), seconds)
    except TimeoutError:
        # Cancellation-resistant work is retained by `bounded`; it is not confirmed
        # terminated, and the ownership failure is still reported promptly.
        pass


async def run_leased[T](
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
        loop = asyncio.get_running_loop()
        authority_until = loop.time() + ttl
        while True:
            await asyncio.sleep(min(ttl / 3, max(0.0, authority_until - loop.time())))
            remaining = authority_until - loop.time()
            if remaining <= 0:
                raise LeaseLost("Lease renewal authority expired")
            sent_at = loop.time()
            try:
                if not await bounded(store.renew(lease), remaining):
                    raise LeaseLost("Lease renewal was rejected")
                # The grant begins at the database, not when a delayed reply arrives.
                authority_until = sent_at + ttl
                if loop.time() >= authority_until:
                    raise LeaseLost("Lease renewal response arrived after authority expired")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                raise LeaseLost("Lease renewal failed; stopping the operation") from exc

    work = asyncio.ensure_future(operation(lease))
    heartbeat = asyncio.create_task(keepalive(), name="continuum-lease-heartbeat")
    try:
        done, _ = await asyncio.wait({work, heartbeat}, return_when=asyncio.FIRST_COMPLETED)
        if heartbeat in done:
            work.cancel()
            # Bounded: a cancellation-resistant operation must not hide the ownership
            # failure from the caller.
            await _drain(work)
            await heartbeat  # raises LeaseLost
            raise LeaseLost("Heartbeat ended unexpectedly")
        return await work
    finally:
        work.cancel()
        heartbeat.cancel()
        await _drain(work, heartbeat)
        try:
            await bounded(asyncio.shield(store.release(lease)), _DRAIN_SECONDS)
        except Exception:
            # Expiry still permits takeover if the database is unavailable at shutdown.
            pass
