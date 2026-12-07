"""Revision 25: beat states, retry branches, transcripts into pending beats, references,
extraction and the encrypted file registry (docs/conversation-record.md)."""
from __future__ import annotations

import pytest

from continuum_agent import Part, Relation, Timelines
from continuum_agent.blobcrypt import EncryptedBlobStore, Keyring, is_sealed
from continuum_agent.blobstores import FilesystemBlobStore
from continuum_agent.files import Files, intake_media_type, sniff
from continuum_agent.timeline import BeatStateError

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


async def test_retry_continues_in_a_branch_and_keeps_the_failure(timelines):
    mine = timelines.as_owner(OWNER)
    await mine.create("c", "multi")
    await mine.append("c", "user", [Part.of_text("hello")], client_ref="m:1")
    await mine.append("c", "model", [Part.of_text("hi")], client_ref="m:2")
    asked = await mine.append("c", "user", [Part.of_text("plan my day")], pending=True, client_ref="m:3",
                              relations=[Relation("reply_to", seq=2), Relation("refers", ref="task:42")],
                              meta={"source": "mobile", "client_id": "phone-7"})
    with pytest.raises(ValueError, match="meta"):
        await mine.append("c", "user", [Part.of_text("x")], meta={"big": "x" * 5000})
    before = await mine.changes("c")
    assert before.head == "c"
    await mine.fail_beat("c", asked.seq, "provider_timeout")

    with pytest.raises(BeatStateError, match="Only the last beat"):
        await mine.retry("c", 2)
    branch, again = await mine.retry("c", 3, branch_id="c-retry-1")
    assert (branch.link, branch.root_id, branch.parent_id, branch.parent_seq) == ("branch", "c", "c", 2)
    assert (again.timeline_id, again.seq, again.state, again.client_ref) == ("c-retry-1", 3, "pending", "m:3")
    assert again.text == "plan my day" and again.relations == asked.relations and again.meta == asked.meta
    assert (await mine.beat("c", 1)).meta == {}
    assert await mine.retry("c", 3, branch_id="c-retry-1") == (branch, again), "idempotent"
    with pytest.raises(BeatStateError, match="only a failed beat"):
        await mine.retry("c", 3, branch_id="c-retry-2")

    # Reads through the conversation id follow the head; the failure stays for analysis.
    view = await mine.beats("c")
    assert [(b.timeline_id, b.seq, b.state) for b in view] == [("c", 1, "complete"), ("c", 2, "complete"),
                                                               ("c-retry-1", 3, "pending")]
    old = await mine.beats("c", follow_head=False)
    assert [(b.seq, b.state, b.error) for b in old][-1] == (3, "failed", "provider_timeout")
    assert (await mine.by_client_ref("c", "m:3")).timeline_id == "c-retry-1"
    assert (await mine.beat("c", 3)).state == "pending"
    changes = await mine.changes("c", after=before.revision)
    assert changes.head == "c-retry-1" and [b.seq for b in changes.beats] == [3]
    assert changes.beats[0].timeline_id == "c-retry-1"

    # New beats go to the head; a client_ref already in the lineage is not repeated.
    answer = await mine.append("c", "model", [Part.of_text("here is your plan")], client_ref="m:4")
    assert (answer.timeline_id, answer.seq) == ("c-retry-1", 4)
    assert (await mine.append("c", "user", [Part.of_text("dup")], client_ref="m:1")).seq == 1
    await mine.complete_beat("c", 3)
    assert [b.text for b in await mine.beats("c")] == ["hello", "hi", "plan my day", "here is your plan"]
    assert "here is your plan" in await mine.transcript("c")
    assert [hit.seq for hit in await mine.search("c", "plan")] == [4, 3]
    with pytest.raises(BeatStateError, match="Only the last beat"):
        await mine.retry("c", 3)

    # A second failure later is retried from the branch; the lineage stays short.
    late = await mine.append("c", "user", [Part.of_text("and tomorrow?")], pending=True)
    await mine.fail_beat("c", late.seq, "provider_unavailable")
    second, copy = await mine.retry("c", late.seq, branch_id="c-retry-2")
    assert (second.parent_id, second.parent_seq, copy.seq) == ("c-retry-1", 4, 5)
    again_failed = await mine.fail_beat("c", 5, "provider_unavailable")
    third, _ = await mine.retry("c", again_failed.seq, branch_id="c-retry-3")
    assert third.parent_id == "c-retry-1", "a retry of a retry hangs from the beat it keeps"
    assert [t.id for t in await mine.lineage("c")] == ["c-retry-3", "c-retry-1", "c"]
    assert [t.id for t in await mine.branches("c")] == ["c-retry-1", "c-retry-2", "c-retry-3"]
    assert [t.id for t in (await mine.list_timelines()).items] == ["c"], "branches are not conversations"
    window = await mine.window("c")
    assert [b.seq for b in window[1]] == [5, 4, 3, 2, 1], "newest first"
    with pytest.raises(BeatStateError, match="replaced by a retry"):
        await mine.append("c-retry-2", "user", [Part.of_text("stale writer")])
    assert await mine.delete("c") == 4


