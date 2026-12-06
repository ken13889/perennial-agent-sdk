"""Timelines: ordering, idempotency, ownership, media, derivations, sessions, changes, search."""
from __future__ import annotations

import asyncio
import hashlib
import json

import pytest
from sqlalchemy import update

from continuum_agent import (
    ChatSummarizer,
    Completion,
    DerivationWorker,
    ModelCard,
    ModelRegistry,
    Part,
    Produced,
    Relation,
    TimelineClosed,
    Timelines,
    UnknownTimeline,
    project,
    render_text,
    to_chat_messages,
)
from continuum_agent import schema as s
from tests.helpers import TestCounter

OWNER = "owner-a"


class MemoryFiles:
    """FileStore over the real files table (ready rows) with bytes kept in memory."""

    def __init__(self, store) -> None:
        self.store = store
        self.blobs: dict[str, bytes] = {}

    async def upload(self, owner_id: str, data: bytes, *, media_type: str, filename: str | None) -> str:
        digest = hashlib.sha256(data).hexdigest()
        row = await self.store.call(lambda conn: self.store.create_file_row(
            conn, owner_id=owner_id, kind="file", media_type=media_type, filename=filename,
            purpose="user_data", sha256=digest, key="k/" + digest, byte_size=len(data), state="ready"))
        self.blobs[row["id"]] = data
        return row["id"]

    async def read(self, owner_id: str, file_id: str) -> bytes:
        return self.blobs[file_id]


class Recorder:
    """A ChatModel that answers from a function and records every request."""

    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    async def complete(self, messages, *, tools=None, max_output_tokens, summarizing=False):
        self.calls.append(messages)
        return Completion(self.answer(messages))


@pytest.fixture
def timelines(store):
    return Timelines(store, retry_base_seconds=0)


@pytest.fixture
def files(store):
    return MemoryFiles(store)


async def test_beats_are_ordered_idempotent_and_owner_scoped(timelines):
    mine = timelines.as_owner(OWNER)
    info = await mine.create("chat-1", "multi", conversation_id="conv-1", title="Chat")
    assert (info.kind, info.state, info.next_seq) == ("multi", "open", 1)
    assert await mine.create("chat-1", "multi", conversation_id="conv-1") == info
    with pytest.raises(ValueError, match="different kind"):
        await mine.create("chat-1", "text")

    first = await mine.append("chat-1", "user", [Part.of_text("hello")], client_ref="phone-1", occurred_at=100.0)
    again = await mine.append("chat-1", "user", [Part.of_text("hello")], client_ref="phone-1")
    second = await mine.append("chat-1", "model", [Part.of_text("hi")], actor_id="llm",
                               relations=[Relation("reply_to", seq=first.seq)])
    assert (first.seq, again.seq, second.seq) == (1, 1, 2)
    assert first.occurred_at == 100.0 and again == first
    assert [b.text for b in await mine.beats("chat-1")] == ["hello", "hi"]
    assert [b.seq for b in await mine.beats("chat-1", before_seq=2)] == [1]
    assert [b.seq for b in await mine.beats("chat-1", after_seq=1)] == [2]

    with pytest.raises(ValueError, match="reply_to"):
        await mine.append("chat-1", "user", [Part.of_text("x")], relations=[Relation("reply_to", seq=9)])
    with pytest.raises(ValueError):
        await mine.append("chat-1", "user", [])
    other = timelines.as_owner("owner-b")
    for attempt in (other.get("chat-1"), other.beats("chat-1"),
                    other.append("chat-1", "user", [Part.of_text("intrude")]), other.create("chat-1", "multi")):
        with pytest.raises(UnknownTimeline):
            await attempt
    assert (await other.list_timelines()).items == ()


async def test_media_parts_need_a_ready_file_of_the_same_owner(timelines, files):
    mine = timelines.as_owner(OWNER)
    await mine.create("t", "text")
    image = await files.upload(OWNER, b"png", media_type="image/png", filename="shot.png")
    foreign = await files.upload("owner-b", b"png2", media_type="image/png", filename=None)
    beat = await mine.append("t", "user", [Part("image", file_id=image)])
    assert (beat.parts[0].media_type, beat.parts[0].name) == ("image/png", "shot.png")
    with pytest.raises(ValueError, match="Unknown file"):
        await mine.append("t", "user", [Part("image", file_id=foreign)])
    with pytest.raises(ValueError, match="audio file"):
        await mine.append("t", "user", [Part("audio", file_id=image)])
    with pytest.raises(ValueError, match="spoken"):
        Part("image", file_id=image, spoken=True)


