from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql

from continuum_agent import (
    Completion,
    ConfigurationError,
    LeaseLost,
    PendingRun,
    ProtocolError,
    ToolResult,
)
from continuum_agent import schema as s
from tests.helpers import call


async def test_monotonic_ids_concurrent_writes(store):
    await store.create_conversation("a", "system", owner_id="test-owner")
    lease = await store.acquire("run:a", 30)
    messages = await asyncio.gather(*(store.append_message(lease, "a", role="user", content=str(i)) for i in range(40)))
    assert sorted(m.id for m in messages) == list(range(1, 41))
    assert [m.id for m in await store.read_messages("a")] == list(range(1, 41))
    await store.create_conversation("b", "system", owner_id="test-owner")
    other = await store.acquire("run:b", 30)
    assert (await store.append_message(other, "b", role="user", content="other")).id == 1
    assert all(m.conversation_id == "a" for m in await store.read_messages("a"))


async def test_lease_exclusion_fencing_and_release(store):
    await store.create_conversation("a", "system", owner_id="test-owner")
    first = await store.acquire("run:a", 30)
    assert first is not None
    assert await store.acquire("run:a", 30) is None
    assert await store.renew(first)
    await store.release(first)
    second = await store.acquire("run:a", 30)
    assert second.fence > first.fence
    with pytest.raises(LeaseLost):
        await store.append_message(first, "a", role="user", content="stale")
    await store.release(first)
    assert await store.renew(second)


async def test_expired_owner_cannot_write_or_renew(store):
    await store.create_conversation("a", "system", owner_id="test-owner")
    lease = await store.acquire("run:a", 30)
    await store.call(lambda c: c.execute(update(s.leases).where(s.leases.c.resource == "run:a").values(expires_at=0)))
    assert not await store.renew(lease)
    with pytest.raises(LeaseLost):
        await store.append_message(lease, "a", role="user", content="stale")
    fresh = await store.acquire("run:a", 30)
    assert fresh.fence == lease.fence + 1


async def test_wrong_conversation_lease_rejected(store):
    for cid in ("a", "b"):
        await store.create_conversation(cid, "system", owner_id="test-owner")
    lease = await store.acquire("run:a", 30)
    with pytest.raises(LeaseLost):
        await store.append_message(lease, "b", role="user", content="wrong")


async def test_system_prompt_is_persisted_and_immutable(store):
    await store.create_conversation("a", "system", owner_id="test-owner")
    await store.create_conversation("a", "system", owner_id="test-owner")
    with pytest.raises(ConfigurationError):
        await store.create_conversation("a", "changed", owner_id="test-owner")


async def test_request_id_deduplicates_and_rejects_conflicting_input(store):
    await store.create_conversation("a", "system", owner_id="test-owner")
    lease = await store.acquire("run:a", 30)
    first = await store.start_run(lease, "a", "task", "request")
    second = await store.start_run(lease, "a", "task", "request")
    assert first["id"] == second["id"]
    assert len(await store.read_messages("a")) == 1
    with pytest.raises(ProtocolError):
        await store.start_run(lease, "a", "different", "request")
    with pytest.raises(PendingRun):
        await store.start_run(lease, "a", "another", "new")


async def test_tool_results_are_atomic_idempotent_and_ordered(store):
    await store.create_conversation("a", "system", owner_id="test-owner")
    lease = await store.acquire("run:a", 30)
    run = await store.start_run(lease, "a", "task", "r")
    assistant = await store.record_completion(lease, "a", run["id"], Completion("", "reasoning", [call("run_command", {"command": "a"}, "a"), call("run_command", {"command": "b"}, "b")], "tool_calls"))
    pending = await store.pending_tools(run["id"])
    assert assistant.id == 2
    with pytest.raises(ProtocolError):
        await store.finish_tool(lease, pending[1]["key"], ToolResult("out of order"))
    first = await store.finish_tool(lease, pending[0]["key"], ToolResult("result"))
    again = await store.finish_tool(lease, pending[0]["key"], ToolResult("different"))
    assert first.id == again.id == 3
    assert again.content == "result"
    await store.finish_tool(lease, pending[1]["key"], ToolResult("second"))
    assert not await store.pending_tools(run["id"])
    assert len(await store.read_messages("a")) == 4


async def test_failed_transaction_does_not_consume_message_id(store):
    await store.create_conversation("a", "system", owner_id="test-owner")
    def fail(conn):
        store._append(conn, "a", role="user", content="rollback")
        raise RuntimeError("injected")
    with pytest.raises(RuntimeError):
        await store.call(fail)
    lease = await store.acquire("run:a", 30)
    assert (await store.append_message(lease, "a", role="user", content="saved")).id == 1


async def test_events_are_sequential_across_concurrent_producers(store):
    await store.create_conversation("a", "system", owner_id="test-owner")
    results = await asyncio.gather(*(store.emit("a", "test", {"n": i}) for i in range(30)))
    assert sorted(e.id for e in results) == list(range(1, 31))
    assert [e.id for e in await store.list_events("a", after=27)] == [28, 29, 30]


async def test_unknown_conversation_and_wrong_status_owner(store):
    with pytest.raises(KeyError):
        await store.conversation("missing")
    await store.create_conversation("a", "system", owner_id="test-owner")
    with pytest.raises(LeaseLost):
        await store.emit("a", "bad", status="running")


def test_postgres_claim_lock_sql():
    sql = str(select(s.embedding_jobs).with_for_update(skip_locked=True, of=s.embedding_jobs).compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE OF embedding_jobs SKIP LOCKED" in sql


@pytest.mark.parametrize("value", ["", "x" * 129])
async def test_conversation_identifier_validation(store, value):
    with pytest.raises(ValueError):
        await store.create_conversation(value, "system", owner_id="test-owner")


async def test_history_reads_past_the_end_return_existing_rows(store):
    """Asking for a range past the last message returns what exists, not an error."""
    from tests.conftest import append_messages

    await append_messages(store, "end", ["one", "two", "three", "four"])
    assert [m.id for m in await store.read_messages("end", 1, 100)] == [1, 2, 3, 4]
    assert await store.read_messages("end", 50, 60) == []
    assert [m.id for m in await store.read_messages("end", 2)] == [2, 3, 4]


async def test_event_reads_past_the_end_return_existing_rows(store):
    """The same clamp applies to the event stream and to limit-based reads."""
    from tests.conftest import append_messages

    await append_messages(store, "events-end", ["one"])
    for index in range(4):
        await store.emit("events-end", "tick", {"i": index})
    assert [e.id for e in await store.list_events("events-end", after=0, limit=200)] == [1, 2, 3, 4]
    assert await store.list_events("events-end", after=50) == []
