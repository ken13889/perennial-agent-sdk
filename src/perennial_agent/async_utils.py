"""Bound waiting without trusting a callback to cooperate with cancellation."""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable

_abandoned: set[asyncio.Future[object]] = set()


class WaitBudgetExceeded(TimeoutError):
    """The wrapper's wait expired, as distinct from a TimeoutError in user code."""


async def bounded[T](awaitable: Awaitable[T], seconds: float) -> T:
    task = asyncio.ensure_future(awaitable)
    try:
        done, _ = await asyncio.wait({task}, timeout=max(0.0, seconds))
    except BaseException:
        task.cancel()
        _retain(task)
        raise
    if not done:
        task.cancel()
        _retain(task)
        raise WaitBudgetExceeded("Operation exceeded its wait budget")
    return task.result()


def _retain(task: asyncio.Future) -> None:
    _abandoned.add(task)

    def finished(future: asyncio.Future) -> None:
        _abandoned.discard(future)
        if not future.cancelled():
            future.exception()

    task.add_done_callback(finished)