async def test_media_gets_pending_derivations_and_the_worker_produces_them(timelines, files):
    mine = timelines.as_owner(OWNER)
    await mine.create("t", "text")
    audio = await files.upload(OWNER, b"RIFF....", media_type="audio/wav", filename="note.wav")
    image = await files.upload(OWNER, b"\x89PNG", media_type="image/png", filename=None)
    note = await mine.append("t", "user", [Part("audio", file_id=audio)])
    both = await mine.append("t", "user", [Part.of_text("look"), Part("image", file_id=image)])
    spoken = await mine.append("t", "user", [Part.of_text("already transcribed", spoken=True),
                                            Part("audio", file_id=audio)])
    pending = {(d.seq, d.part, d.kind): d.state for d in await mine.derivations("t")}
    assert pending == {(note.seq, 0, "transcript"): "pending", (both.seq, 1, "description"): "pending"}
    assert spoken.seq == 3

    class Transcriber:
        name, version = "stt-test", "1"

        async def __call__(self, job):
            data, media_type = await job.media()
            return Produced(f"{len(data)} bytes of {media_type}")

    observed = []

    async def observe(item, produced):
        observed.append((item.derivation.seq, produced.text))
        raise RuntimeError("an observer failure is logged, not fatal")
    worker = DerivationWorker(timelines, {"transcript": Transcriber()}, files=files, on_complete=observe)
    assert await worker.run_once() == 1
    assert observed == [(note.seq, "8 bytes of audio/wav")]
    assert await worker.run_once() == 0, "descriptions wait for a describer"
    ready = (await mine.derivations("t", seq=note.seq))[0]
    assert (ready.state, ready.text, ready.producer, ready.attempts) == ("ready", "8 bytes of audio/wav", "stt-test", 1)


async def test_failed_derivations_retry_then_fail_and_expired_leases_are_reclaimed(timelines, files, store):
    timelines.max_attempts = 2
    mine = timelines.as_owner(OWNER)
    await mine.create("t", "text")
    audio = await files.upload(OWNER, b"a", media_type="audio/ogg", filename=None)
    await mine.append("t", "user", [Part("audio", file_id=audio)])

    class Broken:
        name, version = "broken", "1"

        async def __call__(self, job):
            raise ConnectionError("provider said: secret user words")

    failures = []

    async def failed(item, error, final):
        failures.append((item.derivation.seq, error, final))
    worker = DerivationWorker(timelines, {"transcript": Broken()}, files=files, on_failed=failed)
    assert await worker.run_once() == 1
    item = (await mine.derivations("t"))[0]
    assert (item.state, item.last_error, item.attempts) == ("pending", "ConnectionError", 1)
    assert await worker.run_once() == 1
    item = (await mine.derivations("t"))[0]
    assert (item.state, item.attempts) == ("failed", 2), "no endless retries"
    assert failures == [(1, "ConnectionError", False), (1, "ConnectionError", True)]
    assert "secret" not in (item.last_error or "")

    # A refresh request makes it claimable again; a worker that dies loses its lease.
    await mine.request("t", "transcript", seq=1)
    claimed = await timelines.claim(["transcript"], worker="w1")
    assert len(claimed) == 1 and await timelines.claim(["transcript"], worker="w2") == []
    await store.call(lambda conn: conn.execute(update(s.timeline_derivations).values(lease_until=0)))
    reclaimed = await timelines.claim(["transcript"], worker="w2")
    assert len(reclaimed) == 1
    assert not await timelines.complete(claimed[0], text="late", producer="w1"), "the old lease is void"
    assert await timelines.complete(reclaimed[0], text="fresh", producer="w2")
    assert (await mine.derivations("t"))[0].text == "fresh"


