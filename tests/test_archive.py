import os

import pytest
from sqlalchemy import delete, func, insert, select, update

from perennial_agent import (
    ArchiveConfig,
    ArchiveReader,
    ArchiveUnavailable,
    Completion,
    FilesystemBlobStore,
    UnknownConversation,
)
from perennial_agent import schema as s
from perennial_agent.archive import ArchiveRepository
from tests.conftest import append_messages
from tests.helpers import ScriptedModel
from tests.orch import make_sdk


class Blobs:
    infrastructure_identity = "test.shared.Blobs"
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
    reader = ArchiveReader(blobs, config.cache_max_bytes)
    store.archive_reader = reader
    return ArchiveRepository(store, reader, config, 30), blobs


def cover(conn, cid, through):
    """Two summaries that both cover ``1..through``: the second-last one makes the range
    archivable (the archive keeps what only the current summary covers hot)."""
    import uuid
    attempt, previous, current = (str(uuid.uuid4()) for _ in range(3))
    conn.execute(insert(s.summary_attempts).values(
        id=attempt, conversation_id=cid, run_id="test", through_id=through, mode="test", raw={},
        error=None, elapsed_ms=0, created_at=1))
    for summary_id, link in ((previous, None), (current, previous)):
        conn.execute(insert(s.summaries).values(
            id=summary_id, conversation_id=cid, through_id=through, previous_id=link, attempt_id=attempt,
            text="summary", created_at=1))
    conn.execute(update(s.conversations).where(s.conversations.c.id == cid).values(
        summary_id=current, summary_until=through))


async def age(store, cid, through):
    await store.call(lambda c: cover(c, cid, through))
    for table in (s.run_items, s.events):
        await store.call(
            lambda c, table=table: c.execute(
                update(table).where(table.c.conversation_id == cid).values(created_at=1)
            )
        )


async def test_ranges_events_and_lru(store):
    archive, blobs = setup_archive(store, segment_max_messages=2, cache_max_bytes=1024 * 1024)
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
    assert len(archive.reader.cache) == 3
    assert archive.reader._cache_bytes <= archive.reader.capacity
    assert await store.call(lambda c: c.scalar(select(func.count()).select_from(s.run_items))) == 1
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
    from perennial_agent import ToolSpec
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
                    status="completed", job_anchor={"job_id": "expired", "code": "aaa", "state": "succeeded", "message_id": 3}
                )
            )
        )
        for table in (s.async_job_deliveries, s.async_job_outbox, s.async_jobs):
            await sdk.store.call(lambda c, table=table: c.execute(delete(table).where(table.c.conversation_id == "ref")))
        assert await archive.archive("ref", "messages")
        assert (await sdk.store.historical_job("ref", job_id="expired"))["history_message_id"] == 3
        assert (await sdk.store.historical_job("ref", code="aaa"))["job_id"] == "aaa"
        assert await sdk.store.historical_job("ref", job_id="absent") is None


def test_filesystem_atomic_permissions_and_traversal(tmp_path):
    blobs = FilesystemBlobStore(tmp_path / "archive")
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
    archive, blobs = setup_archive(store, segment_max_bytes=256)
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
    # A single row larger than the limit cannot be split; it is archived alone rather
    # than blocking this conversation's prefix forever.
    assert (await archive.archive("oversized", "messages"))["last_id"] == 1
    assert (await store.conversation("oversized"))["archived_until"] == 1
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
    archive, blobs = setup_archive(store, cache_max_bytes=0)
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


async def test_history_reads_use_a_read_only_transaction(store, monkeypatch):
    """A history read must never take a transaction that locks the conversation row."""
    archive, _ = setup_archive(store)
    await append_messages(store, "ro", ["one", "two"])
    await age(store, "ro", 1)
    await archive.archive("ro", "messages")
    writes = []
    original = store.call

    async def spy(operation, *, write: bool = True):
        writes.append(write)
        return await original(operation, write=write)

    monkeypatch.setattr(store, "call", spy)
    assert [m.id for m in await store.read_messages("ro")] == [1, 2]
    await store.list_events("ro")
    assert writes and not any(writes), "history reads must request write=False"


async def test_history_read_retries_when_a_commit_makes_the_range_non_contiguous(store, monkeypatch):
    """A read that races an archive commit retries instead of returning a gap."""
    archive, _ = setup_archive(store)
    await append_messages(store, "race", ["one", "two"])
    await age(store, "race", 1)
    await archive.archive("race", "messages")
    real_rows = archive.reader.rows
    calls = {"n": 0}

    async def flaky(manifests, cid, stream, start, end):
        calls["n"] += 1
        if calls["n"] == 1:
            # The first snapshot observes the deleted hot row but not yet the manifest
            # rows: exactly the half-applied ordering a lock used to prevent.
            return []
        return await real_rows(manifests, cid, stream, start, end)

    monkeypatch.setattr(archive.reader, "rows", flaky)
    messages = await store.read_messages("race", 1, 2)
    assert [(m.id, m.content) for m in messages] == [(1, "one"), (2, "two")]
    assert calls["n"] == 2


