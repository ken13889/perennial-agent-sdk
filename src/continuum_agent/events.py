from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from pathlib import Path

from . import telemetry
from .async_utils import WaitBudgetExceeded, bounded
from .event_signals import (
    EventSignals,
    PostgresEventListener,
    acquire_listener,
    release_listener,
    shared_signals,
)
from .store import Store
from .types import JSON, Event, EventCallback, Lease

logger = logging.getLogger("continuum_agent")


class EventBus:
    def __init__(self, store: Store, callback: EventCallback | None = None, callback_timeout: float = 2) -> None:
        self.store = store
        self.callback = callback
        self.callback_timeout = callback_timeout
        # The registry key is process-local and never rendered. A database URL with its
        # password must not become an in-memory identity, so the non-SQLite key is a
        # digest of the URL rather than the URL itself.
        self._identity = (os.path.normcase(str(Path(str(store.engine.url.database)).resolve()))
                          if store.sqlite else "sha256:" + hashlib.sha256(
                              store.engine.url.render_as_string(
                                  hide_password=False).encode()).hexdigest())
        self._listener: PostgresEventListener | None = None

    @property
    def signals(self) -> EventSignals:
        return shared_signals(self._identity)

    async def start(self) -> None:
        if not self.store.sqlite and self._listener is None:
            dsn = self.store.engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
            self._listener = acquire_listener(self._identity, dsn, self.signals)

    async def close(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            await release_listener(self._identity, listener, self.signals)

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
        telemetry.event(event.kind, event.data)
        self.signals.wake(event.conversation_id)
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
                    poll_seconds: float | None = None,
                    authorize: Callable[[], Awaitable[None]] | None = None
                    ) -> AsyncIterator[Event]:
        if after < 0 or poll_seconds is not None and poll_seconds <= 0:
            raise ValueError("Invalid event cursor or poll interval")
        signals = self.signals
        while True:
            # Subscribe before querying, so a commit between the query and the wait
            # cannot disappear into a lost notification.
            ticket = signals._subscribe(conversation_id)
            try:
                # One authorization per fetched page. A per-event check re-read the
                # conversation row for every event a busy log yielded.
                if authorize is not None:
                    await authorize()
                batch = await self.store.list_events(conversation_id, after)
                for event in batch:
                    yield event
                    after = event.id
                if not batch:
                    if not follow:
                        return
                    interval = (poll_seconds if poll_seconds is not None else
                                5.0 if self._listener is not None and self._listener.live else 0.25)
                    await signals._wait(ticket, interval)
            finally:
                signals._unsubscribe(conversation_id, ticket)
