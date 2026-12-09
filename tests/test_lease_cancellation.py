"""Cancellation semantics of `run_leased` cleanup.

A lease release is the one piece of cleanup that cannot be abandoned: an unreleased
lease keeps the resource reserved for its whole TTL, so the next owner gets
`ConversationBusy` for work that already finished. Deferring the cancellation is
therefore correct — swallowing it is not. These tests pin both halves: cleanup always
happens, and the caller still observes its own cancellation (or the timeout that
produced it).
"""
from __future__ import annotations

import asyncio

import pytest

from perennial_agent.leases import run_leased
from perennial_agent.store import Store
from perennial_agent.types import Lease
from tests.helpers import ScriptedModel, tool_completion
from tests.test_async_jobs import sdk_for


class BlockingStore:
    """Minimal lease store whose release can be held open by the test."""

    def __init__(self) -> None:
        self.release_started = asyncio.Event()
        self.allow_release = asyncio.Event()
        self.release_finished = asyncio.Event()
        self.release_calls = 0
        self.renew_calls = 0
        self.released: list[Lease] = []

    async def acquire(self, resource: str, ttl: float) -> Lease:
        return Lease(resource, "owner", 1, ttl)

    async def renew(self, lease: Lease) -> bool:
        self.renew_calls += 1
        return True

    async def release(self, lease: Lease) -> None:
        self.release_calls += 1
        self.released.append(lease)
        self.release_started.set()
        await self.allow_release.wait()
        self.release_finished.set()


async def _completed(lease: Lease) -> str:
    return "COMPLETED"


async def test_cancellation_during_release_still_propagates():
    """The caller must not be told a cancelled run succeeded."""
    store = BlockingStore()
    task = asyncio.ensure_future(run_leased(store, "resource", 30, _completed))
    await asyncio.wait_for(store.release_started.wait(), 5)

    task.cancel()
    # Give the cancellation a chance to be delivered while release is still blocked.
    for _ in range(20):
        await asyncio.sleep(0.01)
    assert not task.done(), "cancellation must not abandon an in-flight release"

    store.allow_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled(), "the caller's own cancellation must be observable"
    assert store.release_finished.is_set(), "the lease must still be released"


async def test_repeated_cancellation_still_releases_exactly_once():
    """Shutdown cancels more than once; every delivery is deferred, none is lost."""
    store = BlockingStore()
    task = asyncio.ensure_future(run_leased(store, "resource", 30, _completed))
    await asyncio.wait_for(store.release_started.wait(), 5)

    for _ in range(3):
        task.cancel()
        await asyncio.sleep(0.02)
    assert not task.done(), "repeated cancellation must not abandon the release"

    store.allow_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()
    assert store.release_calls == 1
    assert store.release_finished.is_set()


async def test_timeout_while_releasing_arrives_as_timeout():
    """A timeout that fires during cleanup must surface as a timeout, not as success."""
    store = BlockingStore()
    task = asyncio.ensure_future(run_leased(store, "resource", 30, _completed))
    await asyncio.wait_for(store.release_started.wait(), 5)

    async def unblock() -> None:
        await asyncio.sleep(0.1)
        store.allow_release.set()

    unblocking = asyncio.ensure_future(unblock())
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(task, 0.05)
    await unblocking
    assert store.release_finished.is_set()


async def test_cancellation_still_propagates_when_release_fails():
    """A failing release must not mask the cancellation either."""

    class FailingStore(BlockingStore):
        async def release(self, lease: Lease) -> None:
            self.release_calls += 1
            self.release_started.set()
            await self.allow_release.wait()
            raise RuntimeError("database unavailable during release")

    store = FailingStore()
    task = asyncio.ensure_future(run_leased(store, "resource", 30, _completed))
    await asyncio.wait_for(store.release_started.wait(), 5)

    task.cancel()
    await asyncio.sleep(0.02)
    store.allow_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert task.cancelled()


