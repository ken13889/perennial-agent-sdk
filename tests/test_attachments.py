"""Files of any type, owner-scoped storage, the handler hook, and rendering."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from pathlib import Path

import pytest

from perennial_agent import (
    AgentSDK,
    Attachment,
    AttachmentConfig,
    Completion,
    ConfigurationError,
    FileRef,
    ProtocolError,
    S3BlobStore,
)
from perennial_agent.attachments import AttachmentContext, counting_view, token_estimate
from perennial_agent.responses import ResponsesConfig, ResponsesService
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter, tool_completion
from tests.test_async_jobs import _stop_scheduler

PNG = b"\x89PNG\r\n\x1a\n" + b"IMAGE-SENTINEL-" + b"x" * 64
PDF = b"%PDF-1.7\n" + b"pdf" * 10
TEXT = b"hello attachment"
ZIP = b"PK\x03\x04" + b"zipdata"
DOCX = b"PK\x03\x04docx"
DOCX_MEDIA = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def attached_config(config, tmp_path: Path, *, modalities=("text", "image", "document"),
                    **overrides):
    values = dict(enabled=True, directory=str(tmp_path / "attachments"), image_tokens=1700)
    values.update(overrides)
    return config.model_copy(update={
        "attachments": AttachmentConfig(**values),
        "model": config.model.model_copy(update={
            "input_modalities": frozenset(modalities)})})


def sdk_for(config, model, **kwargs):
    return AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                    token_counter=TestCounter(), **kwargs)


def user_message(model, index=-1):
    return [message for message in model.calls[index]["messages"]
            if message["role"] == "user"][-1]


def blob_files(tmp_path):
    return [path for path in (tmp_path / "attachments").rglob("*") if path.is_file()]


async def test_image_is_rendered_as_a_data_url_when_the_endpoint_has_vision(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    async with sdk_for(attached_config(config, tmp_path), model) as sdk:
        await sdk.as_owner("owner").run(
            "c", "look", attachments=[Attachment(PNG, "image/png", "shot.png")])
    content = user_message(model)["content"]
    assert isinstance(content, list)
    assert content[0] == {"type": "text", "text": "look"}
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/png;base64,")


async def test_text_attachment_is_inlined_and_pdf_is_a_file_part(config, tmp_path):
    model = ScriptedModel([Completion("done"), Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        owner = sdk.as_owner("owner")
        await owner.run("c1", "read", attachments=[Attachment(TEXT, "text/plain", "a.txt")])
        await owner.run("c2", "pdf", attachments=[Attachment(PDF, "application/pdf", "a.pdf")])
    first = user_message(model, -2)["content"]
    assert any(part.get("text", "").endswith("hello attachment") for part in first
               if part["type"] == "text")
    second = user_message(model, -1)["content"]
    file_part = next(part for part in second if part["type"] == "file")
    assert file_part["file"]["filename"] == "a.pdf"
    assert file_part["file"]["file_data"].startswith("data:application/pdf;base64,")


@pytest.mark.parametrize("media_type,data", [
    ("application/zip", ZIP),
    (DOCX_MEDIA, DOCX),
    ("image/png", ZIP),          # a PNG-declared zip is not an image
    ("application/pdf", b"nope"),
    ("text/plain", b"\xff\xfe broken"),
])
async def test_unknown_or_mismatched_types_are_stored_as_other(config, tmp_path, media_type, data):
    model = ScriptedModel([Completion("done")])
    async with sdk_for(attached_config(config, tmp_path), model) as sdk:
        await sdk.as_owner("owner").run(
            "c", "see", attachments=[Attachment(data, media_type, "file.bin")])
        files = await sdk.store.list_files("owner")
    assert files[0]["kind"] == "other"
    content = user_message(model)["content"]
    notice = next(part for part in content if part["type"] == "text" and part is not content[0])
    assert notice["text"].startswith("[file file_")
    assert "was uploaded and is stored" in notice["text"]
    assert "no tool is available to open this file type" in notice["text"]
    assert "PK" not in json.dumps(model.calls[-1]["messages"])


async def test_unsupported_modality_becomes_a_placeholder_not_an_error(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    async with sdk_for(attached_config(config, tmp_path, modalities=("text",)), model) as sdk:
        await sdk.as_owner("owner").run(
            "c", "look", attachments=[Attachment(PNG, "image/png", "shot.png")])
    content = user_message(model)["content"]
    placeholder = next(part for part in content if part["type"] == "text"
                       and part is not content[0])
    assert "was uploaded and is stored" in placeholder["text"]
    assert "shot.png" in placeholder["text"]


async def test_a_message_without_attachments_is_byte_identical(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    async with sdk_for(attached_config(config, tmp_path), model) as sdk:
        await sdk.as_owner("owner").run("c", "plain")
    assert user_message(model)["content"] == "plain"


async def test_same_bytes_two_names_is_one_blob_and_two_rows(config, tmp_path):
    model = ScriptedModel([Completion("done"), Completion("done")])
    cfg = attached_config(config, tmp_path, modalities=("text",))
    async with sdk_for(cfg, model) as sdk:
        owner = sdk.as_owner("owner")
        await owner.run("c1", "one", attachments=[Attachment(PNG, "image/png", "a.png")])
        await owner.run("c2", "two", attachments=[Attachment(PNG, "image/png", "b.png")])
        files = await sdk.store.list_files("owner")
    assert len(files) == 2
    assert len({row["key"] for row in files}) == 1
    assert len(blob_files(tmp_path)) == 1
    first = json.dumps(model.calls[-2]["messages"])
    second = json.dumps(model.calls[-1]["messages"])
    assert "a.png" in first and "b.png" not in first
    assert "b.png" in second and "a.png" not in second


async def test_same_bytes_two_owners_is_two_blobs(config, tmp_path):
    model = ScriptedModel([Completion("done"), Completion("done")])
    cfg = attached_config(config, tmp_path, modalities=("text",))
    async with sdk_for(cfg, model) as sdk:
        await sdk.as_owner("alice").run(
            "a", "look", attachments=[Attachment(PNG, "image/png", "a-secret.png")])
        await sdk.as_owner("bob").run(
            "b", "look", attachments=[Attachment(PNG, "image/png", "b.png")])
        files = await sdk.store.list_files("alice")
        bob_files = await sdk.store.list_files("bob")
    assert files[0]["key"] != bob_files[0]["key"]
    assert len(blob_files(tmp_path)) == 2
    bob_prompt = json.dumps(model.calls[-1]["messages"])
    assert "b.png" in bob_prompt
    assert "a-secret.png" not in bob_prompt


async def test_file_ref_resolves_and_unknown_or_foreign_ref_is_refused(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path, modalities=("text",))
    async with sdk_for(cfg, model) as sdk:
        alice = sdk.as_owner("alice")
        uploaded = await alice.upload_file(
            TEXT, filename="a.txt", media_type="text/plain")
        with pytest.raises(ValueError, match="Unknown file"):
            await sdk.as_owner("bob").run(
                "b", "x", attachments=[FileRef(uploaded["id"])])
        await alice.run("a", "read", attachments=[FileRef(uploaded["id"])])
    assert "hello attachment" in json.dumps(model.calls[-1]["messages"])


async def test_handler_note_is_stored_rendered_and_called_once(config, tmp_path):
    model = ScriptedModel([tool_completion("run_command", {"command": "echo hi"}),
                           Completion("done"), Completion("done")])
    calls: list[AttachmentContext] = []

    async def handler(context):
        calls.append(context)
        return "sandbox path: /work/input.bin"

    cfg = attached_config(config, tmp_path, modalities=("text",),
                          handler_timeout_seconds=1.0)
    async with sdk_for(cfg, model, attachment_handler=handler) as sdk:
        owner = sdk.as_owner("owner")
        await owner.run("c", "see",
                        attachments=[Attachment(ZIP, "application/zip", "in.bin")])
        # A second run does not re-run the handler: the note is durable.
        await owner.run("c", "again")
        events = await sdk_events(sdk)
        assert len(calls) == 1
        prompt = json.dumps(model.calls[0]["messages"])
        assert "sandbox path: /work/input.bin" in prompt
        assert "attachment.handled" in events


async def sdk_events(sdk):
    from sqlalchemy import select

    from perennial_agent import schema as s
    rows = await sdk.store.call(
        lambda conn: [dict(r) for r in conn.execute(select(s.events)).mappings()],
        write=False)
    return {row["kind"] for row in rows}


async def test_handler_failure_and_timeout_never_fail_the_run_and_are_retried(config, tmp_path):
    model = ScriptedModel([Completion("done"), Completion("done"), Completion("done")])
    attempts = {"count": 0}

    async def failing(context):
        attempts["count"] += 1
        raise RuntimeError("boom")

    cfg = attached_config(config, tmp_path, modalities=("text",),
                          handler_max_attempts=2, handler_timeout_seconds=0.01)
    async with sdk_for(cfg, model, attachment_handler=failing) as sdk:
        owner = sdk.as_owner("owner")
        first = await owner.run("c", "see",
                                attachments=[Attachment(ZIP, "application/zip")])
        assert first.status == "completed"
        second = await owner.run("c", "again")
        assert second.status == "completed"
        # Two runs, max_attempts two: the handler is not called past the limit.
        third = await owner.run("c", "third")
        assert third.status == "completed"
    assert attempts["count"] == 2


async def test_handler_timeout_is_isolated(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    stuck = asyncio.Event()

    async def slow(context):
        await stuck.wait()
        return "never"

    cfg = attached_config(config, tmp_path, modalities=("text",),
                          handler_timeout_seconds=0.01)
    async with sdk_for(cfg, model, attachment_handler=slow) as sdk:
        result = await sdk.as_owner("owner").run(
            "c", "see", attachments=[Attachment(ZIP, "application/zip")])
    assert result.status == "completed"


async def test_handler_is_not_called_for_a_viewable_image(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    calls = []

    async def handler(context):
        calls.append(context)
        return "unused"

    cfg = attached_config(config, tmp_path)  # image modality is declared
    async with sdk_for(cfg, model, attachment_handler=handler) as sdk:
        await sdk.as_owner("owner").run(
            "c", "look", attachments=[Attachment(PNG, "image/png")])
    assert calls == []


async def test_spy_counter_never_receives_base64(config, tmp_path):
    seen: list[object] = []

    class SpyCounter(TestCounter):
        def count(self, messages, tools=None):
            seen.append(json.dumps(messages))
            return super().count(messages, tools)

    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with AgentSDK(cfg, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                        token_counter=SpyCounter()) as sdk:
        await sdk.as_owner("owner").run(
            "c", "look", attachments=[Attachment(PNG, "image/png")])
    assert seen
    assert all("base64" not in prompt and "IMAGE-SENTINEL" not in prompt for prompt in seen)


def test_token_estimate_uses_a_fixed_image_estimate_and_a_bounded_document_estimate():
    cfg = AttachmentConfig(image_tokens=1700, document_tokens_max=1000)
    data = base64.b64encode(b"x" * 8000).decode()
    prompt = [{"role": "user", "content": [
        {"type": "text", "text": "x"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        {"type": "file", "file": {"file_data": "data:application/pdf;base64," + data}}]}]
    assert token_estimate(prompt, cfg) == 1700 + 1000
    count_view = counting_view(prompt)
    assert count_view[0]["content"] == "x\n[image attachment]\n[document attachment]"


async def test_history_text_contains_a_notice_not_bytes(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        await sdk.as_owner("owner").run(
            "c", "look", attachments=[Attachment(PNG, "image/png", "shot.png")])
        messages = await sdk.store.read_messages("c")
        from perennial_agent.memory import transcript_text
        text = transcript_text(messages, include_reasoning=True)
        assert "[attachment file_" in text
        assert "IMAGE-SENTINEL" not in text
        rows = await sdk.store.attachments_for("c", messages[0].attachments)
        assert rows and rows[0]["media_type"] == "image/png"


async def test_a_missing_blob_pauses_with_attachment_unavailable(config, tmp_path):
    model = ScriptedModel([Completion("done"), Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        owner = sdk.as_owner("owner")
        await owner.run("c", "look", attachments=[Attachment(PNG, "image/png")])

        def broken(_key):
            raise FileNotFoundError("missing")
        sdk.attachment_store.blobs.get = broken
        result = await owner.run("c", "again")
        assert result.status == "paused" and result.reason == "attachment_unavailable"


async def test_file_rows_are_owner_scoped(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        await sdk.as_owner("owner").run(
            "c", "look", attachments=[Attachment(PNG, "image/png")])
        message = (await sdk.store.read_messages("c"))[0]
        identifier = message.attachments[0]
        assert await sdk.store.attachments_for("other", [identifier]) == []
        assert await sdk.store.attachments_for("c", [identifier])


async def test_deleting_a_conversation_removes_unreferenced_files(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        owner = sdk.as_owner("owner")
        await owner.run("c", "look", attachments=[Attachment(PNG, "image/png")])
        assert blob_files(tmp_path)
        await owner.delete_conversation("c")
        assert await sdk.store.list_files("owner") == []
        assert not blob_files(tmp_path)


async def test_max_total_bytes_per_owner_refuses_the_crossing_upload(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path, max_total_bytes_per_owner=len(PNG) + 10)
    async with sdk_for(cfg, model) as sdk:
        owner = sdk.as_owner("owner")
        await owner.run("c", "one", attachments=[Attachment(PNG, "image/png")])
        assert len(blob_files(tmp_path)) == 1
        with pytest.raises(ValueError, match="quota"):
            await owner.run("c2", "two", attachments=[Attachment(PNG + b"x", "image/png")])
        # The pre-check refuses before the blob is written.
        assert len(blob_files(tmp_path)) == 1
        assert len(await sdk.store.list_files("owner")) == 1


def test_backend_selection(monkeypatch, config):
    # Without a host store (``attachment_store=``) the environment picks the backend.
    monkeypatch.setenv("PERENNIAL_ATTACHMENTS_BACKEND", "nonsense")
    with pytest.raises(ConfigurationError):
        AgentSDK(config)
    monkeypatch.setenv("PERENNIAL_ATTACHMENTS_BACKEND", "s3")
    monkeypatch.delenv("PERENNIAL_ATTACHMENTS_S3_BUCKET", raising=False)
    with pytest.raises(ConfigurationError):
        AgentSDK(config)


class FakeS3:
    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.metadata: dict[str, dict[str, str]] = {}

    def put_object(self, *, Bucket, Key, Body, ChecksumSHA256=None, Metadata=None):
        self.objects[Key] = Body
        self.metadata[Key] = dict(Metadata or {})

    def upload_file(self, path, bucket, key, ExtraArgs=None):
        self.objects[key] = Path(path).read_bytes()
        self.metadata[key] = dict((ExtraArgs or {}).get("Metadata") or {})

    def get_object(self, *, Bucket, Key, Range=None):
        data = self.objects[Key]
        if Range is not None:
            assert Range.startswith("bytes=") and Range.endswith("-")
            data = data[int(Range[6:-1]):]

        class Body:
            def read(self, size=-1):
                nonlocal data
                if size < 0:
                    chunk, data = data, b""
                else:
                    chunk, data = data[:size], data[size:]
                return chunk

            def close(self):
                pass

        return {"Body": Body(), "Metadata": self.metadata.get(Key, {})}

    def delete_object(self, *, Bucket, Key):
        self.objects.pop(Key, None)


def test_s3_backend_stores_reads_and_deletes(tmp_path):
    client = FakeS3()
    store = S3BlobStore("bucket", prefix="p", client=client)
    store.put("k", b"hello")
    assert store.get("k") == b"hello"
    assert list(store.iter_bytes("k")) == [b"hello"]
    target = tmp_path / "large"
    target.write_bytes(b"x" * 100)
    store.put_file("large", target)
    assert store.get("large") == b"x" * 100
    store.delete("k")
    assert "p/k" not in client.objects


def test_s3_backend_detects_a_damaged_object_whole_or_streamed(tmp_path):
    from perennial_agent.blobcrypt import BlobIntegrityError
    client = FakeS3()
    store = S3BlobStore("bucket", client=client)
    store.put("small", b"hello")
    big = tmp_path / "big"
    big.write_bytes(b"x" * 100)
    store.put_file("big", big)
    for key in ("small", "big"):
        client.objects[key] = b"Z" + client.objects[key][1:]
        with pytest.raises(BlobIntegrityError):
            store.get(key)
        with pytest.raises(BlobIntegrityError):
            list(store.iter_bytes(key, 16))
        # A range from the middle cannot be checked against the whole digest.
        assert list(store.iter_bytes(key, 16, start=1))


def test_s3_backend_ignores_the_checksum_a_server_reports_for_a_multipart_object(tmp_path):
    """Garage reports a composite checksum without S3's "-N" suffix. The SDK does not read it."""
    client = FakeS3()
    original = client.get_object

    def get_object(**kwargs):
        response = original(**kwargs)
        response["ChecksumSHA256"] = "bm90IHRoZSB3aG9sZS1vYmplY3Qgc2hhMjU2"
        response["ETag"] = '"abc-3"'
        return response
    client.get_object = get_object
    store = S3BlobStore("bucket", client=client)
    big = tmp_path / "big"
    big.write_bytes(b"x" * 100)
    store.put_file("big", big)
    assert store.get("big") == b"x" * 100


