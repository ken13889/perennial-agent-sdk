from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import update

from continuum_agent import IndexUnavailable, Message
from continuum_agent import schema as s
from continuum_agent.memory import chunk_messages
from tests.conftest import append_messages


def test_chunk_overlap_unicode_boundaries_and_channels():
    message = Message("conv", 1, "assistant", "alpha\n" * 70 + "\u4f60\u597d\U0001f600" * 50, "speculation " * 70)
    chunks = list(chunk_messages([message], 100, 20))
    assert all(c.conversation_id == "conv" and c.message_id == 1 and len(c.text) <= 100 for c in chunks)
    assert len({c.id for c in chunks}) == len(chunks)
    assert [c.id for c in chunks] == [c.id for c in chunk_messages([message], 100, 20)]
    for channel, original in (("content", message.content), ("reasoning", message.reasoning)):
        parts = [c for c in chunks if c.channel == channel]
        assert parts[0].start_char == 0 and parts[-1].end_char == len(original)
        assert all(c.text == original[c.start_char:c.end_char] for c in parts)
        for left, right in zip(parts, parts[1:], strict=False):
            assert right.start_char <= left.end_char
            assert left.end_char - right.start_char == 20


@pytest.mark.parametrize("size,overlap", [(0, 0), (5, 5), (5, 6), (5, -1)])
def test_invalid_chunk_settings(size, overlap):
    with pytest.raises(ValueError):
        list(chunk_messages([Message("c", 1, "user", "text")], size, overlap))


async def test_no_indexing_until_archive_then_immediate_bm25(memory, store):
    messages = await append_messages(store, "a", ["The migration uses the zircon protocol.", "Additional later work."])
    assert memory.index.points == {}
    assert memory.embedder.calls == []
    await memory.archive("a", messages, "run")
    assert memory.embedder.calls == []
    result = await memory.search("a", "zircon")
    assert result["mode"] == "bm25"
    assert result["degraded_reason"] == "dense_embeddings_pending"
    assert result["hits"][0]["message_id"] == 1
    await memory.process_embedding_batch()
    result = await memory.search("a", "zircon")
    assert result["mode"] == "hybrid"
    assert result["degraded_reason"] is None
    assert (await store.memory_stats("a"))["dense_ready"] > 0


async def test_strict_conversation_scope(memory, store):
    a = await append_messages(store, "a", ["shared alpha secret"])
    b = await append_messages(store, "b", ["shared beta private"])
    await memory.archive("a", a, "a-run")
    await memory.archive("b", b, "b-run")
    hits = (await memory.search("a", "shared", mode="bm25"))["hits"]
    assert len(hits) == 1 and "alpha" in hits[0]["excerpt"] and "beta" not in hits[0]["excerpt"]
    text = (await memory.read("a", 1))["text"]
    assert "alpha" in text and "beta" not in text
    assert (await memory.search("a", "private", mode="bm25"))["hits"] == []


async def test_reasoning_is_separate_searchable_and_excludable(memory, store):
    await store.create_conversation("a", "system", owner_id="test-owner")
    lease = await store.acquire("run:a", 30)
    message = await store.append_message(lease, "a", role="assistant", content="Observed green.", reasoning="Hypothesis vermilion may be wrong.")
    await store.release(lease)
    await memory.archive("a", [message], "r")
    included = await memory.search("a", "vermilion", mode="bm25")
    excluded = await memory.search("a", "vermilion", mode="bm25", include_reasoning=False)
    assert included["hits"][0]["channel"] == "reasoning"
    assert excluded["hits"] == []
    assert "vermilion" in (await memory.read("a", 1))["text"]
    assert "vermilion" not in (await memory.read("a", 1, include_reasoning=False))["text"]


async def test_retention_deletes_old_index_not_transcript(memory, store):
    memory.config = memory.config.model_copy(update={"max_chunks_per_conversation": 3})
    messages = await append_messages(store, "a", [f"unique{i} content" for i in range(8)])
    await memory.archive("a", messages[:4], "r")
    await memory.archive("a", messages[4:], "r")
    assert len(memory.index.points) == 3
    assert {p["payload"]["message_id"] for p in memory.index.points.values()} == {6, 7, 8}
    assert (await memory.search("a", "unique0", mode="bm25"))["hits"] == []
    assert "unique0" in (await memory.read("a", 1))["text"]
    assert len(await store.read_messages("a")) == 8
    assert (await store.memory_stats("a"))["chunks"] == 3


async def test_archive_is_idempotent(memory, store):
    messages = await append_messages(store, "a", ["content " * 100])
    await memory.archive("a", messages, "r")
    initial = await store.memory_stats("a")
    await memory.process_embedding_batch()
    await memory.archive("a", messages, "r")
    after = await store.memory_stats("a")
    assert after["chunks"] == initial["chunks"]
    assert after["dense_ready"] == after["chunks"]
    assert all(point["vector"] is not None for point in memory.index.points.values())