async def test_sessions_merge_as_one_beat_and_their_summaries_reach_the_parent(timelines):
    mine = timelines.as_owner(OWNER)
    await mine.create("chat", "multi", settings={"retain_audio": True})
    await mine.append("chat", "user", [Part.of_text("before the call")])
    call, beat = await mine.open_session("chat", "call-1", merge=True, actor_id="lfm3")
    assert call.parent_id == "chat" and call.parent_seq == beat.seq == 2 and call.retain_audio
    assert beat.kind == "session" and beat.session_id == "call-1"
    assert await mine.open_session("chat", "call-1") == (call, beat), "idempotent"
    await mine.append("call-1", "user", [Part.of_text("what is on my list", spoken=True)])
    await mine.append("call-1", "model", [Part.of_text("three things", spoken=True)], actor_id="lfm3")

    seen = (await mine.changes("chat")).revision
    closed = await mine.close("call-1")
    assert closed.state == "closed"
    with pytest.raises(TimelineClosed):
        await mine.append("call-1", "user", [Part.of_text("late")])
    whole = {d.kind: d for d in await mine.derivations("call-1", seq=0)}
    assert await mine.transcript("call-1") == "User: what is on my list\nlfm3: three things"
    assert set(whole) == {"summary_short", "summary_detailed"} and {d.state for d in whole.values()} == {"pending"}

    changed = await mine.changes("chat", after=seen)
    assert [b.seq for b in changed.beats] == [2] and changed.sessions["call-1"].state == "closed"

    model = Recorder(lambda m: "Talked about the list." if "one or two" in m[0]["content"] else "- list: 3 items")
    worker = DerivationWorker(timelines, {k: ChatSummarizer(model) for k in ("summary_short", "summary_detailed")})
    assert await worker.run_once() == 2
    assert "what is on my list" in model.calls[0][1]["content"]
    changed = await mine.changes("chat", after=changed.revision)
    view = changed.sessions["call-1"]
    assert [b.seq for b in changed.beats] == [2]
    assert (view.summary_short, view.summary_detailed) == ("Talked about the list.", "- list: 3 items")

    unmerged, none = await mine.open_session("chat", "call-2", merge=False)
    assert none is None and unmerged.parent_seq is None
    assert [t.id for t in (await mine.list_timelines(parent_id="chat")).items] == ["call-2", "call-1"]
    assert await mine.delete("chat") == 3
    with pytest.raises(UnknownTimeline):
        await mine.get("call-1")


async def test_changes_page_by_revision_without_skipping(timelines, files):
    mine = timelines.as_owner(OWNER)
    await mine.create("t", "text")
    image = await files.upload(OWNER, b"i", media_type="image/jpeg", filename=None)
    for index in range(7):
        await mine.append("t", "user", [Part.of_text(f"m{index}"), Part("image", file_id=image)])
    seen_beats, seen_derivations, cursor, rounds = [], [], 0, 0
    while True:
        page = await mine.changes("t", after=cursor, limit=3)
        seen_beats += [b.seq for b in page.beats]
        seen_derivations += [d.seq for d in page.derivations]
        assert page.revision >= cursor
        cursor, rounds = page.revision, rounds + 1
        if not page.more:
            break
    assert sorted(seen_beats) == list(range(1, 8)) and sorted(seen_derivations) == list(range(1, 8))
    assert rounds > 2
    assert (await mine.changes("t", after=cursor)).beats == ()


async def test_search_is_bounded_escaped_and_includes_sessions(timelines):
    mine = timelines.as_owner(OWNER)
    await mine.create("chat", "multi")
    await mine.append("chat", "user", [Part.of_text("Budget is 100% approved")])
    await mine.append("chat", "user", [Part.of_text("Budget is 1000 approved")])
    await mine.open_session("chat", "call")
    await mine.append("call", "user", [Part.of_text("the budget call", spoken=True)])
    hits = await mine.search("chat", "100%")
    assert [(h.timeline_id, h.seq) for h in hits] == [("chat", 1)], "% is literal"
    assert {h.timeline_id for h in await mine.search("chat", "budget")} == {"chat", "call"}
    with pytest.raises(ValueError):
        await mine.search("chat", "b")