def test_s3_backend_builds_a_client_that_leaves_response_checksums_to_the_sdk(monkeypatch):
    import sys
    import types
    seen = {}
    fake = types.ModuleType("boto3")
    fake.client = lambda *args, **kwargs: seen.update(kwargs) or object()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "boto3", fake)
    S3BlobStore("bucket", endpoint_url="http://s3.test")
    assert seen["config"].response_checksum_validation == "when_required"


async def test_upload_file_python_api_and_pagination(config, tmp_path):
    model = ScriptedModel([])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        owner = sdk.as_owner("owner")
        first = await owner.upload_file(b"one", filename="one.txt", media_type="text/plain")
        second = await owner.upload_file(b"two", filename="two.txt", media_type="text/plain")
        assert (await owner.get_file(first["id"]))["filename"] == "one.txt"
        assert await owner.read_file(first["id"]) == b"one"
        page = await owner.list_files(limit=1)
        assert len(page) == 1 and page[0]["id"] == second["id"]
        next_page = await owner.list_files(limit=1, after=page[0]["id"])
        assert next_page[0]["id"] == first["id"]
        with pytest.raises(ValueError, match="Unknown file"):
            await sdk.as_owner("other").get_file(first["id"])


async def test_a_refused_start_leaves_no_unreferenced_file(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path)
    other = PNG + b"different"
    async with sdk_for(cfg, model) as sdk:
        owner = sdk.as_owner("owner")
        await owner.run("c", "first", request_id="rid",
                        attachments=[Attachment(PNG, "image/png", "a.png")])
        assert len(blob_files(tmp_path)) == 1
        with pytest.raises(ProtocolError):
            await owner.run("c", "second", request_id="rid",
                            attachments=[Attachment(other, "image/png", "b.png")])
        assert len(blob_files(tmp_path)) == 1
        assert len(await sdk.store.list_files("owner")) == 1


