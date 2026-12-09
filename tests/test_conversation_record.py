"""Beat states, retry in place (revision 27; revision 25 retried into branches, which are
still read), transcripts into pending beats, references, extraction and the encrypted
file registry (docs/conversation-record.md)."""
from __future__ import annotations

import pytest

from perennial_agent import Part, Relation, Timelines
from perennial_agent.blobcrypt import EncryptedBlobStore, Keyring, is_sealed
from perennial_agent.blobstores import FilesystemBlobStore
from perennial_agent.files import Files, intake_media_type, sniff
from perennial_agent.timeline import BeatStateError

OWNER = "owner-a"
PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452")


@pytest.fixture
def timelines(store):
    return Timelines(store, retry_base_seconds=0)


@pytest.fixture
def files(store, config, tmp_path):
    keyring = Keyring({"k1": b"\x07" * 32}, "k1")
    return Files(store, EncryptedBlobStore(FilesystemBlobStore(tmp_path / "files"), keyring), config.attachments)


async def test_beat_states_are_final_and_errors_are_safe_codes(timelines):
    mine = timelines.as_owner(OWNER)
    await mine.create("c", "multi")
    done = await mine.append("c", "user", [Part.of_text("plain")])
    assert (done.state, done.error) == ("complete", None)
    asked = await mine.append("c", "user", [Part.of_text("question")], pending=True, client_ref="m:2")
    assert asked.state == "pending"
    assert [(owner, b.seq) for owner, b in await timelines.stale_pending(older_than=0)] == [(OWNER, asked.seq)]
    assert await timelines.stale_pending(older_than=3600) == []
    with pytest.raises(ValueError, match="short code"):
        await mine.fail_beat("c", asked.seq, "Provider said: <html> secret\nstack")
    failed = await mine.fail_beat("c", asked.seq, "provider_unavailable: The model service did not answer")
    assert (failed.state, failed.error) == ("failed", "provider_unavailable: The model service did not answer")
    assert (await mine.fail_beat("c", asked.seq, failed.error)).revision == failed.revision, "repeat is a no-op"
    with pytest.raises(BeatStateError):
        await mine.complete_beat("c", asked.seq)
    with pytest.raises(BeatStateError):
        await mine.fail_beat("c", done.seq, "late")
    assert (await mine.complete_beat("c", done.seq)).state == "complete"


async def test_retry_continues_in_place_and_logs_the_failure(timelines, caplog):
    import logging
    mine = timelines.as_owner(OWNER)
    await mine.create("c", "multi")
    await mine.append("c", "user", [Part.of_text("hello")], client_ref="m:1")
    await mine.append("c", "model", [Part.of_text("hi")], client_ref="m:2")
    asked = await mine.append("c", "user", [Part.of_text("plan my day")], pending=True, client_ref="m:3",
                              relations=[Relation("reply_to", seq=2), Relation("refers", ref="task:42")],
                              meta={"source": "mobile", "client_id": "phone-7"})
    with pytest.raises(ValueError, match="meta"):
        await mine.append("c", "user", [Part.of_text("x")], meta={"big": "x" * 5000})
    failed = await mine.fail_beat("c", asked.seq, "provider_timeout: the model did not answer")
    before = await mine.changes("c")

    with pytest.raises(BeatStateError, match="Only the last beat"):
        await mine.retry("c", 2)
    with caplog.at_level(logging.WARNING, logger="perennial_agent.timeline"):
        again = await mine.retry("c", 3)
    assert (again.timeline_id, again.seq, again.state, again.error, again.client_ref) == (
        "c", 3, "pending", None, "m:3")
    assert again.text == "plan my day" and again.relations == asked.relations and again.meta == asked.meta
    assert again.revision > failed.revision
    # The failure is an operational fact: logged with its code, not kept in the record.
    logged = [r for r in caplog.records if r.getMessage() == "beat_retried"]
    assert [r.agent_event for r in logged] == [{"timeline_id": "c", "seq": 3, "error_code": "provider_timeout"}]
    assert await mine.retry("c", 3) == again, "a pending beat is returned as it is"
    assert len([r for r in caplog.records if r.getMessage() == "beat_retried"]) == 1

    assert [(b.timeline_id, b.seq, b.state) for b in await mine.beats("c")] == [
        ("c", 1, "complete"), ("c", 2, "complete"), ("c", 3, "pending")]
    changes = await mine.changes("c", after=before.revision)
    assert changes.head == "c" and [(b.seq, b.state) for b in changes.beats] == [(3, "pending")]

    answer = await mine.append("c", "model", [Part.of_text("here is your plan")], client_ref="m:4")
    assert (answer.timeline_id, answer.seq) == ("c", 4)
    await mine.complete_beat("c", 3)
    assert [b.text for b in await mine.beats("c")] == ["hello", "hi", "plan my day", "here is your plan"]
    with pytest.raises(BeatStateError, match="Only the last beat"):
        await mine.retry("c", 3)
    with pytest.raises(BeatStateError, match="only a failed beat"):
        await mine.retry("c", 4)

    # A later failure is retried the same way, as often as needed; the conversation stays one line.
    late = await mine.append("c", "user", [Part.of_text("and tomorrow?")], pending=True)
    for _ in range(2):
        await mine.fail_beat("c", late.seq, "provider_unavailable")
        assert (await mine.retry("c", late.seq)).state == "pending"
    assert [t.id for t in await mine.lineage("c")] == ["c"]
    assert [t.id for t in (await mine.list_timelines()).items] == ["c"]
    assert await mine.delete("c") == 1