async def test_projection_respects_image_limits_budget_and_briefing(timelines, files):
    mine = timelines.as_owner(OWNER)
    await mine.create("chat", "multi")
    images = [await files.upload(OWNER, bytes([i]) * 4, media_type="image/png", filename=f"s{i}.png")
              for i in range(3)]
    for index, file_id in enumerate(images):
        await mine.append("chat", "user", [Part.of_text(f"screenshot {index}"), Part("image", file_id=file_id)])
    await mine.put_derivation("chat", "description", "a login form", seq=1, part=1, producer="vision")
    audio = await files.upload(OWNER, b"voice", media_type="audio/wav", filename=None)
    await mine.append("chat", "user", [Part("audio", file_id=audio)])
    await mine.put_derivation("chat", "transcript", "call me later", seq=4, part=0, producer="stt")
    await mine.append("chat", "model", [Part.of_text("sure")], actor_id="llm")
    await mine.append("chat", "model", [Part.of_text("I checked the logs")], actor_id="vision-model")

    vision = ModelCard("llm", input_modalities=frozenset({"text", "image"}), max_images=2,
                       context_tokens=100_000, reserved_tokens=1000)
    registry = ModelRegistry([vision, ModelCard("lfm3", "realtime", frozenset({"text", "audio", "image"}),
                                                frozenset({"text", "audio"}), max_images=1, max_audio_seconds=60)])
    view = await project(mine, "chat", vision, counter=TestCounter(), registry=registry)
    texts = [i.text for i in view.items]
    assert texts[0] == "screenshot 0 [image s0.png: a login form]", "beyond max_images: its description"
    assert [m.ref for i in view.items for m in i.media] == images[1:]
    assert texts[3] == "[voice: call me later]" and view.items[4].role == "assistant"
    assert view.items[5].role == "user" and texts[5] == "[vision-model] I checked the logs"
    assert view.images == 2 and view.omitted_beats == 0 and "lfm3 (realtime)" in view.models

    messages = await to_chat_messages(view, load=lambda ref: asyncio.sleep(0, result=b"xy"), system="Be brief.")
    assert messages[0]["role"] == "system" and "Be brief." in messages[0]["content"]
    assert messages[2]["content"][1]["image_url"]["url"] == "data:image/png;base64,eHk="

    small = ModelCard("tiny", context_tokens=1200, reserved_tokens=1000)
    cut = await project(mine, "chat", small, counter=TestCounter(), budget_tokens=60)
    assert cut.omitted_beats > 0 and cut.briefing is None and cut.briefing_stale
    await mine.put_derivation("chat", "briefing", "User shared login screenshots.", producer="sum",
                              through_seq=6)
    briefed = await project(mine, "chat", small, counter=TestCounter(), budget_tokens=60)
    assert briefed.briefing == "User shared login screenshots." and not briefed.briefing_stale
    assert render_text(briefed).startswith("Earlier in this conversation (summary):")


async def test_rolling_briefing_reads_only_new_beats(timelines):
    mine = timelines.as_owner(OWNER)
    await mine.create("chat", "multi")
    for index in range(4):
        await mine.append("chat", "user", [Part.of_text(f"fact {index}")])
    model = Recorder(lambda m: "B(" + m[1]["content"].split("NEW ENTRIES:\n")[1].replace("\n", ",") + ")")
    worker = DerivationWorker(timelines, {"briefing": ChatSummarizer(model)})
    await mine.request("chat", "briefing")
    assert await worker.run_once() == 1
    first = (await mine.derivations("chat", seq=0, kinds=["briefing"]))[0]
    assert first.through_seq == 4 and "fact 3" in first.text
    await mine.append("chat", "user", [Part.of_text("fact 4")])
    await mine.request("chat", "briefing")
    assert (await mine.derivations("chat", seq=0, kinds=["briefing"]))[0].text == first.text, "stays readable"
    assert await worker.run_once() == 1
    prompt = model.calls[-1][1]["content"]
    assert "fact 4" in prompt and "fact 0" not in prompt.split("NEW ENTRIES:")[1]
    assert (await mine.derivations("chat", seq=0, kinds=["briefing"]))[0].through_seq == 5


async def test_text_is_stored_once_and_media_bytes_never_enter_the_database(timelines, store):
    mine = timelines.as_owner(OWNER)
    await mine.create("t", "text")
    long = "x" * 5000
    beat = await mine.append("t", "user", [Part.of_text(long), Part.of_text(""), Part.of_text("tail", spoken=True),
                                          Part("image", uri="host-artifact:abc-123", media_type="image/png",
                                               name="a.png", size=2_000_000)])
    row = await store.call(lambda conn: conn.execute(
        s.timeline_beats.select().where(s.timeline_beats.c.timeline_id == "t")).mappings().one(), write=False)
    stored = json.dumps(row["parts"])
    assert long not in stored and "tail" not in stored and len(stored) < 400
    assert row["text"] == long + "\n\ntail"
    again = await mine.beat("t", beat.seq)
    assert [p.text for p in again.parts] == [long, "", "tail", None]
    assert again.parts[2].spoken and again.parts[3].ref == "host-artifact:abc-123" and again.parts[3].size == 2_000_000
    assert [(d.kind, d.part) for d in await mine.derivations("t")] == [("description", 3)]