async def test_index_outage_leaves_durable_outbox_and_retry_repairs(memory, store):
    messages = await append_messages(store, "a", ["durable outbox"])
    memory.index.fail_upsert = True
    with pytest.raises(IndexUnavailable):
        await memory.archive("a", messages, "r")
    assert (await store.memory_stats("a"))["lexical_ready"] == 0
    assert await memory.process_embedding_batch() == 0
    memory.index.fail_upsert = False
    await memory.archive("a", messages, "r")
    assert (await memory.search("a", "durable", mode="bm25"))["hits"]


async def test_embedding_failure_retries_and_dead_letter(memory, store):
    memory.config = memory.config.model_copy(update={"embedding_attempts": 2})
    messages = await append_messages(store, "a", ["still searchable"])
    await memory.archive("a", messages, "r")
    memory.embedder.failure = RuntimeError("provider unavailable")
    await memory.process_embedding_batch()
    assert (await store.memory_stats("a"))["jobs"] == {"pending": 1}
    await memory.process_embedding_batch()
    assert (await store.memory_stats("a"))["jobs"] == {"failed": 1}
    assert await memory.process_embedding_batch() == 0
    assert (await memory.search("a", "searchable"))["hits"]
    memory.embedder.failure = None
    assert await store.retry_failed_embeddings("a") == 1
    await memory.process_embedding_batch()
    assert (await store.memory_stats("a"))["jobs"] == {"done": 1}


async def test_expired_job_claim_is_reclaimed_and_fenced(memory, store):
    messages = await append_messages(store, "a", ["one chunk"])
    await memory.archive("a", messages, "r")
    first = (await store.claim_jobs(1, 30, 6))[0]
    assert not await store.claim_jobs(1, 30, 6)
    await store.call(lambda c: c.execute(update(s.embedding_jobs).values(lease_until=0)))
    second = (await store.claim_jobs(1, 30, 6))[0]
    assert second["generation"] == first["generation"] + 1
    assert not await store.job_is_current(first)
    assert await store.job_is_current(second)


async def test_stale_embedding_does_not_resurrect_evicted_chunk(memory, store):
    memory.config = memory.config.model_copy(update={"max_chunks_per_conversation": 1})
    messages = await append_messages(store, "a", ["old retained", "new retained"])
    await memory.archive("a", [messages[0]], "r")
    memory.embedder.started = asyncio.Event()
    memory.embedder.release = asyncio.Event()
    worker = asyncio.create_task(memory.process_embedding_batch())
    await memory.embedder.started.wait()
    await memory.archive("a", [messages[1]], "r")
    memory.embedder.release.set()
    await worker
    assert {p["payload"]["message_id"] for p in memory.index.points.values()} == {2}
    assert not any(op[0] == "dense" for op in memory.index.operations)


async def test_read_pagination_reconstructs_complete_original(memory, store):
    text = "line \u4f60\u597d\n" * 800
    await append_messages(store, "a", [text])
    pieces, offset = [], 0
    while True:
        page = await memory.read("a", 1, offset=offset, max_chars=157)
        pieces.append(page["text"])
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    assert text in "".join(pieces)
    assert (await memory.read("a", 1, offset=10**7))["text"] == ""


async def test_query_embedding_failure_falls_back_and_cache_reuses(memory, store):
    messages = await append_messages(store, "a", ["green memory"])
    await memory.archive("a", messages, "r")
    await memory.process_embedding_batch()
    await memory.search("a", "green")
    count = len(memory.embedder.calls)
    await memory.search("a", "green")
    assert len(memory.embedder.calls) == count
    memory.embedder.failure = RuntimeError("offline")
    result = await memory.search("a", "memory")
    assert result["mode"] == "bm25" and result["hits"]
    assert result["degraded_reason"] == "query_embedding_unavailable"


async def test_reconcile_missing_and_orphan_points(memory, store):
    messages = await append_messages(store, "a", ["repairable"])
    await memory.archive("a", messages, "r")
    original_id = next(iter(memory.index.points))
    point = memory.index.points.pop(original_id)
    memory.index.points["orphan"] = {**point, "id": "orphan"}
    result = await memory.reconcile("a")
    assert result == {"removed_orphans": 1, "recreated_missing": 1}
    assert set(memory.index.points) == {original_id}
    assert (await store.memory_stats("a"))["dense_ready"] == 0


@pytest.mark.parametrize("kwargs", [{"start_id": 0}, {"start_id": 5, "end_id": 4}, {"start_id": 1, "end_id": 103}, {"start_id": 1, "offset": -1}, {"start_id": 1, "max_chars": 24001}])
async def test_invalid_read_args(memory, kwargs):
    with pytest.raises(ValueError):
        await memory.read("a", **kwargs)


@pytest.mark.parametrize("kwargs", [{"query": " "}, {"query": "q", "limit": 21}, {"query": "q", "mode": "unknown"}])
async def test_invalid_search_args(memory, kwargs):
    with pytest.raises(ValueError):
        await memory.search("a", **kwargs)


async def test_read_history_accepts_an_end_past_the_transcript(memory, store):
    """The read_history tool lets the model ask beyond the end; the existing rows are returned."""
    await append_messages(store, "m", ["first", "second"])
    page = await memory.read("m", 1, end_id=100)
    assert page["message_ids"] == [1, 2]