async def test_uncancelled_run_returns_its_result_and_releases(store):
    """The deferral must not turn an ordinary completion into a cancellation."""
    async def work(lease: Lease) -> str:
        return "done"

    assert await run_leased(store, "resource", 30, work) == "done"
    assert (await store.lease_status("resource"))["live"] is False
    assert await store.acquire("resource", 10) is not None


async def test_timeout_of_a_hanging_operation_releases_the_lease(store):
    """Cancelling a stuck operation must leave the resource free for its successor."""
    blocked = asyncio.Event()

    async def work(lease: Lease) -> str:
        await blocked.wait()
        return "never"

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(run_leased(store, "resource", 30, work), 0.15)
    assert (await store.lease_status("resource"))["live"] is False
    successor = await store.acquire("resource", 10)
    assert successor is not None


async def test_release_failure_is_logged_and_does_not_replace_the_operation_error(caplog):
    """The original failure must survive a failing release, and the release must be seen."""

    class FailingStore(BlockingStore):
        async def release(self, lease: Lease) -> None:
            self.release_calls += 1
            self.release_started.set()
            raise RuntimeError("PRIVATE_SQL_PARAMETER")

    async def boom(lease: Lease) -> str:
        raise ValueError("operation failed first")

    store = FailingStore()
    with caplog.at_level("WARNING", logger="perennial_agent"):
        with pytest.raises(ValueError, match="operation failed first"):
            await run_leased(store, "resource", 30, boom)
    assert store.release_calls == 1
    records = [r for r in caplog.records if r.getMessage() == "lease_cleanup_failed"]
    assert records, "a failed release must be observable, not silent"
    assert getattr(records[0], "operation", None) == "lease_release"
    assert getattr(records[0], "error_type", None) == "RuntimeError"
    # Metadata only: the driver's message may contain SQL parameters or row content.
    assert "PRIVATE_SQL_PARAMETER" not in caplog.text


async def test_cancelled_acquisition_releases_the_late_grant():
    """A grant installed after the caller was cancelled must not stay reserved."""

    class SlowAcquireStore(BlockingStore):
        def __init__(self) -> None:
            super().__init__()
            self.acquire_entered = asyncio.Event()

        async def acquire(self, resource: str, ttl: float) -> Lease:
            # The native grant lands only after the caller's cancellation was delivered.
            self.acquire_entered.set()
            await self.allow_release.wait()
            return Lease(resource, "late-owner", 7, ttl)

    store = SlowAcquireStore()
    task = asyncio.ensure_future(run_leased(store, "resource", 30, _completed))
    await asyncio.wait_for(store.acquire_entered.wait(), 5)

    task.cancel()
    await asyncio.sleep(0.02)
    store.allow_release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [lease.fence for lease in store.released] == [7], (
        "the abandoned grant must be released, not leaked")


async def test_close_returns_the_conversation_lease_of_a_cancelled_run(config):
    """`close()` must not dispose the store while a task is still releasing ownership.

    This is the invariant behind the shutdown drain budget: an abandoned release leaves
    the conversation reserved for its whole TTL, so the next owner's host call fails with
    `ConversationBusy` for work that had already finished.
    """
    started = asyncio.Event()
    blocked = asyncio.Event()

    async def handler(arguments, context):
        started.set()
        await blocked.wait()
        return "never"

    sdk = sdk_for(config, ScriptedModel([tool_completion("run_command", {"command": "x"})]),
                  run_command=handler)
    await sdk.__aenter__()
    try:
        run = asyncio.ensure_future(sdk.as_owner("test-owner").run("c", "task"))
        await asyncio.wait_for(started.wait(), 5)
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run
        await sdk.close()
        # A successor must be able to take the conversation without waiting out the TTL.
        # The successor is a *new* store: the closed instance refuses further work.
        successor_store = Store(config.database)
        try:
            successor = await successor_store.acquire("run:c", 30)
            assert successor is not None, (
                "close() returned while the cancelled run still owned the conversation")
            await successor_store.release(successor)
        finally:
            await successor_store.close()
    finally:
        blocked.set()
        await sdk.close()