async def test_a_retry_branch_written_by_revision_25_is_still_read_through_its_head(timelines):
    """Revisions 25 and 26 retried a failed beat into a branch that became the
    conversation's head. Upgraded databases keep those rows; reads still follow them."""
    from sqlalchemy import insert, update

    from perennial_agent import schema as s
    mine = timelines.as_owner(OWNER)
    await mine.create("c", "multi")
    await mine.append("c", "user", [Part.of_text("hello")])
    asked = await mine.append("c", "user", [Part.of_text("plan my day")], pending=True)
    await mine.fail_beat("c", asked.seq, "provider_timeout")
    root = await mine.get("c")

    def legacy_branch(conn):
        conn.execute(insert(s.timelines).values(
            id="c-retry-1", owner_id=OWNER, kind=root.kind, conversation_id=None, parent_id="c",
            parent_seq=1, link="branch", root_id="c", head_id=None, title=None, state="open",
            settings={}, next_seq=3, revision=1, created_at=1.0, closed_at=None))
        conn.execute(insert(s.timeline_beats).values(
            timeline_id="c-retry-1", seq=2, actor_type="user", actor_id=None, kind="message",
            parts=[{"type": "text", "text": "plan my day"}], text="plan my day", relations=[],
            client_ref=None, occurred_at=1.0, created_at=1.0, revision=1, state="complete",
            error=None, meta={}))
        conn.execute(update(s.timelines).where(s.timelines.c.id == "c").values(head_id="c-retry-1"))
    await timelines.store.call(legacy_branch)

    assert [(b.timeline_id, b.seq, b.state) for b in await mine.beats("c")] == [
        ("c", 1, "complete"), ("c-retry-1", 2, "complete")]
    assert [t.id for t in await mine.lineage("c")] == ["c-retry-1", "c"]
    answer = await mine.append("c", "model", [Part.of_text("here is your plan")])
    assert (answer.timeline_id, answer.seq) == ("c-retry-1", 3)


async def test_sessions_and_the_briefing_follow_the_conversation(timelines):
    mine = timelines.as_owner(OWNER)
    await mine.create("c", "multi")
    failed = await mine.append("c", "user", [Part.of_text("call me")], pending=True)
    await mine.fail_beat("c", failed.seq, "provider_unavailable")
    await mine.retry("c", 1)
    await mine.complete_beat("c", 1)
    call, beat = await mine.open_session("c", "call-1")
    assert (call.parent_id, call.link, beat.timeline_id) == ("c", "session", "c")
    assert await mine.open_session("c", "call-1") == (call, beat)
    await mine.append("call-1", "user", [Part.of_text("spoken words", spoken=True)])
    await mine.close("call-1")
    await mine.put_derivation("call-1", "summary_short", "a short call", producer="test")
    view = await mine.changes("c")
    assert view.sessions["call-1"].summary_short == "a short call"
    assert [(t.id, t.link) for t in (await mine.list_timelines(parent_id="c")).items] == [("call-1", "session")]
    briefing = await mine.put_derivation("c", "briefing", "where things stand", producer="test")
    assert briefing.timeline_id == "c"
    assert (await mine.window("c"))[3].text == "where things stand"
    assert [hit.timeline_id for hit in await mine.search("c", "spoken")] == ["call-1"]


