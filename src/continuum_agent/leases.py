"""Renewable database leases with bounded, cancellation-honest cleanup.

Two properties are in tension here and both are required:

* **Ownership must be handed back.** An unreleased lease keeps the resource reserved for
  its whole TTL, so the next owner gets `ConversationBusy` for work that already
  finished. A database write cannot be cancelled, so cleanup may have to outlive the
  caller's cancellation.
* **Cancellation must not be swallowed.** A caller that was cancelled (or timed out) must
  observe that, not a fabricated success. Suppressing `CancelledError` to finish cleanup
  is a deferral, never an erasure.

Every cleanup step therefore runs in its own task, is waited for on a bounded deadline,
and remembers any cancellation delivered while it ran so the caller can re-raise it once
the cleanup has finished.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from . import telemetry
from .async_utils import bounded
from .errors import ConversationBusy, LeaseLost
from .json_logging import safe_error_metadata
from .store import Store
from .types import Lease

logger = logging.getLogger("continuum_agent")

# Every drain is bounded. Detaching an operation is not proof that it stopped, but it
# must never prevent the caller from learning that ownership was lost.
_DRAIN_SECONDS = 1.0
# Releasing the lease is a single-row update, so it gets a wider bound than draining: a
# busy engine (SQLite write-lock contention, a pooled PostgreSQL writer) can easily take
# longer than a second, and an abandoned release keeps the resource reserved for the whole
# TTL. That made a host's next resume fail with ConversationBusy even though the previous
# owner had finished.
_RELEASE_SECONDS = 5.0
# Worst case `run_leased` spends handing ownership back after failure or cancellation:
# drain the children, then perform the release write. Exported so a caller that must wait
# for those tasks (SDK.close) can size its own budget from this number instead of
# guessing a second, shorter one and abandoning the release mid-write.
CLEANUP_SECONDS = _DRAIN_SECONDS + _RELEASE_SECONDS


def _consume(future: asyncio.Future[Any]) -> None:
    """Retrieve a finished task's outcome so it cannot warn as unretrieved."""
    if not future.cancelled():
        future.exception()


def _log_failure(operation: str) -> Callable[[asyncio.Future[Any]], None]:
    """Done-callback factory: report a cleanup failure without replacing its cause."""
    def callback(future: asyncio.Future[Any]) -> None:
        if future.cancelled():
            return
        exc = future.exception()
        if exc is not None:
            # Metadata only: an ORM exception can embed SQL parameters or row content.
            logger.warning("lease_cleanup_failed",
                           extra={"operation": operation, "error_type": type(exc).__name__})
    return callback


async def _await_deferring(task: asyncio.Future[Any], *, seconds: float,
                           operation: str) -> asyncio.CancelledError | None:
    """Wait up to ``seconds`` for ``task``, remembering cancellation instead of raising.

    Returns the `CancelledError` delivered while waiting (if any) so the caller can
    finish its cleanup and then re-raise it. ``task`` itself is never cancelled: a
    database write is not interruptible, and abandoning it is what leaks ownership.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + seconds
    deferred: asyncio.CancelledError | None = None
    while not task.done():
        remaining = deadline - loop.time()
        if remaining <= 0:
            logger.warning("lease_cleanup_incomplete",
                           extra={"operation": operation, "error_type": "CleanupTimeout"})
            break
        try:
            await asyncio.wait({task}, timeout=remaining)
        except asyncio.CancelledError as exc:
            deferred = exc
    return deferred


async def _run_cleanup(factory: Callable[[], Awaitable[None]], *, seconds: float,
                       operation: str) -> None:
    """Perform one cleanup step, then re-raise any cancellation it deferred.

    A failing step is logged rather than raised: the caller is already unwinding, and a
    cleanup problem must not replace the error that caused the unwinding. The lease's TTL
    still permits takeover if the release write itself failed.
    """
    task = asyncio.ensure_future(factory())
    task.add_done_callback(_log_failure(operation))
    deferred = await _await_deferring(task, seconds=seconds, operation=operation)
    if deferred is not None:
        raise deferred


async def _release(store: Store, lease: Lease, seconds: float = _RELEASE_SECONDS) -> None:
    """Hand ownership back, deferring (never swallowing) cancellation."""
    await _run_cleanup(lambda: store.release(lease), seconds=seconds,
                       operation="lease_release")


async def _acquire(store: Store, resource: str, ttl: float, wait_seconds: float) -> Lease:
    """Acquire a lease, settling any grant that lands after the caller was cancelled."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait_seconds
    while True:
        task = asyncio.ensure_future(store.acquire(resource, ttl))
        try:
            # `shield` keeps the acquisition alive across cancellation; only a cancelled
            # *caller* leaves a grant unobserved, and that is settled below.
            lease = await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            try:
                await _settle_late_grant(store, task)
            except (Exception, asyncio.CancelledError):
                # Cleanup trouble must not replace the caller's own cancellation.
                logger.warning("lease_acquire_settle_failed",
                               extra={"operation": "lease_acquire",
                                      "error_type": "SettleFailed"})
            raise exc
        if lease is not None:
            return lease
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise ConversationBusy("Resource is owned by another live operation")
        await asyncio.sleep(min(0.1, remaining))


