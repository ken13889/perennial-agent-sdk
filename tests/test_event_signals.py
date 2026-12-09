"""Signals close the query/wait race without making notifications authoritative."""
import asyncio
import queue
from types import SimpleNamespace

from perennial_agent.event_signals import (
    EventSignals,
    PostgresEventListener,
    acquire_listener,
    release_listener,
)
from perennial_agent.events import EventBus


async def test_signal_wait_cleans_up_after_wake_and_timeout():
    hub = EventSignals()
    hub.wake("unused")
    assert hub._waiters == {}
    task = asyncio.create_task(hub.wait("c", 5))
    await asyncio.sleep(0)
    hub.wake("c")
    assert await task is True
    assert await hub.wait("c", 0.01) is False
    assert hub._waiters == {}


async def test_same_process_follower_wakes_well_before_a_long_poll(store):
    await store.create_conversation("c", "system", owner_id="alice")
    bus = EventBus(store)
    queried = asyncio.Event()
    original = store.list_events
    async def read(*args, **kwargs):
        result = await original(*args, **kwargs)
        queried.set()
        return result
    store.list_events = read
    follower = bus.watch("c", poll_seconds=60)
    task = asyncio.create_task(anext(follower))
    await asyncio.wait_for(queried.wait(), 5)
    event = await bus.emit("c", "test.push")
    assert (await asyncio.wait_for(task, 1)).id == event.id
    await follower.aclose()
    assert not bus.signals._waiters


async def test_notification_between_query_and_wait_is_not_lost(store):
    await store.create_conversation("c", "system", owner_id="alice")
    bus = EventBus(store)
    original = store.list_events
    first = True
    async def read(*args, **kwargs):
        nonlocal first
        result = await original(*args, **kwargs)
        if first:
            first = False
            await bus.emit("c", "test.race")
        return result
    store.list_events = read
    follower = bus.watch("c", poll_seconds=60)
    assert (await asyncio.wait_for(anext(follower), 1)).kind == "test.race"
    await follower.aclose()


async def test_concurrent_emitters_never_skip_or_duplicate_events(store):
    await store.create_conversation("c", "system", owner_id="alice")
    bus = EventBus(store)
    follower = bus.watch("c", poll_seconds=60)
    async def collect():
        events = []
        async for event in follower:
            events.append(event)
            if len(events) == 40:
                return events
    task = asyncio.create_task(collect())
    await asyncio.gather(*(bus.emit("c", "test.concurrent", {"n": n}) for n in range(40)))
    events = await asyncio.wait_for(task, 5)
    await follower.aclose()
    assert [e.id for e in events] == list(range(1, 41))
    assert len({e.uid for e in events}) == 40


async def test_sqlite_safety_poll_still_reads_store_only_emits(store):
    await store.create_conversation("c", "system", owner_id="alice")
    bus = EventBus(store)
    await bus.start()
    follower = bus.watch("c", poll_seconds=0.01)
    task = asyncio.create_task(anext(follower))
    await store.emit("c", "test.no_hint")
    assert (await asyncio.wait_for(task, 1)).kind == "test.no_hint"
    await follower.aclose()
    await bus.close()


class Connection:
    def __init__(self, notifications, fail=False):
        self.notifications, self.fail = notifications, fail
        self.info = SimpleNamespace(backend_pid=123)
        self.commands = []
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True

    def execute(self, command):
        self.commands.append(command)

    def notifies(self, timeout):
        if self.fail:
            raise ConnectionError("PRIVATE_LISTENER_BODY")
        try:
            yield self.notifications.get(timeout=0.01)
        except queue.Empty:
            return


async def test_listener_thread_reconnects_wakes_waiters_and_redacts_errors(monkeypatch, caplog):
    notifications, connections = queue.Queue(), []
    def connect(self):
        connection = Connection(notifications, fail=not connections)
        connections.append(connection)
        return connection
    monkeypatch.setattr(PostgresEventListener, "_connect", connect)
    hub = EventSignals()
    listener = acquire_listener("test-thread-recovery", "private-dsn", hub)
    try:
        await listener.wait_connected(after_generation=1, timeout_seconds=5)
        waiter = asyncio.create_task(hub.wait("c", 5))
        await asyncio.sleep(0)
        notifications.put(SimpleNamespace(payload="c"))
        assert await waiter
        assert len(connections) == 2
        assert all(c.commands == ["LISTEN perennial_events"] for c in connections)
        assert "PRIVATE_LISTENER_BODY" not in caplog.text
    finally:
        await release_listener("test-thread-recovery", listener, hub)
    assert not listener._thread.is_alive() and all(c.closed for c in connections)


async def test_sdk_instances_share_one_listener_until_last_release(monkeypatch):
    notifications, connections = queue.Queue(), []
    def connect(self):
        connection = Connection(notifications)
        connections.append(connection)
        return connection
    monkeypatch.setattr(PostgresEventListener, "_connect", connect)
    hub = EventSignals()
    first = acquire_listener("test-thread-shared", "dsn", hub)
    second = acquire_listener("test-thread-shared", "dsn", hub)
    assert first is second and first.references == 2
    await first.wait_connected(timeout_seconds=5)
    await release_listener("test-thread-shared", first, hub)
    assert second.live and second.references == 1 and len(connections) == 1
    await release_listener("test-thread-shared", second, hub)
    assert not second._thread.is_alive()


async def test_one_listener_broadcasts_to_distinct_event_loops(monkeypatch):
    import threading
    notifications, connections, results, errors = queue.Queue(), [], [], []
    ready = threading.Barrier(3)
    def connect(self):
        connection = Connection(notifications)
        connections.append(connection)
        return connection
    monkeypatch.setattr(PostgresEventListener, "_connect", connect)
    def entry():
        async def run():
            hub = EventSignals()
            listener = acquire_listener("test-multiple-loops", "dsn", hub)
            try:
                await listener.wait_connected(timeout_seconds=5)
                task = asyncio.create_task(hub.wait("c", 5))
                await asyncio.sleep(0)
                await asyncio.to_thread(ready.wait, 5)
                results.append(await task)
            finally:
                await release_listener("test-multiple-loops", listener, hub)
        try:
            asyncio.run(run())
        except BaseException as exc:
            errors.append(exc)
            ready.abort()
    threads = [threading.Thread(target=entry) for _ in range(2)]
    for thread in threads:
        thread.start()
    try:
        await asyncio.to_thread(ready.wait, 5)
        notifications.put(SimpleNamespace(payload="c"))
    finally:
        await asyncio.gather(*(asyncio.to_thread(thread.join, 5) for thread in threads))
    assert not errors and results == [True, True]
    assert all(not thread.is_alive() for thread in threads)
    assert len(connections) == 1 and connections[0].closed
