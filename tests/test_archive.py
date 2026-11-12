import os

import pytest
from sqlalchemy import delete, func, select, update

from continuum_agent import (
    ArchiveConfig,
    ArchiveReader,
    ArchiveUnavailable,
    Completion,
    FilesystemArchiveStore,
    UnknownConversation,
)
from continuum_agent import schema as s
from continuum_agent.archive import ArchiveRepository
from tests.conftest import append_messages
from tests.helpers import ScriptedModel
from tests.orch import make_sdk


class Blobs:
    def __init__(self):
        self.data = {}
        self.reads = 0

    def put(self, key, data):
        self.data[key] = data

    def get(self, key):
        self.reads += 1
        return self.data[key]

    def delete(self, key):
        self.data.pop(key, None)


def setup_archive(store, **kwargs):
    blobs = Blobs()
    config = ArchiveConfig(cold_after_days=1, **kwargs)
    reader = ArchiveReader(blobs, config.cache_segments)
    store.archive_reader = reader
    return ArchiveRepository(store, reader, config, 30), blobs


async def age(store, cid, through):
    await store.call(
        lambda c: c.execute(
            update(s.conversations).where(s.conversations.c.id == cid).values(summary_until=through)
        )
    )
    for table in (s.messages, s.events):
        await store.call(
            lambda c, table=table: c.execute(
                update(table).where(table.c.conversation_id == cid).values(created_at=1)
            )
        )


async def test_ranges_events_and_lru(store):
    archive, blobs = setup_archive(store, segment_max_messages=2, cache_segments=1)
    await append_messages(store, "ranges", ["one", "two", "three", "four", "hot"])
    for i in range(5):
        await store.emit("ranges", "test.event", {"i": i})
    await age(store, "ranges", 4)
    before = await store.read_messages("ranges")
    events = await store.list_events("ranges")
    for _ in range(2):
        assert await archive.archive("ranges", "messages")
    assert await archive.archive("ranges", "events")
    for start, end in [(1, 2), (2, 4), (3, 5), (5, 5), (1, None), (6, None)]:
        expected = [m for m in before if m.id >= start and (end is None or m.id <= end)]
        assert await store.read_messages("ranges", start, end) == expected
    assert (await store.list_events("ranges", after=1, limit=3)) == events[1:4]
    assert len(archive.reader.cache) == 1
    assert await store.call(lambda c: c.scalar(select(func.count()).select_from(s.messages))) == 1
    assert len(blobs.data) == 3


@pytest.mark.parametrize("mode", ["missing", "corrupt", "manifest"])
async def test_bad_segments_fail_closed(store, mode):
    archive, blobs = setup_archive(store)
    await append_messages(store, "bad", ["secret"])
    await age(store, "bad", 1)
    await archive.archive("bad", "messages")
    key = next(iter(blobs.data))
    if mode == "missing":
        blobs.data.clear()
    elif mode == "corrupt":
        blobs.data[key] = b"bad"
    else:
        await store.call(lambda c: c.execute(delete(s.archive_segments)))
    with pytest.raises(ArchiveUnavailable):
        await store.read_messages("bad")
    assert (await store.conversation("bad"))["archived_until"] == 1


