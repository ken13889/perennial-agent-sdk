"""Attachment validation, storage, rendering, token accounting and lifecycle."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest

from continuum_agent import (
    AgentSDK,
    Attachment,
    AttachmentConfig,
    Completion,
    ConfigurationError,
    ProtocolError,
)
from continuum_agent.attachments import counting_view, token_estimate
from continuum_agent.responses import ResponsesConfig, ResponsesError, ResponsesService
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter

PNG = b"\x89PNG\r\n\x1a\n" + b"IMAGE-SENTINEL-" + b"x" * 64
PDF = b"%PDF-1.7\n" + b"pdf" * 10
TEXT = b"hello attachment"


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


async def test_unsupported_modality_becomes_a_placeholder_not_an_error(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    async with sdk_for(attached_config(config, tmp_path, modalities=("text",)), model) as sdk:
        await sdk.as_owner("owner").run(
            "c", "look", attachments=[Attachment(PNG, "image/png", "shot.png")])
    content = user_message(model)["content"]
    placeholder = next(part for part in content if part["type"] == "text"
                       and part is not content[0])
    assert "not viewable" in placeholder["text"]
    assert placeholder["text"].startswith("[attachment att_")


async def test_a_message_without_attachments_is_byte_identical(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    async with sdk_for(attached_config(config, tmp_path), model) as sdk:
        await sdk.as_owner("owner").run("c", "plain")
    assert user_message(model)["content"] == "plain"


@pytest.mark.parametrize("media_type,data", [
    ("image/png", b"not a png"),
    ("application/pdf", b"not a pdf"),
    ("text/plain", b"\xff\xfe broken"),
    ("application/zip", b"PK\x03\x04"),
])
async def test_validation_rejects_wrong_or_unsupported_content(config, tmp_path, media_type, data):
    model = ScriptedModel([Completion("done")])
    async with sdk_for(attached_config(config, tmp_path), model) as sdk:
        with pytest.raises(ValueError):
            await sdk.as_owner("owner").run(
                "c", "x", attachments=[Attachment(data, media_type)])


async def test_attachments_are_refused_when_disabled(config):
    model = ScriptedModel([Completion("done")])
    async with sdk_for(config, model) as sdk:
        with pytest.raises(ConfigurationError):
            await sdk.as_owner("owner").run(
                "c", "x", attachments=[Attachment(PNG, "image/png")])


async def test_the_same_file_twice_is_one_row_and_one_blob(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        await sdk.as_owner("owner").run(
            "c", "two",
            attachments=[Attachment(PNG, "image/png", "a.png"),
                         Attachment(PNG, "image/png", "b.png")])
        files = list((tmp_path / "attachments").rglob("*"))
        blobs = [path for path in files if path.is_file()]
        assert len(blobs) == 1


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


async def test_history_text_and_search_contain_a_placeholder_not_bytes(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        await sdk.as_owner("owner").run(
            "c", "look", attachments=[Attachment(PNG, "image/png", "shot.png")])
        messages = await sdk.store.read_messages("c")
        from continuum_agent.memory import transcript_text
        text = transcript_text(messages, include_reasoning=True)
        assert "[attachment att_" in text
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
        sdk.attachment_store._cache.clear()
        sdk.attachment_store._cache_bytes = 0
        sdk.attachment_store.blobs.get = broken
        result = await owner.run("c", "again")
        assert result.status == "paused" and result.reason == "attachment_unavailable"


async def test_attachment_ids_are_scoped_to_their_conversation(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        await sdk.as_owner("owner").run(
            "c", "look", attachments=[Attachment(PNG, "image/png")])
        message = (await sdk.store.read_messages("c"))[0]
        identifier = message.attachments[0]
        assert await sdk.store.attachments_for("other", [identifier]) == []
        assert await sdk.store.attachments_for("c", [identifier])


async def test_fork_reuses_the_blob_and_deletion_is_reference_counted(config, tmp_path):
    model = ScriptedModel([Completion("done"), Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        owner = sdk.as_owner("owner")
        await owner.run("source", "look", attachments=[Attachment(PNG, "image/png")])
        await owner.fork_conversation("source", "fork")
        await owner.delete_conversation("source")
        blobs = [path for path in (tmp_path / "attachments").rglob("*") if path.is_file()]
        assert blobs, "the fork still references the blob"
        # A run on the fork still loads the historical image.
        await owner.run("fork", "again")
        assert "data:image/png;base64," in json.dumps(model.calls[-1]["messages"])
        await owner.delete_conversation("fork")
        assert not [path for path in (tmp_path / "attachments").rglob("*")
                    if path.is_file()]


async def test_cache_never_serves_another_owners_file_name(config, tmp_path):
    model = ScriptedModel([Completion("done"), Completion("done")])
    cfg = attached_config(config, tmp_path, modalities=("text",))
    async with sdk_for(cfg, model) as sdk:
        await sdk.as_owner("alice").run(
            "a", "look", attachments=[Attachment(PNG, "image/png", "a-secret.png")])
        await sdk.as_owner("bob").run(
            "b", "look", attachments=[Attachment(PNG, "image/png", "b.png")])
    bob_prompt = json.dumps(model.calls[-1]["messages"])
    assert "b.png" in bob_prompt
    assert "a-secret.png" not in bob_prompt


async def test_a_refused_start_leaves_no_unreferenced_blob(config, tmp_path):
    model = ScriptedModel([Completion("done"), Completion("done")])
    cfg = attached_config(config, tmp_path)
    other = PNG + b"different"
    async with sdk_for(cfg, model) as sdk:
        owner = sdk.as_owner("owner")
        await owner.run("c", "first", request_id="rid",
                        attachments=[Attachment(PNG, "image/png", "a.png")])

        def blobs():
            return [path for path in (tmp_path / "attachments").rglob("*")
                    if path.is_file()]

        assert len(blobs()) == 1
        # The request ID is reused with different text; preparation writes a new blob,
        # then the start is refused. The fresh blob must be removed.
        with pytest.raises(ProtocolError):
            await owner.run("c", "second", request_id="rid",
                            attachments=[Attachment(other, "image/png", "b.png")])
        assert len(blobs()) == 1
        # Identical bytes are already referenced by the first run; a failed start must
        # not delete the blob another row still points at.
        with pytest.raises(ProtocolError):
            await owner.run("c", "third", request_id="rid",
                            attachments=[Attachment(PNG, "image/png", "a.png")])
        assert len(blobs()) == 1


async def test_responses_body_limit_warning_and_storage_failure(config, tmp_path, caplog):
    import logging

    model = ScriptedModel([Completion("done")])
    cfg = attached_config(config, tmp_path)
    async with sdk_for(cfg, model) as sdk:
        with caplog.at_level(logging.WARNING, logger="continuum_agent"):
            service = ResponsesService(sdk, ResponsesConfig(max_body_bytes=1_024))
        assert "responses_body_limit_too_small" in caplog.text

        def broken(*_args, **_kwargs):
            raise OSError("disk full")
        sdk.attachment_store.blobs.put = broken
        encoded = base64.b64encode(PNG).decode()
        body = {"model": "continuum-local", "input": [{
            "role": "user", "content": [
                {"type": "input_text", "text": "see"},
                {"type": "input_image", "image_url": f"data:image/png;base64,{encoded}"}]}]}
        from continuum_agent.responses import Principal
        with pytest.raises(ResponsesError) as error:
            await service.create(Principal("alice"), body)
        assert error.value.status == 503
        assert error.value.code == "attachment_storage_unavailable"
        assert await sdk.store.responses.unfinished() == []


def test_responses_parse_accepts_data_urls_and_refuses_remote_urls():
    service = ResponsesService.__new__(ResponsesService)
    service.config = ResponsesConfig(max_body_bytes=10_000_000)
    encoded = base64.b64encode(PNG).decode()
    text, attachments = service._input_text([{
        "role": "user", "content": [
            {"type": "input_text", "text": "see"},
            {"type": "input_image", "image_url": f"data:image/png;base64,{encoded}"}]}])
    assert text == "see" and len(attachments) == 1
    assert attachments[0].media_type == "image/png"
    with pytest.raises(Exception) as error:
        service._input_text([{"role": "user", "content": [
            {"type": "input_image", "image_url": "https://example.test/x.png"}]}])
    assert "does not fetch URLs" in str(error.value)
    with pytest.raises(ResponsesError):
        service._input_text([{"role": "user", "content": [
            {"type": "input_file", "file_id": "file-1"}]}])
    with pytest.raises(ResponsesError):
        service._input_text([{"role": "user", "content": [
            {"type": "input_image", "image_url": "data:image/png;base64,not*base64"}]}])
