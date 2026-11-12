"""The Files API and file_id references, exercised with the official client."""
from __future__ import annotations

import base64
import json

import httpx
import pytest

openai = pytest.importorskip("openai")

from continuum_agent import AttachmentConfig, Completion  # noqa: E402
from tests.helpers import ScriptedModel  # noqa: E402
from tests.test_responses import ALICE, BOB, serving  # noqa: E402


def files_config(config, tmp_path):
    return config.model_copy(update={
        "attachments": AttachmentConfig(enabled=True,
                                        directory=str(tmp_path / "attachments"),
                                        max_bytes_per_file=1024)})


async def test_files_round_trip_and_file_id_input(config, tmp_path):
    model = ScriptedModel([Completion("read it")])
    async with serving(files_config(config, tmp_path), model) as (sdk, _, client_for, app):
        client = client_for()
        created = await client.files.create(
            file=("notes.txt", b"hello from a file", "text/plain"),
            purpose="user_data")
        assert created.id.startswith("file_") and created.bytes == 17
        assert created.filename == "notes.txt" and created.purpose == "user_data"
        retrieved = await client.files.retrieve(created.id)
        assert retrieved.id == created.id
        listing = await client.files.list(limit=10)
        assert [f.id for f in listing.data] == [created.id]
        response = await client.responses.create(
            model="continuum-local",
            input=[{"role": "user", "content": [
                {"type": "input_text", "text": "read this"},
                {"type": "input_file", "file_id": created.id}]}])
        assert response.status == "completed"
        assert "hello from a file" in json.dumps(model.calls[-1]["messages"])
        # Content is served with a non-renderable type and sniffing disabled.
        raw = await httpx.AsyncClient(transport=httpx.ASGITransport(app=app)).get(
            f"http://testserver/v1/files/{created.id}/content",
            headers={"authorization": f"Bearer {ALICE}"})
        assert raw.status_code == 200 and raw.content == b"hello from a file"
        assert raw.headers["content-type"] == "application/octet-stream"
        assert raw.headers["x-content-type-options"] == "nosniff"
        assert raw.headers["content-disposition"].startswith("attachment; filename=")


async def test_cross_owner_file_access_is_404(config, tmp_path):
    async with serving(files_config(config, tmp_path), ScriptedModel([])) as (_, _, client_for, _):
        alice = client_for(ALICE)
        bob = client_for(BOB)
        created = await alice.files.create(
            file=("secret.txt", b"alice only", "text/plain"), purpose="user_data")
        with pytest.raises(openai.NotFoundError):
            await bob.files.retrieve(created.id)
        with pytest.raises(openai.NotFoundError):
            await bob.files.content(created.id)


async def test_unknown_file_id_in_a_response_is_404(config, tmp_path):
    async with serving(files_config(config, tmp_path), ScriptedModel([])) as (_, _, client_for, _):
        client = client_for()
        with pytest.raises(openai.NotFoundError) as caught:
            await client.responses.create(
                model="continuum-local",
                input=[{"role": "user", "content": [
                    {"type": "input_text", "text": "read"},
                    {"type": "input_file", "file_id": "file_" + "0" * 32}]}])
        assert "file_not_found" in str(caught.value)


async def test_oversized_upload_is_413_and_leaves_nothing(config, tmp_path):
    async with serving(files_config(config, tmp_path), ScriptedModel([])) as (sdk, _, client_for, _):
        client = client_for()
        with pytest.raises(openai.APIStatusError) as caught:
            await client.files.create(
                file=("big.bin", b"x" * 4096, "application/octet-stream"),
                purpose="user_data")
        assert caught.value.status_code == 413
        assert await sdk.store.list_files("alice") == []
        assert not [p for p in (tmp_path / "attachments").rglob("*") if p.is_file()]


async def test_file_id_and_inline_are_the_same_idempotent_request(config, tmp_path):
    model = ScriptedModel([Completion("done")])
    async with serving(files_config(config, tmp_path), model) as (sdk, _, client_for, _):
        client = client_for()
        data = b"same payload"
        created = await client.files.create(
            file=("a.txt", data, "text/plain"), purpose="user_data")
        encoded = base64.b64encode(data).decode()
        first = await client.responses.create(
            model="continuum-local",
            input=[{"role": "user", "content": [
                {"type": "input_text", "text": "same"},
                {"type": "input_file", "file_id": created.id}]}],
            extra_headers={"Idempotency-Key": "k"})
        inline = await client.responses.create(
            model="continuum-local",
            input=[{"role": "user", "content": [
                {"type": "input_text", "text": "same"},
                {"type": "input_file", "file_data": f"data:text/plain;base64,{encoded}",
                 "filename": "a.txt"}]}],
            extra_headers={"Idempotency-Key": "k"})
        assert inline.id == first.id
        assert len(await sdk.store.list_files("alice")) == 1, "the replay stored nothing"