async def _settle_late_grant(store: Store, task: asyncio.Future[Any], *,
                             seconds: float = _RELEASE_SECONDS) -> None:
    """Settle a shielded acquisition that was abandoned by a cancelled caller.

    Done inline rather than in a fire-and-forget callback: such a task races
    `SDK.close()`, and if disposal wins the release write fails and the lease stays
    reserved for its whole TTL. The total bound is ``seconds`` for the acquisition plus
    ``_RELEASE_SECONDS`` for the release, and any cancellation is deferred to the end.
    """
    loop = asyncio.get_running_loop()
    deferred = await _await_deferring(task, seconds=seconds, operation="lease_acquire")
    if not task.done():
        # Nothing can be observed within the bound, so hand the eventual grant to a
        # callback; it releases rather than retains a lease nobody will use.
        task.add_done_callback(_release_unobserved_grant(store, loop))
        if deferred is not None:
            raise deferred
        return
    if task.cancelled() or task.exception() is not None:
        failure = None if task.cancelled() else task.exception()
        if failure is not None:
            # The caller only sees its own cancellation, so this is the sole signal that
            # the acquisition itself failed (a database error, for example).
            logger.warning("lease_acquire_abandoned_failed",
                           extra=safe_error_metadata(failure, operation="lease_acquire"))
        if deferred is not None:
            raise deferred
        return
    granted = task.result()
    if granted is not None:
        try:
            await _release(store, granted)
        except asyncio.CancelledError as exc:
            if deferred is None:
                deferred = exc
    if deferred is not None:
        raise deferred


def _release_unobserved_grant(store: Store,
                              loop: asyncio.AbstractEventLoop) -> Callable[[asyncio.Future[Any]], None]:
    """Done-callback factory: release a grant that arrived after its caller gave up.

    The loop is captured rather than looked up here: a done callback can run during loop
    teardown, where `get_running_loop()` raises and the release would be lost (along with
    a spurious "exception in callback" traceback).
    """
    def callback(future: asyncio.Future[Any]) -> None:
        if future.cancelled() or future.exception() is not None:
            return
        granted = future.result()
        if granted is None:
            return
        if loop.is_closed():
            logger.warning("lease_release_unobserved",
                           extra={"operation": "lease_release",
                                  "error_type": "EventLoopClosed"})
            return
        late = loop.create_task(_release(store, granted), name="continuum-lease-late-release")
        late.add_done_callback(_consume)
    return callback


async def _drain(*futures: asyncio.Future[Any], seconds: float = _DRAIN_SECONDS) -> None:
    """Bounded, best-effort wait for detached tasks.

    A `CancelledError` delivered here is deliberately allowed to escape: the caller is
    responsible for recording it and re-raising it after the release write has run.
    """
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

    Cancellation and timeout are deferred across the bounded cleanup and then re-raised,
    so a caller never sees a successful return for work it cancelled.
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
    except LeaseLost:
        telemetry.count("lease_losses")
        raise
    finally:
        work.cancel()
        heartbeat.cancel()
        # Ownership is handed back before the caller learns the outcome, and a deferred
        # cancellation is re-raised afterwards instead of being dropped. The two steps
        # capture independently so neither can mask the other.
        deferred: asyncio.CancelledError | None = None
        try:
            await _drain(work, heartbeat)
        except asyncio.CancelledError as exc:
            deferred = exc
        try:
            await _release(store, lease)
        except asyncio.CancelledError as exc:
            if deferred is None:
                deferred = exc
        if deferred is not None:
            raise deferred