async def test_sweep_takes_no_lease_when_nothing_is_eligible(store, monkeypatch):
    """Selecting candidates must not reserve a conversation's run lease."""
    archive, _ = setup_archive(store)
    await append_messages(store, "fresh", ["one", "two"])
    import perennial_agent.archive as archive_module
    leases = []
    original = archive_module.run_leased

    async def spy(*args, **kwargs):
        leases.append(args[1])
        return await original(*args, **kwargs)

    monkeypatch.setattr(archive_module, "run_leased", spy)
    assert await archive.sweep() == []
    assert leases == []
    # The run lease is still free, so a user's run() cannot see ConversationBusy.
    lease = await store.acquire("run:fresh", 30)
    assert lease is not None
    await store.release(lease)


async def test_cache_is_bounded_by_decoded_bytes_not_segment_count(store):
    """A cache smaller than one decoded segment keeps nothing, however many segments exist."""
    archive, _ = setup_archive(store, segment_max_messages=1, cache_max_bytes=1)
    await append_messages(store, "bytes", ["a", "b", "c"])
    await age(store, "bytes", 3)
    for _ in range(3):
        await archive.archive("bytes", "messages")
    assert [m.id for m in await store.read_messages("bytes", 1, 3)] == [1, 2, 3]
    assert len(archive.reader.cache) == 0
    assert archive.reader._cache_bytes == 0


async def test_one_sweep_drains_multiple_segments(store):
    """A single sweep keeps archiving eligible segments instead of one per interval."""
    archive, _ = setup_archive(store, segment_max_messages=1)
    await append_messages(store, "drain", ["a", "b", "c"])
    await age(store, "drain", 3)
    results = await archive.sweep()
    assert len(results) == 3
    assert (await store.conversation("drain"))["archived_until"] == 3


async def test_archive_sweep_runs_as_its_own_task(config):
    """The sweep must not run inline in the scheduler; it has its own bounded task."""
    enabled = config.model_copy(update={
        "archive": config.archive.model_copy(update={"enabled": True})})
    async with make_sdk(enabled, ScriptedModel([])) as sdk:
        assert sdk._archive_sweeper is not None
        assert sdk._archive_sweeper.get_name() == "archive-sweeper"
    assert sdk._archive_sweeper is None


async def test_returned_rows_do_not_share_nested_values_with_the_cache(store):
    """A caller mutating tool_calls/raw must not corrupt what later reads return."""
    archive, _ = setup_archive(store, segment_max_messages=8)
    await store.create_conversation("nested", "system", owner_id="test-owner")
    lease = await store.acquire("run:nested", 30)
    await store.append_message(
        lease, "nested", role="assistant", content="one",
        tool_calls=[{"id": "call-1", "function": {"name": "f", "arguments": "{}"}}],
        raw={"nested": {"k": 1}})
    await store.release(lease)
    await age(store, "nested", 1)
    assert await archive.archive("nested", "messages")
    first = (await store.read_messages("nested"))[0]
    first.tool_calls[0]["id"] = "mutated"
    first.raw["nested"]["k"] = 99
    second = (await store.read_messages("nested"))[0]
    assert second.tool_calls[0]["id"] == "call-1"
    assert second.raw["nested"]["k"] == 1


async def test_a_failing_conversation_does_not_stop_the_sweep(store):
    """One conversation's blob failure is logged and the sweep moves on."""
    archive, blobs = setup_archive(store)
    await append_messages(store, "a-first", ["one"])
    await append_messages(store, "b-second", ["two"])
    await age(store, "a-first", 1)
    await age(store, "b-second", 1)
    original = blobs.put
    calls = {"n": 0}

    def put(key, data):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("private path")
        return original(key, data)

    blobs.put = put
    results = await archive.sweep()
    assert results
    assert (await store.conversation("b-second"))["archived_until"] == 1
    assert (await store.conversation("a-first"))["archived_until"] == 0
    # The rotating cursor moved past the failing conversation; the next sweep wraps
    # around and archives it once the failure clears.
    blobs.put = original
    await archive.sweep()
    assert (await store.conversation("a-first"))["archived_until"] == 1


async def test_sweep_wraps_around_to_conversations_before_the_cursor(store):
    """One sweep covers every eligible conversation even with the cursor mid-list."""
    archive, _ = setup_archive(store)
    for cid in ("a", "b", "c"):
        await append_messages(store, cid, ["cold"])
        await age(store, cid, 1)
    archive.cursor = "b"
    results = await archive.sweep()
    assert len(results) == 3
    for cid in ("a", "b", "c"):
        assert (await store.conversation(cid))["archived_until"] == 1


