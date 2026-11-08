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
# Releasing the lease is a single-row update, so it gets a wider bound than draining: a
# busy engine (SQLite write-lock contention, a pooled PostgreSQL writer) can easily take
# longer than a second, and an abandoned release keeps the resource reserved for the
# whole TTL. That made a host's next resume fail with ConversationBusy even though the
# previous owner had finished.
_RELEASE_SECONDS = 5.0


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


async def _release(store: Store, lease: Lease, seconds: float = _RELEASE_SECONDS) -> None:
    """Release a lease even while the caller is being cancelled.

    `bounded()` cancels its inner task when the *outer* wait is cancelled, and shutdown
    cancels a scheduler task more than once. That turned a release into an abandoned
    operation, leaving the resource reserved for the whole TTL, so the next owner got
    `ConversationBusy` for work that had already finished. The release therefore runs in
    its own task, which callers never cancel, and this wait retries across cancellation
    for a bounded period. Leaking ownership is worse than a slightly longer shutdown.
    """
    task = asyncio.ensure_future(store.release(lease))
    task.add_done_callback(lambda future: future.cancelled() or future.exception())
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    while not task.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError:
            # Retry: the release task itself is untouched by this cancellation.
            continue


async def _acquire(store: Store, resource: str, ttl: float, wait_seconds: float) -> Lease:
    """Acquire a lease, and release it if a late grant arrives after cancellation.

    The database write cannot be cancelled, so a shutdown during acquisition can still
    install a lease whose owner has already been cancelled and will never release it.
    That leak kept the resource reserved for the full TTL: the next owner saw
    `ConversationBusy` for work that had already finished.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_seconds
    while True:
        task = asyncio.ensure_future(store.acquire(resource, ttl))
        try:
            # `shield` keeps the acquisition alive across cancellation; only a cancelled
            # *caller* leaves a grant unobserved, and that is the case handled below.
            lease = await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(_release_unobserved_grant(store))
            raise
        if lease is not None:
            return lease
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise ConversationBusy("Resource is owned by another live operation")
        await asyncio.sleep(min(0.1, remaining))


def _release_unobserved_grant(store: Store) -> Callable[[asyncio.Future[Any]], None]:
    """Done-callback factory: release a grant delivered after the caller gave up."""
    def callback(future: asyncio.Future[Any]) -> None:
        if future.cancelled() or future.exception() is not None:
            return
        granted = future.result()
        if granted is None:
            return
        # A grant that this coroutine never received must not stay reserved.
        asyncio.get_running_loop().create_task(
            _release(store, granted), name="continuum-lease-late-release")
    return callback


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
    lease = await _acquire(store, resource, ttl, wait_seconds)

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
        await _release(store, lease)