async def test_sessions_and_the_briefing_follow_the_conversation_across_branches(timelines):
    mine = timelines.as_owner(OWNER)
    await mine.create("c", "multi")
    failed = await mine.append("c", "user", [Part.of_text("call me")], pending=True)
    await mine.fail_beat("c", failed.seq, "provider_unavailable")
    await mine.retry("c", 1, branch_id="b1")
    await mine.complete_beat("c", 1)
    call, beat = await mine.open_session("c", "call-1")
    assert (call.parent_id, call.link, beat.timeline_id) == ("b1", "session", "b1")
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


async def test_export_and_import_keep_ids_branches_and_file_bytes(timelines, files, tmp_path, config):
    from continuum_agent import DatabaseConfig
    from continuum_agent.record_archive import export_record, import_record
    from continuum_agent.store import Store

    mine = timelines.as_owner(OWNER)
    await mine.create("c", "multi", title="Exported")
    image = await files.as_owner(OWNER).upload(PNG, media_type="image/png", filename="p.png")
    await mine.append("c", "user", [Part.of_text("look"), Part("image", file_id=image["id"])])
    await mine.put_derivation("c", "description", "a picture", producer="test", seq=1, part=1)
    failed = await mine.append("c", "user", [Part.of_text("again")], pending=True)
    await mine.fail_beat("c", failed.seq, "provider_unavailable")
    await mine.retry("c", failed.seq, branch_id="c-b1")
    await mine.open_session("c", "call-1")
    other = timelines.as_owner("someone-else")
    await other.create("theirs", "text")
    await other.append("theirs", "user", [Part.of_text("not exported")])

    members: dict[str, bytes] = {}
    counts = await export_record(timelines.store, files, members.__setitem__, owner_id=OWNER)
    assert counts == {"timelines": 3, "timeline_beats": 4, "timeline_derivations": 1, "files": 1, "blobs": 1}
    assert not any(b"not exported" in data for data in members.values())

    target = Store(DatabaseConfig(url="sqlite:///" + str(tmp_path / "imported.db"), auto_migrate=True))
    await target.migrate()
    try:
        keyring = Keyring({"k2": b"\x09" * 32}, "k2")
        imported_files = Files(target, EncryptedBlobStore(FilesystemBlobStore(tmp_path / "imported"), keyring),
                               config.attachments)
        result = await import_record(target, imported_files, members.__getitem__, members)
        assert result["timelines"] == 3 and result["blobs"] == 1
        copy = Timelines(target).as_owner(OWNER)
        assert [(b.timeline_id, b.seq, b.state) for b in await copy.beats("c")] == [
            ("c", 1, "complete"), ("c-b1", 2, "pending"), ("c-b1", 3, "complete")]
        assert (await copy.get("c")).head_id == "c-b1"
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