async def test_a_dry_run_does_not_move_the_sweep_cursor(store):
    """Inspection is side-effect free: the rotation only advances on a real sweep."""
    archive, _ = setup_archive(store)
    for cid in ("a", "b", "c"):
        await append_messages(store, cid, ["cold"])
        await age(store, cid, 1)
    archive.cursor = "b"
    await archive.sweep(dry_run=True)
    assert archive.cursor == "b"


async def test_only_what_the_second_last_summary_covers_goes_cold(config):
    """The range only the current summary covers stays hot: hosts show it right after a
    compaction, and a refinement reads it back."""
    import uuid
    blobs = Blobs()
    config = config.model_copy(update={"archive": ArchiveConfig(cold_after_days=1)})
    async with make_sdk(config, ScriptedModel([Completion("first"), Completion("second")]),
                        archive_store=blobs) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("c", "one")
        await alice.run("c", "two")
        await age(sdk.store, "c", 2)

        def advance(conn):
            # A newer summary covers 1..4; the one before it covers 1..2.
            current = conn.scalar(select(s.conversations.c.summary_id).where(s.conversations.c.id == "c"))
            attempt = conn.scalar(select(s.summaries.c.attempt_id).where(s.summaries.c.id == current))
            newer = str(uuid.uuid4())
            conn.execute(insert(s.summaries).values(id=newer, conversation_id="c", through_id=4, previous_id=current,
                                                    attempt_id=attempt, text="summary", created_at=1))
            conn.execute(update(s.conversations).where(s.conversations.c.id == "c").values(
                summary_id=newer, summary_until=4))
        await sdk.store.call(advance)
        result = await sdk.archive.archive("c", "messages")
        assert (result["first_id"], result["last_id"]) == (1, 2)
        assert await sdk.archive.archive("c", "messages") is None
        assert [m.content for m in await sdk.store.read_messages("c")] == ["one", "first", "two", "second"]


async def test_beat_text_moves_cold_and_every_read_brings_it_back(config):
    from perennial_agent import Timelines
    blobs = Blobs()
    config = config.model_copy(update={"archive": ArchiveConfig(cold_after_days=1)})
    async with make_sdk(config, ScriptedModel([Completion("the answer"), Completion("later")]),
                        archive_store=blobs) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("c", "an old question")
        timeline_id = (await sdk.store.conversation("c"))["timeline_id"]
        mine = Timelines(sdk.store).as_owner("alice")
        before = await mine.beats(timeline_id)
        await age(sdk.store, "c", 2)
        assert (await sdk.archive.archive("c", "messages"))["last_id"] == 2
        await alice.run("c", "a new question")

        stored = await sdk.store.call(lambda c: [tuple(r) for r in c.execute(select(
            s.timeline_beats.c.seq, s.timeline_beats.c.text).where(
            s.timeline_beats.c.timeline_id == timeline_id).order_by(s.timeline_beats.c.seq))], write=False)
        assert stored == [(1, ""), (2, ""), (3, "a new question"), (4, "later")], "the old text is cold"
        reads = blobs.reads
        beats = await mine.beats(timeline_id)
        assert blobs.reads > reads
        assert [b.text for b in beats] == ["an old question", "the answer", "a new question", "later"]
        assert beats[:2] == before, "a restored beat is the beat as it was"
        assert (await mine.beat(timeline_id, 1)).parts[0].text == "an old question"
        assert [b.text for b in (await mine.window(timeline_id))[1]][-2:] == ["the answer", "an old question"]
        assert [b.text for b in (await mine.changes(timeline_id)).beats][:2] == ["an old question", "the answer"]
        assert "User: an old question" in await mine.transcript(timeline_id)
        assert [h.seq for h in await mine.search(timeline_id, "question")] == [3], \
            "search covers hot text; summaries cover the archived part"
        assert [m.content for m in await sdk.store.read_messages("c")][:2] == ["an old question", "the answer"]


async def test_a_pending_beat_keeps_itself_and_what_follows_hot(config):
    from perennial_agent import Timelines
    blobs = Blobs()
    config = config.model_copy(update={"archive": ArchiveConfig(cold_after_days=1)})
    async with make_sdk(config, ScriptedModel([Completion("answer")]), archive_store=blobs) as sdk:
        await sdk.as_owner("alice").run("c", "question")
        timeline_id = (await sdk.store.conversation("c"))["timeline_id"]
        mine = Timelines(sdk.store).as_owner("alice")
        await sdk.store.call(lambda c: c.execute(update(s.timeline_beats).where(
            s.timeline_beats.c.timeline_id == timeline_id, s.timeline_beats.c.seq == 2).values(state="pending")))
        await age(sdk.store, "c", 2)
        result = await sdk.archive.archive("c", "messages")
        assert (result["first_id"], result["last_id"]) == (1, 1)
        assert [b.text for b in await mine.beats(timeline_id)] == ["question", "answer"]
