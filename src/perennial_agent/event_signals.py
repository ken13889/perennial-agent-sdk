"""Notification hints shared by all SDK instances on one loop and database."""
from __future__ import annotations

import asyncio
import importlib
import logging
import threading
from typing import Any
from weakref import WeakKeyDictionary

from . import telemetry
from .json_logging import safe_error_metadata

logger = logging.getLogger("perennial_agent")


class EventSignals:
    def __init__(self) -> None:
        self._waiters: dict[str, set[asyncio.Event]] = {}

    def _subscribe(self, conversation_id: str) -> asyncio.Event:
        ticket = asyncio.Event()
        self._waiters.setdefault(conversation_id, set()).add(ticket)
        return ticket

    def _unsubscribe(self, conversation_id: str, ticket: asyncio.Event) -> None:
        group = self._waiters[conversation_id]
        group.discard(ticket)
        if not group:
            del self._waiters[conversation_id]

    def wake(self, conversation_id: str) -> None:
        for ticket in tuple(self._waiters.get(conversation_id, ())):
            ticket.set()

    def wake_all(self) -> None:
        for conversation_id in tuple(self._waiters):
            self.wake(conversation_id)

    async def wait(self, conversation_id: str, timeout_seconds: float) -> bool:
        ticket = self._subscribe(conversation_id)
        try:
            return await self._wait(ticket, timeout_seconds)
        finally:
            self._unsubscribe(conversation_id, ticket)

    @staticmethod
    async def _wait(ticket: asyncio.Event, timeout_seconds: float) -> bool:
        try:
            await asyncio.wait_for(ticket.wait(), timeout_seconds)
            return True
        except TimeoutError:
            return False


class PostgresEventListener:
    """A synchronous psycopg connection works with the Windows default event loop."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn
        self._subscribers: dict[tuple[asyncio.AbstractEventLoop, EventSignals], int] = {}
        self._subscribers_lock = threading.Lock()
        self._state_changed = threading.Condition()
        self._stop = threading.Event()
        self.connected = threading.Event()
        self.generation = 0
        self.backend_pid: int | None = None
        self.references = 0
        self._thread = threading.Thread(target=self._run, name="perennial-event-listener", daemon=True)

    @property
    def live(self) -> bool:
        return self.connected.is_set()

    def start(self) -> None:
        self._thread.start()

    def subscribe(self, loop: asyncio.AbstractEventLoop, signals: EventSignals) -> None:
        with self._subscribers_lock:
            key = (loop, signals)
            self._subscribers[key] = self._subscribers.get(key, 0) + 1
            self.references += 1

    def unsubscribe(self, loop: asyncio.AbstractEventLoop, signals: EventSignals) -> None:
        with self._subscribers_lock:
            key = (loop, signals)
            self._subscribers[key] -= 1
            if not self._subscribers[key]:
                del self._subscribers[key]
            self.references -= 1

    def _broadcast(self, method: str, *args: object) -> None:
        with self._subscribers_lock:
            subscribers = tuple(self._subscribers)
        for loop, signals in subscribers:
            try:
                loop.call_soon_threadsafe(getattr(signals, method), *args)
            except RuntimeError:
                pass

    def _state(self, connected: bool) -> None:
        with self._state_changed:
            if connected:
                if self.generation:
                    telemetry.count("event_listener.reconnects")
                self.generation += 1
                self.connected.set()
            else:
                self.connected.clear()
            self._state_changed.notify_all()
        # Wake after reconnect to cover lost hints, and after disconnect to switch
        # existing long waits to fallback polling immediately.
        self._broadcast("wake_all")

    def _connect(self) -> Any:
        psycopg = importlib.import_module("psycopg")
        return psycopg.connect(self._dsn, autocommit=True, connect_timeout=5)

    def _run(self) -> None:
        backoff = 0.1
        while not self._stop.is_set():
            try:
                with self._connect() as connection:
                    if self._stop.is_set():
                        return
                    connection.execute("LISTEN perennial_events")
                    self.backend_pid = connection.info.backend_pid
                    self._state(True)
                    backoff = 0.1
                    while not self._stop.is_set():
                        for notification in connection.notifies(timeout=1):
                            if self._stop.is_set():
                                break
                            self._broadcast("wake", notification.payload)
            except Exception as exc:
                if not self._stop.is_set():
                    logger.warning("event_listener_disconnected",
                                   extra=safe_error_metadata(exc, operation="event_listener"))
            finally:
                self.backend_pid = None
                self._state(False)
            if self._stop.wait(backoff):
                break
            backoff = min(5, backoff * 2)

    async def wait_connected(self, *, after_generation: int = 0,
                             timeout_seconds: float = 10) -> None:
        def wait() -> bool:
            with self._state_changed:
                return self._state_changed.wait_for(
                    lambda: self.live and self.generation > after_generation,
                    timeout=timeout_seconds)
        if not await asyncio.to_thread(wait):
            raise TimeoutError("Event listener did not connect")

    async def aclose(self) -> None:
        self._stop.set()
        self.connected.clear()
        await asyncio.to_thread(self._thread.join, 1.5)
        if self._thread.is_alive():
            logger.warning("event_listener_stopping", extra={"error_type": "ListenerStillConnecting"})


_hubs: WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, EventSignals]] = WeakKeyDictionary()
_listeners: dict[str, PostgresEventListener] = {}
_registry_lock = threading.Lock()


def shared_signals(identity: str) -> EventSignals:
    with _registry_lock:
        hubs = _hubs.setdefault(asyncio.get_running_loop(), {})
        return hubs.setdefault(identity, EventSignals())


def acquire_listener(identity: str, dsn: str, signals: EventSignals) -> PostgresEventListener:
    loop = asyncio.get_running_loop()
    with _registry_lock:
        listener = _listeners.get(identity)
        if listener is None:
            listener = PostgresEventListener(dsn)
            _listeners[identity] = listener
            listener.subscribe(loop, signals)
            listener.start()
        else:
            listener.subscribe(loop, signals)
        return listener


async def release_listener(identity: str, listener: PostgresEventListener,
                           signals: EventSignals) -> None:
    with _registry_lock:
        listener.unsubscribe(asyncio.get_running_loop(), signals)
        if listener.references:
            return
        _listeners.pop(identity, None)
    await listener.aclose()