async def test_beat_limits_are_enforced(timelines):
    mine = timelines.as_owner(OWNER)
    await mine.create("t", "text")
    with pytest.raises(ValueError, match="at most"):
        await mine.append("t", "user", [Part.of_text("a" * 150_000), Part.of_text("b" * 60_000)])
    with pytest.raises(ValueError, match="JSON"):
        await mine.append("t", "user", [Part("data", data={"blob": "z" * 30_000})])
    for bad in (dict(uri="no spaces: allowed", media_type="image/png"), dict(uri="relay:x", media_type=None),
                dict(uri="relay:x", file_id="file_1", media_type="image/png")):
        with pytest.raises(ValueError):
            Part("image", **bad)
    with pytest.raises(ValueError, match="image/"):
        await mine.append("t", "user", [Part("image", uri="relay:x", media_type="audio/wav")])
    with pytest.raises(ValueError):
        Part("text", text="x", uri="relay:x")


async def test_listings_and_derivations_paginate_without_gaps(timelines, files):
    mine = timelines.as_owner(OWNER)
    for index in range(7):
        await mine.create(f"t{index}", "text")
    seen, cursor = [], None
    while True:
        page = await mine.list_timelines(limit=3, before=cursor)
        seen += [t.id for t in page.items]
        if page.next_before is None:
            break
        cursor = page.next_before
    assert sorted(seen) == [f"t{i}" for i in range(7)] and len(set(seen)) == 7
    with pytest.raises(ValueError):
        await mine.list_timelines(before="garbage")

    image = await files.upload(OWNER, b"i", media_type="image/png", filename=None)
    for _ in range(5):
        await mine.append("t0", "user", [Part("image", file_id=image), Part("image", file_id=image)])
    collected, after = [], -1
    while True:
        rows = await mine.derivations("t0", after_seq=after, limit=3)
        if not rows:
            break
        collected += [(d.seq, d.part) for d in rows]
        after = rows[-1].seq
    assert collected == [(seq, part) for seq in range(1, 6) for part in (0, 1)]


async def test_transcripts_are_rendered_on_demand_and_bounded(timelines):
    mine = timelines.as_owner(OWNER)
    await mine.create("call", "speech")
    for index in range(30):
        await mine.append("call", "user" if index % 2 == 0 else "model", [Part.of_text(f"turn {index:02d}", spoken=True)],
                          actor_id=None if index % 2 == 0 else "lfm3")
    full = await mine.transcript("call", page=7)
    assert full.splitlines()[0] == "User: turn 00" and full.splitlines()[-1] == "lfm3: turn 29"
    tail = await mine.transcript("call", max_chars=60, page=7)
    assert len(tail) <= 60 and tail.endswith("lfm3: turn 29") and "turn 00" not in tail


async def test_concurrent_appends_and_claims_never_collide(timelines, files):
    mine = timelines.as_owner(OWNER)
    await mine.create("t", "multi")
    beats = await asyncio.gather(*(mine.append("t", "user", [Part.of_text(f"m{i}")], client_ref=f"c{i % 10}")
                                   for i in range(30)))
    assert sorted({b.seq for b in beats}) == list(range(1, 11)), "ten distinct client refs, ten beats"
    assert [b.seq for b in await mine.beats("t", limit=100)] == list(range(1, 11))
    image = await files.upload(OWNER, b"i", media_type="image/png", filename=None)
    for _ in range(6):
        await mine.append("t", "user", [Part("image", file_id=image)])
    claims = await asyncio.gather(*(timelines.claim(["description"], worker=f"w{i}", limit=2) for i in range(6)))
    keys = [(c.derivation.seq, c.derivation.part) for batch in claims for c in batch]
    assert len(keys) == len(set(keys)) == 6