async def test_a_transcript_becomes_the_text_of_a_pending_voice_beat(timelines, files):
    mine = timelines.as_owner(OWNER)
    await mine.create("c", "multi")
    voice = await files.as_owner(OWNER).upload(b"OggS" + b"\x00" * 60, media_type="audio/ogg", filename="v.ogg")
    note = await mine.append("c", "user", [Part("audio", file_id=voice["id"])], pending=True, client_ref="c:1")
    [claimed] = await timelines.claim(["transcript"], worker="w")
    assert await timelines.complete(claimed, text="  buy oat milk  ", producer="stt")
    beat = await mine.beat("c", note.seq)
    assert (beat.state, beat.text, beat.parts[-1].spoken) == ("pending", "buy oat milk", True)
    [derived] = await mine.derivations("c", seq=note.seq)
    assert (derived.state, derived.text, derived.data) == ("ready", None, {"into_beat": True})
    assert "buy oat milk" in await mine.transcript("c")

    silent = await mine.append("c", "user", [Part("audio", file_id=voice["id"])], pending=True)
    await mine.put_derivation("c", "transcript", "   ", producer="phone", seq=silent.seq)
    assert ((await mine.beat("c", silent.seq)).state, (await mine.beat("c", silent.seq)).error) == \
        ("failed", "no_speech")

    timelines.max_attempts = 1
    broken = await mine.append("c", "user", [Part("audio", file_id=voice["id"])], pending=True)
    [claimed] = await timelines.claim(["transcript"], worker="w")
    assert claimed.derivation.seq == broken.seq
    assert await timelines.fail(claimed, "TimeoutError")
    assert (await mine.beat("c", broken.seq)).error == "transcript_failed"

    # A complete voice beat keeps its transcript as a derivation, as before.
    kept = await mine.append("c", "user", [Part("audio", file_id=voice["id"])])
    await mine.put_derivation("c", "transcript", "kept aside", producer="phone", seq=kept.seq)
    assert ((await mine.beat("c", kept.seq)).text, (await mine.derivations("c", seq=kept.seq))[0].text) == \
        ("", "kept aside")


async def test_references_and_document_extraction(timelines, files):
    mine = timelines.as_owner(OWNER)
    await mine.create("c", "multi")
    for bad in ("no-colon", "Upper:case", "kind:has space"):
        with pytest.raises(ValueError):
            Relation("refers", ref=bad)
    with pytest.raises(ValueError):
        Relation("reply_to", seq=1, ref="task:1")
    pdf = await files.as_owner(OWNER).upload(b"%PDF-1.7 synthetic", media_type="application/pdf", filename="a.pdf")
    zipped = await files.as_owner(OWNER).upload(b"PK\x03\x04", media_type="application/zip", filename="a.zip")
    beat = await mine.append("c", "user", [Part("file", file_id=pdf["id"]), Part("file", file_id=zipped["id"])],
                             relations=[Relation("refers", ref="authorization:abc-1")])
    assert beat.relations == (Relation("refers", ref="authorization:abc-1"),)
    assert [(d.part, d.kind, d.state) for d in await mine.derivations("c")] == [(0, "extraction", "pending")]


async def test_files_are_sealed_keyed_owner_scoped_and_streamable(files, tmp_path):
    alice, bob = files.as_owner("alice"), files.as_owner("bob")
    data = bytes(range(256)) * 1000
    first = await alice.upload(data, media_type="application/octet-stream", filename="../../x.bin")
    second = await alice.upload(data, media_type="application/octet-stream", filename="y.bin")
    assert first["id"] != second["id"] and first["key"] == second["key"], "same bytes stored once"
    assert first["sha256"] not in first["key"] and first["filename"] == "x.bin"
    raw = files.blobs.inner.get(first["key"])
    assert is_sealed(raw) and data[:64] not in raw
    assert await alice.read(first["id"]) == data
    assert b"".join([c async for c in alice.stream(first["id"], start=70_000, chunk_size=4096)]) == data[70_000:]
    with pytest.raises(LookupError):
        await bob.read(first["id"])
    with pytest.raises(ValueError):
        await alice.upload(b"x", path="also", media_type="text/plain")
    assert [row["id"] for row in await alice.list()] == [second["id"], first["id"]]
    assert await bob.list() == []
    image = await alice.upload(PNG, media_type="application/octet-stream", filename="p")
    assert (image["media_type"], image["kind"]) == ("image/png", "image")
    # A record moved in from elsewhere keeps its file ids and creation times.
    kept = "0b5c1f2e-7d1a-4c39-9f0e-2b7a4d6c8e10"
    adopted = await alice.adopt(b"moved", file_id=kept, media_type="text/plain", filename="m.txt", created_at=1000.0)
    assert (adopted["id"], adopted["created_at"]) == (kept, 1000.0)
    assert await alice.read(kept) == b"moved"
    assert (await files.owner_of(kept), await files.owner_of("file_missing"), await files.owner_of("../x")) == ("alice", None, None)
    with pytest.raises(ValueError):
        await bob.adopt(b"again", file_id=kept, media_type="text/plain")
    with pytest.raises(ValueError):
        await alice.adopt(b"x", file_id="../x", media_type="text/plain")