async def test_responses_inline_upload_creates_a_file_row(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        service = ResponsesService(sdk, ResponsesConfig())
        from perennial_agent.responses import Principal
        encoded = base64.b64encode(PNG).decode()
        body = {"model": "perennial-local", "input": [{
            "role": "user", "content": [
                {"type": "input_text", "text": "see"},
                {"type": "input_image", "image_url": f"data:image/png;base64,{encoded}"}]}]}
        await service.create(Principal("owner"), body)
        assert len(await sdk.store.list_files("owner")) == 1


async def test_unviewable_attachment_is_never_read_for_generation(config, tmp_path):
    model = ScriptedModel([Completion("one"), tool_completion("run_command", {"command": "x"}),
                           Completion("two"), Completion("three")])
    reads = {"count": 0}
    cfg = attached_config(config, tmp_path, modalities=("text",))

    async def command(args, context):
        return "ok"

    async with sdk_for(cfg, model, run_command=command) as sdk:
        original = sdk.attachment_store.read

        async def counting(key, sha):
            reads["count"] += 1
            return await original(key, sha)

        sdk.attachment_store.read = counting
        owner = sdk.as_owner("owner")
        await owner.run("c", "see", attachments=[Attachment(ZIP, "application/zip", "big.bin")])
        await owner.run("c", "again")
    assert reads["count"] == 0, "an unviewable file must need metadata only"


async def test_missing_blob_for_an_unviewable_file_does_not_pause(config, tmp_path):
    model = ScriptedModel([Completion("one"), Completion("two")])
    cfg = attached_config(config, tmp_path, modalities=("text",))
    async with sdk_for(cfg, model) as sdk:
        owner = sdk.as_owner("owner")
        await owner.run("c", "see", attachments=[Attachment(ZIP, "application/zip", "z.bin")])

        def broken(_key):
            raise FileNotFoundError("missing")
        sdk.attachment_store.blobs.get = broken
        result = await owner.run("c", "again")
    assert result.status == "completed"


async def test_handler_returning_none_is_an_answer_not_a_retry(config, tmp_path):
    model = ScriptedModel([Completion("one"), Completion("two"), Completion("three")])
    calls = {"count": 0}

    async def handler(context):
        calls["count"] += 1
        return None

    cfg = attached_config(config, tmp_path, modalities=("text",),
                          handler_max_attempts=5)
    async with sdk_for(cfg, model, attachment_handler=handler) as sdk:
        owner = sdk.as_owner("owner")
        await owner.run("c", "turn 0", attachments=[Attachment(ZIP, "application/zip")])
        await owner.run("c", "turn 1")
        await owner.run("c", "turn 2")
    assert calls["count"] == 1


async def test_concurrent_put_file_for_one_key_is_intact(tmp_path):
    import asyncio

    from perennial_agent import FilesystemBlobStore

    store = FilesystemBlobStore(tmp_path / "blobs")
    payload = b"same-bytes" * 10_000
    sources = []
    for index in range(4):
        path = tmp_path / f"source-{index}"
        path.write_bytes(payload)
        sources.append(path)
    await asyncio.gather(*(asyncio.to_thread(store.put_file, "owner/sha", path)
                           for path in sources))
    assert store.get("owner/sha") == payload


async def test_the_per_key_lock_table_does_not_grow(tmp_path):
    import asyncio

    from perennial_agent import FilesystemBlobStore

    store = FilesystemBlobStore(tmp_path / "blobs")
    for index in range(50):
        path = tmp_path / f"payload-{index}"
        path.write_bytes(f"payload {index}".encode())
        await asyncio.to_thread(store.put_file, f"owner/{index}", path)
    # Every entry is released when its writer finishes, so nothing accumulates.
    assert store.lock_count == 0
    concurrent = [asyncio.to_thread(store.put_file, "owner/shared",
                                    tmp_path / "payload-0") for _ in range(8)]
    await asyncio.gather(*concurrent)
    assert store.lock_count == 0


async def test_a_refused_upload_and_a_concurrent_upload_of_the_same_bytes_are_safe(
        config, tmp_path):
    """Deleting one uploader's row never removes a blob another row still uses."""
    import asyncio

    model = ScriptedModel([])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk, sdk_for(cfg, ScriptedModel([])) as other:
        # The second instance is a separate SDK over the same database, which models a
        # second server process.
        payload = b"truly identical bytes"

        async def uploader():
            return await other.as_owner("owner").upload_file(
                payload, filename="b.bin", media_type="application/octet-stream")

        task = asyncio.create_task(uploader())
        uploaded = await sdk.as_owner("owner").upload_file(
            payload, filename="a.bin", media_type="application/octet-stream")
        await task
        key = (await sdk.store.get_file(uploaded["id"], "owner"))["key"]
        from perennial_agent.attachments import owner_prefix
        digest = hashlib.sha256(payload).hexdigest()
        assert key == sdk.files.keyring.blob_name(owner_prefix("owner"), digest) and digest not in key
        await sdk._delete_uploaded_files([uploaded["id"]])
        assert await sdk.store.key_referenced(key) is True
        assert sdk.attachment_store.blobs.get(key) == payload


async def test_the_blob_guard_serializes_operations_on_one_key(config, tmp_path):
    """The guard is a database lock, so a second operation cannot enter early."""
    import asyncio
    import threading

    model = ScriptedModel([])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        order: list[tuple[str, str]] = []
        first_entered = threading.Event()
        second_entered = threading.Event()

        def first(conn):
            order.append(("start", "first"))
            first_entered.set()
            # True only if the guard failed and the second operation got in.
            overlap = second_entered.wait(1.0)
            order.append(("end", "first"))
            assert overlap is False, "the blob guard did not serialize one key"
            return 1

        def second(conn):
            order.append(("start", "second"))
            second_entered.set()
            order.append(("end", "second"))
            return 2

        held = asyncio.create_task(sdk.store.blob_guard("owner/key", first))
        # The second operation is only started once the first definitely holds the
        # guard; otherwise which one wins would be a scheduling race.
        await asyncio.to_thread(first_entered.wait, 10)
        second_task = asyncio.create_task(sdk.store.blob_guard("owner/key", second))
        results = await asyncio.gather(held, second_task)
        assert results == [1, 2]
        assert order == [("start", "first"), ("end", "first"),
                         ("start", "second"), ("end", "second")]


async def test_a_refused_request_leaves_no_file_row_or_blob(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        owner = sdk.as_owner("owner")
        await owner.run("c", "first", request_id="rid",
                        attachments=[Attachment(PNG, "image/png", "a.png")])
        with pytest.raises(ProtocolError):
            await owner.run("c", "again", request_id="rid",
                            attachments=[Attachment(PNG + b"x", "image/png", "b.png")])
        assert len(await sdk.store.list_files("owner")) == 1
        assert len(blob_files(tmp_path)) == 1




async def test_a_slow_blob_write_does_not_stall_the_database(config, tmp_path):
    """A blob write runs with no transaction open and no worker slot held."""
    import asyncio
    import threading

    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        original = sdk.attachment_store.blobs.put_file
        entered = threading.Event()
        release = threading.Event()
        slow_key: dict[str, str] = {}

        def slow_for_first(key, path):
            if not slow_key:
                slow_key["key"] = key
            if key == slow_key["key"]:
                entered.set()
                # Never released until the assertions below have passed.
                assert release.wait(30), "the slow write was never released"
            original(key, path)

        sdk.attachment_store.blobs.put_file = slow_for_first
        slow = asyncio.create_task(sdk.as_owner("alice").upload_file(
            b"first payload", filename="a.bin", media_type="application/octet-stream"))
        # The write has started: the pending row is committed and no transaction is open.
        assert await asyncio.to_thread(entered.wait, 10)
        # An unrelated owner's run must not queue behind the transfer.
        result = await asyncio.wait_for(sdk.as_owner("bob").run("other", "hello"), 10)
        assert result.status == "completed"
        # Another upload of different bytes must also complete while the first is stuck.
        other = await asyncio.wait_for(sdk.as_owner("alice").upload_file(
            b"second payload", filename="b.bin", media_type="application/octet-stream"), 10)
        assert (await sdk.as_owner("alice").get_file(other["id"]))["filename"] == "b.bin"
        # The first upload is still invisible while pending.
        files = await sdk.as_owner("alice").list_files()
        assert sorted(file["filename"] for file in files) == ["b.bin"]
        release.set()
        first = await asyncio.wait_for(slow, 10)
        assert (await sdk.as_owner("alice").get_file(first["id"]))["filename"] == "a.bin"


async def test_two_concurrent_uploads_of_identical_bytes_both_succeed(config, tmp_path):
    """Neither upload holds a lock across the transfer, so neither can time out."""
    import asyncio
    import threading

    model = ScriptedModel([])
    cfg = attached_config(config, tmp_path)
    payload = b"identical payload"
    async with sdk_for(cfg, model) as sdk, sdk_for(cfg, ScriptedModel([])) as other:
        both_entered = threading.Event()
        seen = {"count": 0}
        guard = threading.Lock()

        def blocking_factory(store):
            original = store.blobs.put_file

            def put(key, path):
                with guard:
                    seen["count"] += 1
                    if seen["count"] == 2:
                        both_entered.set()
                # If either upload held a database lock across its transfer, the other
                # could not have inserted its pending row and this barrier would never
                # open; the assertion below would then fail rather than hang.
                assert both_entered.wait(30), "the uploads did not both reach the write"
                original(key, path)
            return put

        sdk.attachment_store.blobs.put_file = blocking_factory(sdk.attachment_store)
        other.attachment_store.blobs.put_file = blocking_factory(other.attachment_store)
        results = await asyncio.wait_for(asyncio.gather(
            sdk.as_owner("owner").upload_file(
                payload, filename="a.bin", media_type="application/octet-stream"),
            other.as_owner("owner").upload_file(
                payload, filename="b.bin", media_type="application/octet-stream")), 30)
        assert sorted(row["filename"] for row in results) == ["a.bin", "b.bin"]
        key = (await sdk.store.get_file(results[0]["id"], "owner"))["key"]
        assert sdk.attachment_store.blobs.get(key) == payload


async def test_cleanup_racing_a_pending_upload_keeps_the_blob(config, tmp_path):
    import asyncio
    import threading

    from perennial_agent import schema as s

    model = ScriptedModel([])
    cfg = attached_config(config, tmp_path)
    payload = b"racing payload"
    async with sdk_for(cfg, model) as sdk:
        original = sdk.attachment_store.blobs.put_file
        entered = threading.Event()
        release = threading.Event()
        deleted: list[str] = []
        sdk.attachment_store.blobs.delete = deleted.append

        def slow(key, path):
            entered.set()
            assert release.wait(30)
            original(key, path)

        sdk.attachment_store.blobs.put_file = slow
        task = asyncio.create_task(sdk.as_owner("owner").upload_file(
            payload, filename="a.bin", media_type="application/octet-stream"))
        assert await asyncio.to_thread(entered.wait, 10)
        row = await sdk.store.call(lambda conn: dict(conn.execute(
            s.files.select().where(s.files.c.state == "pending")).mappings().one()),
            write=False)
        key = row["key"]
        # A pending row is invisible everywhere a client can see.
        assert await sdk.as_owner("owner").list_files() == []
        with pytest.raises(ValueError, match="Unknown file"):
            await sdk.as_owner("owner").get_file(row["id"])
        # Cleanup sees the pending row as a reference and must not delete the blob.
        assert await sdk._remove_blob_if_unreferenced(key) is False
        assert deleted == []
        release.set()
        uploaded = await asyncio.wait_for(task, 10)
        assert (await sdk.as_owner("owner").get_file(uploaded["id"]))["filename"] == "a.bin"
        assert await sdk.store.key_referenced(key) is True


async def test_a_crashed_pending_upload_is_collected_after_the_grace_period(config, tmp_path):
    from sqlalchemy import update

    from perennial_agent import schema as s
    from perennial_agent.attachments import owner_prefix

    model = ScriptedModel([])
    cfg = attached_config(config, tmp_path, pending_grace_seconds=60)
    async with sdk_for(cfg, model) as sdk:
        await _stop_scheduler(sdk)
        sha = "a" * 64
        key = sdk.files.keyring.blob_name(owner_prefix("owner"), sha)
        crashed = await sdk.store.create_pending_file(
            owner_id="owner", kind="other", media_type="application/zip",
            filename="crashed.bin", purpose="user_data", sha256=sha, key=key,
            byte_size=7)
        sdk.attachment_store.blobs.put(key, b"content")
        await sdk.store.call(lambda conn: conn.execute(
            update(s.files).where(s.files.c.id == crashed["id"]).values(created_at=1)))
        # The grace period has passed, so the crashed row is collected.
        assert await sdk._sweep_stale_uploads() == 1
        assert blob_files(tmp_path) == []
        assert await sdk.store.get_file(crashed["id"], "owner") is None
        assert await sdk.store.key_referenced(key) is False

        # A pending row whose bytes a ready row also uses is collected without the blob.
        ready = await sdk.store.call(lambda conn: sdk.store.create_file_row(
            conn, owner_id="owner", kind="other", media_type="application/zip",
            filename="ready.bin", purpose="user_data", sha256=sha, key=key,
            byte_size=7, state="ready"))
        stale = await sdk.store.create_pending_file(
            owner_id="owner", kind="other", media_type="application/zip",
            filename="stale.bin", purpose="user_data", sha256=sha, key=key,
            byte_size=7)
        sdk.attachment_store.blobs.put(key, b"content")
        await sdk.store.call(lambda conn: conn.execute(
            update(s.files).where(s.files.c.id == stale["id"]).values(created_at=1)))
        assert await sdk._sweep_stale_uploads() == 1
        assert await sdk.store.key_referenced(key) is True
        assert sdk.attachment_store.blobs.get(key) == b"content"
        assert (await sdk.store.get_file(ready["id"], "owner"))["filename"] == "ready.bin"


async def test_stale_scan_does_not_remove_upload_that_became_ready(config, tmp_path, monkeypatch):
    cfg = attached_config(config, tmp_path, pending_grace_seconds=60)
    async with sdk_for(cfg, ScriptedModel([])) as sdk:
        await _stop_scheduler(sdk)
        row = await sdk.store.create_pending_file(
            owner_id="owner", kind="other", media_type="application/octet-stream",
            filename=None, purpose="user_data", sha256="a" * 64, key="owner/stale",
            byte_size=4, created_at=1)
        sdk.attachment_store.blobs.put(row["key"], b"data")
        scan = sdk.store.stale_pending_files

        async def promote(*args, **kwargs):
            # The scan observes the row as pending, and the upload marks it ready before
            # cleanup collects it. The scheduler is stopped so this promotion is the only one.
            rows = await scan(*args, **kwargs)
            assert rows == [{"id": row["id"], "key": row["key"]}]
            assert await sdk.store.mark_file_ready(row["id"])
            return rows

        monkeypatch.setattr(sdk.store, "stale_pending_files", promote)
        assert await sdk.files.sweep_stale_uploads() == 0
        assert await sdk.store.get_file(row["id"], "owner") is not None
        assert sdk.attachment_store.blobs.get(row["key"]) == b"data"


async def test_adopt_old_file_is_not_stale_while_uploading(config, tmp_path):
    import threading

    cfg = attached_config(config, tmp_path, pending_grace_seconds=60)
    async with sdk_for(cfg, ScriptedModel([])) as sdk:
        await _stop_scheduler(sdk)
        entered, release = threading.Event(), threading.Event()
        original = sdk.attachment_store.blobs.put_file

        def blocked(key, path):
            entered.set()
            assert release.wait(10)
            original(key, path)

        sdk.attachment_store.blobs.put_file = blocked
        task = asyncio.create_task(sdk.files.as_owner("owner").adopt(
            b"old content", file_id="old-file", media_type="application/octet-stream", created_at=1))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            assert await sdk.files.sweep_stale_uploads() == 0
        finally:
            release.set()
        row = await asyncio.wait_for(task, 10)
        assert row["created_at"] == 1
        assert (await sdk.store.get_file(row["id"], "owner"))["created_at"] == 1
        assert await sdk.files.as_owner("owner").read(row["id"]) == b"old content"


@pytest.mark.parametrize("refused", [False, True])
async def test_failed_file_cleanup_is_retried(config, tmp_path, monkeypatch, refused):
    cfg = attached_config(config, tmp_path, pending_grace_seconds=60)
    async with sdk_for(cfg, ScriptedModel([])) as sdk:
        await _stop_scheduler(sdk)
        row = await sdk.files.as_owner("owner").upload(b"content", media_type="application/octet-stream")
        original = sdk.attachment_store.blobs.delete

        def fail(key):
            raise OSError("storage unavailable")

        monkeypatch.setattr(sdk.attachment_store.blobs, "delete", fail)
        if refused:
            await sdk.files._discard_uploads([row["id"]])
        else:
            from sqlalchemy import update

            from perennial_agent import schema as s
            await sdk.store.call(lambda conn: conn.execute(update(s.files).where(
                s.files.c.id == row["id"]).values(state="pending", created_at=1)))
            assert await sdk.files.sweep_stale_uploads() == 0
        assert len(await sdk.store.stale_pending_files(60)) == 1
        monkeypatch.setattr(sdk.attachment_store.blobs, "delete", original)
        assert await sdk.files.sweep_stale_uploads() == 1
        assert not blob_files(tmp_path)


async def test_cancelled_spool_waits_for_worker_and_removes_plaintext(config, tmp_path, monkeypatch):
    import tempfile
    import threading

    import perennial_agent.files as files_module

    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spool_dir))
    entered, release = threading.Event(), threading.Event()
    original = files_module.spool

    def blocked(*args):
        entered.set()
        assert release.wait(10)
        return original(*args)

    monkeypatch.setattr(files_module, "spool", blocked)
    async with sdk_for(attached_config(config, tmp_path), ScriptedModel([])) as sdk:
        task = asyncio.create_task(sdk.files.as_owner("owner").upload(
            b"private", media_type="application/octet-stream"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            task.cancel()
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert list(spool_dir.iterdir()) == []


async def test_cancelled_blob_write_keeps_spool_until_worker_finishes(config, tmp_path):
    import threading

    entered, release = threading.Event(), threading.Event()
    async with sdk_for(attached_config(config, tmp_path), ScriptedModel([])) as sdk:
        original = sdk.attachment_store.blobs.put_file

        def blocked(key, path):
            entered.set()
            assert release.wait(10)
            assert Path(path).exists()
            original(key, path)

        sdk.attachment_store.blobs.put_file = blocked
        task = asyncio.create_task(sdk.files.as_owner("owner").upload(
            b"private", media_type="application/octet-stream"))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_cancelled_ready_commit_does_not_leave_a_published_upload(config, tmp_path, monkeypatch):
    from perennial_agent.blob_lifecycle import _cleanup_tasks

    async with sdk_for(attached_config(config, tmp_path), ScriptedModel([])) as sdk:
        committed = asyncio.Event()
        original = sdk.store.mark_file_ready

        async def blocked(*args, **kwargs):
            result = await original(*args, **kwargs)
            committed.set()
            await asyncio.Event().wait()
            return result

        monkeypatch.setattr(sdk.store, "mark_file_ready", blocked)
        task = asyncio.create_task(sdk.files.as_owner("owner").upload(
            b"private", media_type="application/octet-stream"))
        await asyncio.wait_for(committed.wait(), 10)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.gather(*list(_cleanup_tasks))
        assert await sdk.store.list_files("owner") == []
        assert blob_files(tmp_path) == []


@pytest.mark.parametrize("use_path", [False, True])
async def test_oversized_upload_is_rejected_before_spooling(config, tmp_path, monkeypatch, use_path):
    import perennial_agent.files as files_module

    def unexpected(*args):
        raise AssertionError("oversized upload was spooled")

    monkeypatch.setattr(files_module, "spool", unexpected)
    path = tmp_path / "large.bin"
    path.write_bytes(b"x" * 1025)
    async with sdk_for(attached_config(config, tmp_path, max_bytes_per_file=1024), ScriptedModel([])) as sdk:
        with pytest.raises(ValueError, match="at most 1024 bytes"):
            await sdk.files.as_owner("owner").upload(
                None if use_path else b"x" * 1025, path=str(path) if use_path else None,
                media_type="application/octet-stream")


def test_spool_caps_file_that_grows_after_size_check(tmp_path, monkeypatch):
    import tempfile

    from perennial_agent.attachments import spool

    spool_dir = tmp_path / "spool"
    spool_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(spool_dir))
    path = tmp_path / "growing.bin"
    path.write_bytes(b"x" * 1025)
    with pytest.raises(ValueError, match="at most 1024 bytes"):
        spool(None, path, 1024)
    assert list(spool_dir.iterdir()) == []