async def test_blob_failure_keeps_hot_rows_and_retries(store, monkeypatch):
    archive, blobs = setup_archive(store)
    await append_messages(store, "crash", ["one", "two"])
    await age(store, "crash", 2)
    original = archive.candidate
    calls = 0

    def crash(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated crash before commit")
        return original(*args)

    monkeypatch.setattr(archive, "candidate", crash)
    with pytest.raises(RuntimeError):
        await archive.archive("crash", "messages")
    assert len(await store.read_messages("crash")) == 2
    assert (await store.conversation("crash"))["archived_until"] == 0
    monkeypatch.setattr(archive, "candidate", original)
    assert await archive.archive("crash", "messages")
    assert len(blobs.data) == 1
    assert len(await store.read_messages("crash")) == 2


async def test_each_stretch_ages_independently_and_dry_run(store):
    archive, blobs = setup_archive(store)
    await append_messages(store, "age", ["old"])
    await age(store, "age", 1)
    assert await archive.archive("age", "messages", dry_run=True)
    assert blobs.data == {}
    await archive.archive("age", "messages")
    lease = await store.acquire("run:age", 30)
    await store.append_message(lease, "age", role="user", content="new")
    await store.release(lease)
    await store.call(
        lambda c: c.execute(
            update(s.conversations).where(s.conversations.c.id == "age").values(summary_until=2)
        )
    )
    assert await archive.archive("age", "messages") is None
    await age(store, "age", 2)
    assert (await archive.archive("age", "messages"))["first_id"] == 2
    assert [m.content for m in await store.read_messages("age")] == ["old", "new"]


async def test_owner_isolation_and_no_cold_load_on_run(config):
    blobs = Blobs()
    config = config.model_copy(update={"archive": ArchiveConfig(cold_after_days=1)})
    async with make_sdk(
        config, ScriptedModel([Completion("first"), Completion("second")]), archive_store=blobs
    ) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("a/../one", "prompt")
        await age(sdk.store, "a/../one", 2)
        await sdk.archive.archive("a/../one", "messages")
        # A valid durable summary allows the active prompt path to skip cold rows.
        await sdk.store.call(
            lambda c: c.execute(
                update(s.conversations)
                .where(s.conversations.c.id == "a/../one")
                .values(summary_until=2)
            )
        )
        reads = blobs.reads
        with pytest.raises(UnknownConversation):
            await sdk.as_owner("bob").status("a/../one")
        assert blobs.reads == reads
        result = await alice.run("a/../one", "again")
        assert result.status == "completed"
        assert blobs.reads == reads
        assert (await alice.status("a/../one"))["archive"]["archived_until"] == 2
        for cid, text in [("a/one", "other"), ("a/../two", "different")]:
            await sdk.as_owner("bob").create_conversation(cid)
            lease = await sdk.store.acquire("run:" + cid, 30)
            await sdk.store.append_message(lease, cid, role="user", content=text)
            await sdk.store.release(lease)
            await age(sdk.store, cid, 1)
            await sdk.archive.archive(cid, "messages")
            assert [m.content for m in await sdk.store.read_messages(cid)] == [text]
        assert (await sdk.store.read_messages("a/../one"))[0].content == "prompt"


async def test_operational_job_reference_blocks_archive(config):
    from continuum_agent import ToolSpec
    from tests.helpers import tool_completion

    async def execute(args, context):
        return "result"

    async with make_sdk(
        config,
        ScriptedModel([tool_completion("work", {}, "call"), Completion("done")]),
        tools=[
            ToolSpec(name="work", description="work", arguments={"type": "object"}, handler=execute)
        ],
    ) as sdk:
        await sdk.as_owner("alice").run("ref", "go")
        archive, _ = setup_archive(sdk.store)
        await age(sdk.store, "ref", 4)
        # Nonterminal journals must remain hot even after their prompt was summarized.
        await sdk.store.call(
            lambda c: c.execute(update(s.tool_executions).values(status="uncertain"))
        )
        result = await archive.archive("ref", "messages")
        assert result["last_id"] == 1
        assert (await sdk.store.read_messages("ref"))[-1].content == "done"
        await sdk.store.call(
            lambda c: c.execute(
                update(s.tool_executions).values(
                    status="completed", job_anchor={"job_id": "expired", "message_id": 3}
                )
            )
        )
        for table in (s.async_job_deliveries, s.async_job_outbox, s.async_jobs):
            await sdk.store.call(lambda c, table=table: c.execute(delete(table).where(table.c.conversation_id == "ref")))
        assert await archive.archive("ref", "messages")
        assert (await sdk.store.historical_job("ref", "expired"))["history_message_id"] == 3
        assert await sdk.store.historical_job("ref", "absent") is None


def test_filesystem_atomic_permissions_and_traversal(tmp_path):
    blobs = FilesystemArchiveStore(tmp_path / "archive")
    blobs.put("hash/messages/1.jsonl.gz", b"hello")
    assert blobs.get("hash/messages/1.jsonl.gz") == b"hello"
    blobs.put("hash/messages/1.jsonl.gz", b"new")
    assert blobs.get("hash/messages/1.jsonl.gz") == b"new"
    if os.name != "nt":
        assert (blobs.root / "hash/messages/1.jsonl.gz").stat().st_mode & 0o777 == 0o600
    for key in ["../outside", str(tmp_path / "outside"), ""]:
        with pytest.raises(ValueError):
            blobs.get(key)
    blobs.delete("hash/messages/1.jsonl.gz")
    blobs.delete("hash/messages/1.jsonl.gz")


async def test_busy_oversized_sweep_and_verify_failure(store):
    archive, blobs = setup_archive(store, segment_max_bytes=256, sweep_batch=1)
    await append_messages(store, "busy", ["old"])
    await age(store, "busy", 1)
    lease = await store.acquire("run:busy", 30)
    assert await archive.archive("busy", "messages") is None
    await store.release(lease)
    assert await archive.sweep(dry_run=True)
    assert await archive.sweep(dry_run=True)
    assert blobs.data == {}
    await append_messages(store, "oversized", [os.urandom(4000).hex()])
    await age(store, "oversized", 1)
    assert await archive.archive("oversized", "messages") is None
    original = blobs.get
    blobs.get = lambda key: b"corrupt"
    with pytest.raises(ArchiveUnavailable):
        await archive.archive("busy", "messages")
    assert (await store.conversation("busy"))["archived_until"] == 0
    blobs.get = original
    assert await archive.sweep("busy")


@pytest.mark.parametrize("status", ["running", "failed", "interrupted", "waiting_tool"])
async def test_unfinished_run_events_stay_hot(store, status):
    archive, _ = setup_archive(store)
    await store.create_conversation("unfinished", "system", owner_id="alice")
    await store.emit("unfinished", "before")
    lease = await store.acquire("run:unfinished", 30)
    run = await store.start_run(lease, "unfinished", "prompt", "request")
    await store.emit("unfinished", "during", run_id=run["id"])
    await store.call(lambda c: c.execute(update(s.runs).where(s.runs.c.id == run["id"]).values(status=status)))
    await store.release(lease)
    await age(store, "unfinished", 1)
    result = await archive.archive("unfinished", "events")
    assert result["last_id"] == 1
    assert (await store.list_events("unfinished", after=1))[0].run_id is not None


async def test_missing_reader_and_manifest_integrity(store):
    archive, blobs = setup_archive(store, cache_segments=0)
    await append_messages(store, "reader", ["one"])
    await age(store, "reader", 1)
    await archive.archive("reader", "messages")
    store.archive_reader = None
    with pytest.raises(ArchiveUnavailable):
        await store.read_messages("reader")
    store.archive_reader = archive.reader
    import gzip
    import hashlib
    import json

    key = next(iter(blobs.data))
    for data in [
        gzip.compress(b'{"format":2,"stream":"messages"}\n'),
        gzip.compress(
            (
                json.dumps({"format": 1, "stream": "messages", "first_id": 1, "last_id": 1}) + "\n"
            ).encode()
        ),
    ]:
        blobs.data[key] = data
        await store.call(
            lambda c, data=data: c.execute(
                update(s.archive_segments).values(sha256=hashlib.sha256(data).hexdigest())
            )
        )
        with pytest.raises(ArchiveUnavailable):
            await store.read_messages("reader")