async def test_intake_checks_content_and_runs_the_host_validator(store, config, tmp_path):
    assert sniff(PNG) == "image/png" and sniff(b"%PDF-1.4") == "application/pdf" and sniff(b"hello") is None
    assert intake_media_type("image/jpeg", PNG) == "image/png", "a renamed image is stored as what it is"
    assert intake_media_type("audio/x-m4a", b"\x00\x00\x00\x20ftypM4A ") == "audio/x-m4a"
    assert intake_media_type("text/plain", PNG) == "text/plain"
    assert intake_media_type("application/pdf", PNG) == "image/png"
    seen = []

    async def validator(media_type, path, size):
        seen.append((media_type, size))
        if size > 10:
            raise ValueError("too large for this host")
        return media_type
    keyring = Keyring({"k1": b"\x07" * 32}, "k1")
    files = Files(store, EncryptedBlobStore(FilesystemBlobStore(tmp_path / "v"), keyring), config.attachments,
                  validator=validator)
    assert (await files.as_owner("o").upload(PNG[:8], media_type="image/png"))["media_type"] == "image/png"
    with pytest.raises(ValueError, match="too large"):
        await files.as_owner("o").upload(b"x" * 11, media_type="text/plain")
    assert seen == [("image/png", 8), ("text/plain", 11)]
    assert await files.as_owner("o").list() != []
    with pytest.raises(Exception, match="EncryptedBlobStore"):
        Files(store, FilesystemBlobStore(tmp_path / "plain"), config.attachments)


async def test_export_and_import_keep_ids_and_file_bytes(timelines, files, tmp_path, config):
    from perennial_agent import DatabaseConfig
    from perennial_agent.record_archive import export_record, import_record
    from perennial_agent.store import Store

    mine = timelines.as_owner(OWNER)
    await mine.create("c", "multi", title="Exported")
    image = await files.as_owner(OWNER).upload(PNG, media_type="image/png", filename="p.png")
    await mine.append("c", "user", [Part.of_text("look"), Part("image", file_id=image["id"])])
    await mine.put_derivation("c", "description", "a picture", producer="test", seq=1, part=1)
    failed = await mine.append("c", "user", [Part.of_text("again")], pending=True)
    await mine.fail_beat("c", failed.seq, "provider_unavailable")
    await mine.retry("c", failed.seq)
    await mine.open_session("c", "call-1")
    other = timelines.as_owner("someone-else")
    await other.create("theirs", "text")
    await other.append("theirs", "user", [Part.of_text("not exported")])

    members: dict[str, bytes] = {}
    counts = await export_record(timelines.store, files, members.__setitem__, owner_id=OWNER)
    assert counts == {"timelines": 2, "timeline_beats": 3, "timeline_derivations": 1, "files": 1, "blobs": 1}
    assert not any(b"not exported" in data for data in members.values())

    target = Store(DatabaseConfig(url="sqlite:///" + str(tmp_path / "imported.db"), auto_migrate=True))
    await target.migrate()
    try:
        keyring = Keyring({"k2": b"\x09" * 32}, "k2")
        imported_files = Files(target, EncryptedBlobStore(FilesystemBlobStore(tmp_path / "imported"), keyring),
                               config.attachments)
        result = await import_record(target, imported_files, members.__getitem__, members)
        assert result["timelines"] == 2 and result["blobs"] == 1
        copy = Timelines(target).as_owner(OWNER)
        assert [(b.timeline_id, b.seq, b.state) for b in await copy.beats("c")] == [
            ("c", 1, "complete"), ("c", 2, "pending"), ("c", 3, "complete")]
        assert await imported_files.as_owner(OWNER).read(image["id"]) == PNG
        with pytest.raises(ValueError, match="not empty"):
            await import_record(target, imported_files, members.__getitem__, members)
    finally:
        await target.close()


async def test_a_host_records_a_spoken_rendering_and_its_failure(timelines):
    mine = timelines.as_owner(OWNER)
    await mine.create("c", "multi")
    answer = await mine.append("c", "model", [Part.of_text("the answer")])
    pending = await mine.request("c", "speech", seq=answer.seq)
    assert pending.state == "pending"
    assert await timelines.claim(["transcript", "description"], worker="w") == []
    failed = await mine.fail_derivation("c", "speech", "speech_unavailable", seq=answer.seq)
    assert (failed.state, failed.last_error) == ("failed", "speech_unavailable")
    done = await mine.put_derivation("c", "speech", "", producer="tts", seq=answer.seq,
                                     data={"file_id": "file_x", "media_type": "audio/wav"})
    assert (done.state, done.data["file_id"]) == ("ready", "file_x")
    with pytest.raises(ValueError, match="short code"):
        await mine.fail_derivation("c", "speech", "Bad Error!", seq=answer.seq)
    with pytest.raises(LookupError):
        await mine.fail_derivation("c", "speech", "speech_unavailable", seq=99)
