from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterable

from .async_utils import WaitBudgetExceeded, bounded
from .store import Store
from .types import JSON, Event, EventCallback, Lease

logger = logging.getLogger("continuum_agent")


class EventBus:
    def __init__(self, store: Store, callback: EventCallback | None = None, callback_timeout: float = 2) -> None:
        self.store = store
        self.callback = callback
        self.callback_timeout = callback_timeout

    async def emit(self, conversation_id: str, kind: str, data: JSON | None = None, run_id: str | None = None,
                   *, lease: Lease | None = None, status: str | None = None) -> Event:
        event = await self.store.emit(conversation_id, kind, data, run_id, lease=lease, status=status)
        await self.notify(event)
        return event

    async def publish(self, events: Iterable[Event]) -> None:
        """Announce events that a state transition already committed, in order.

        The rows are authoritative; this only tells in-process observers. A slow or
        failing observer is bounded and cannot undo the transition.
        """
        for event in events:
            await self.notify(event)

    async def notify(self, event: Event) -> None:
        """Publish a committed event to observers; the SQL event is authoritative."""
        logger.info("agent_event", extra={"agent_event": {
            "conversation_id": event.conversation_id, "event_id": event.id,
            "kind": event.kind, "run_id": event.run_id, "data": event.data,
        }})
        if self.callback:
            try:
                # `bounded` is a hard bound even if the observer suppresses the
                # cancellation delivered at the timeout; the SDK cannot stop arbitrary
                # application code, but it will not wait on it indefinitely.
                await bounded(self.callback(event), self.callback_timeout)
            except asyncio.CancelledError:
                raise
            except WaitBudgetExceeded:
                logger.warning("agent_event_callback_timed_out", extra={"event_id": event.id})
            except Exception:
                # Observer failures cannot turn a successfully committed action into a retry.
                logger.warning("agent_event_callback_failed", extra={"event_id": event.id})

    async def watch(self, conversation_id: str, after: int = 0, *, follow: bool = True,
                    poll_seconds: float = 0.25) -> AsyncIterator[Event]:
        if after < 0 or poll_seconds <= 0:
            raise ValueError("Invalid event cursor or poll interval")
        while True:
            batch = await self.store.list_events(conversation_id, after)
            for event in batch:
                yield event
                after = event.id
            if not batch:
                if not follow:
                    return
                await asyncio.sleep(poll_seconds)
