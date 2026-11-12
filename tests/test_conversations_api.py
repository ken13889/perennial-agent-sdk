"""The Conversations API: create/retrieve/update/list, items, pagination, 405s."""
from __future__ import annotations

import json

import httpx
import pytest

openai = pytest.importorskip("openai")

from continuum_agent import AttachmentConfig, Completion, ToolResult  # noqa: E402
from tests.helpers import ScriptedModel, tool_completion  # noqa: E402
from tests.test_responses import ALICE, BOB, serving  # noqa: E402


def conversation_config(config, tmp_path):
    return config.model_copy(update={
        "attachments": AttachmentConfig(enabled=True,
                                        directory=str(tmp_path / "attachments"))})


async def test_conversation_create_retrieve_update_and_list(config):
    async with serving(config, ScriptedModel([])) as (_, _, client_for, _):
        client = client_for()
        created = await client.conversations.create(metadata={"topic": "one"})
        assert created.id.startswith("conv_") and created.object == "conversation"
        assert created.metadata == {"topic": "one"}
        retrieved = await client.conversations.retrieve(created.id)
        assert retrieved.id == created.id and retrieved.metadata == {"topic": "one"}
        updated = await client.conversations.update(created.id, metadata={"topic": "two"})
        assert updated.metadata == {"topic": "two"}
        second = await client.conversations.create(metadata={})
        assert second.id != created.id


async def test_conversations_extension_list_and_method_not_allowed(config):
    async with serving(config, ScriptedModel([])) as (_, _, client_for, app):
        client = client_for()
        first = await client.conversations.create(metadata={})
        await client.conversations.create(metadata={})
        raw = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                headers={"authorization": f"Bearer {ALICE}"})
        listing = await raw.get("http://testserver/v1/conversations?limit=1")
        assert listing.status_code == 200
        body = listing.json()
        assert body["object"] == "list" and len(body["data"]) == 1
        assert body["has_more"] is True
        assert (await raw.delete(
            f"http://testserver/v1/conversations/{first.id}")).status_code == 405
        assert (await raw.post(
            f"http://testserver/v1/conversations/{first.id}/items", json={})).status_code == 405
        await raw.aclose()


async def test_response_with_conversation_appends_and_items_walk(config):
    model = ScriptedModel([Completion(f"answer {i}") for i in range(6)])
    async with serving(config, model) as (_, _, client_for, _):
        client = client_for()
        conversation = await client.conversations.create(metadata={})
        for i in range(6):
            await client.responses.create(
                model="continuum-local", input=f"question {i}",
                extra_body={"conversation": conversation.id})
        items = [item async for item in client.conversations.items.list(
            conversation.id, order="asc", limit=3)]
        assert len(items) == 12  # six user messages and six assistant messages
        ids = [item.id for item in items]
        assert len(ids) == len(set(ids))
        backwards = [item async for item in client.conversations.items.list(
            conversation.id, order="desc", limit=3)]
        assert [item.id for item in backwards] == list(reversed(ids))
        assert any(item.type == "message" and item.role == "user" for item in items)
        assert any(item.type == "message" and item.role == "assistant" for item in items)


async def test_item_cursor_inside_a_multi_tool_message(config):
    async def command(args, context):
        return ToolResult("tool output")

    model = ScriptedModel([
        tool_completion("run_command", {"command": "one"}, "call-1"),
        tool_completion("run_command", {"command": "two"}, "call-2"),
        Completion("final")])
    async with serving(config, model, run_command=command) as (_, _, client_for, _):
        client = client_for()
        conversation = await client.conversations.create(metadata={})
        await client.responses.create(
            model="continuum-local", input="go",
            extra_body={"conversation": conversation.id})
        items = [item async for item in client.conversations.items.list(
            conversation.id, order="asc", limit=1)]
        kinds = [item.type for item in items]
        assert kinds.count("function_call") == 2
        assert kinds.count("function_call_output") == 2
        assert kinds.count("message") >= 2
        ids = [item.id for item in items]
        assert len(ids) == len(set(ids))


async def test_attachment_parts_expose_file_id_and_no_bytes(config, tmp_path):
    model = ScriptedModel([Completion("ok")])
    async with serving(conversation_config(config, tmp_path), model) as (_, _, client_for, _):
        client = client_for()
        conversation = await client.conversations.create(metadata={})
        upload = await client.files.create(
            file=("shot.png", b"\x89PNG\r\n\x1a\nDATA", "image/png"), purpose="user_data")
        await client.responses.create(
            model="continuum-local", input=[{"role": "user", "content": [
                {"type": "input_text", "text": "see"},
                {"type": "input_image", "file_id": upload.id}]}],
            extra_body={"conversation": conversation.id})
        items = [item async for item in client.conversations.items.list(
            conversation.id, order="asc")]
        user = next(item for item in items if item.type == "message" and item.role == "user")
        part = next(p for p in user.content if p.type == "input_image")
        assert part.file_id == upload.id
        assert "DATA" not in json.dumps(user.model_dump(), default=str)


async def test_cross_owner_conversations_are_404(config):
    async with serving(config, ScriptedModel([])) as (_, _, client_for, app):
        alice = client_for(ALICE)
        bob = client_for(BOB)
        conversation = await alice.conversations.create(metadata={})
        with pytest.raises(openai.NotFoundError):
            await bob.conversations.retrieve(conversation.id)
        with pytest.raises(openai.NotFoundError):
            await bob.conversations.update(conversation.id, metadata={})
        raw = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                headers={"authorization": f"Bearer {BOB}"})
        assert (await raw.get(
            f"http://testserver/v1/conversations/{conversation.id}/items")).status_code == 404
        await raw.aclose()
