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


async def _append_pairs(sdk, conversation_id: str, count: int) -> None:
    def append(conn):
        for index in range(count):
            sdk.store._append(conn, conversation_id, role="user",
                              content=f"user {index}")
            sdk.store._append(conn, conversation_id, role="assistant",
                              content=f"assistant {index}")
    await sdk.store.call(append)


async def test_a_250_message_walk_yields_every_item_once_in_both_orders(config):
    async with serving(config, ScriptedModel([])) as (sdk, _, client_for, _):
        client = client_for()
        await sdk.as_owner("alice").create_conversation("walk")
        await _append_pairs(sdk, "walk", 125)

        async def walk(order):
            seen = []
            after = None
            while True:
                kwargs = {"limit": 17, "order": order}
                if after is not None:
                    kwargs["after"] = after
                page = await client.conversations.items.list("walk", **kwargs)
                appeared = [item.id for item in page.data]
                if not appeared:
                    break
                seen.extend(appeared)
                after = appeared[-1]
            return seen

        forward = await walk("asc")
        backward = await walk("desc")
        assert len(forward) == 250 and len(set(forward)) == 250
        assert len(backward) == 250 and len(set(backward)) == 250
        assert forward == list(reversed(backward))


async def test_pages_span_hot_cold_and_inherited_history(config):
    from tests.test_archive import Blobs, age

    blobs = Blobs()
    model = ScriptedModel([Completion("parent answer")])
    async with serving(config, model, archive_store=blobs) as (sdk, _, client_for, _):
        client = client_for()
        alice = sdk.as_owner("alice")
        await alice.run("parent", "parent question")
        await _append_pairs(sdk, "parent", 6)          # messages 3..14
        await age(sdk.store, "parent", 6)
        await sdk.archive.archive("parent", "messages")
        await alice.fork_conversation("parent", "child")   # branch at the tip
        await _append_pairs(sdk, "child", 3)           # its own messages

        seen = []
        after = None
        while True:
            kwargs = {"limit": 5, "order": "asc"}
            if after is not None:
                kwargs["after"] = after
            page = await client.conversations.items.list("child", **kwargs)
            if not page.data:
                break
            seen.extend(item.id for item in page.data)
            after = page.data[-1].id
        total = int((await sdk.store.conversation("child"))["next_message_id"]) - 1
        assert len(seen) == len(set(seen))
        # Every inherited message that produced an item plus the branch's own shows up.
        assert len(seen) >= total
        assert any(item for item in seen)


async def test_has_more_is_false_on_an_exact_last_page(config):
    async with serving(config, ScriptedModel([])) as (_, _, client_for, app):
        client = client_for()
        await client.conversations.create(metadata={})
        await client.conversations.create(metadata={})
        raw = httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                headers={"authorization": f"Bearer {ALICE}"})
        page = await raw.get("http://testserver/v1/conversations?limit=2")
        body = page.json()
        assert len(body["data"]) == 2
        assert body["has_more"] is False, "an exact last page must not claim more"
        await raw.aclose()


async def test_two_concurrent_appends_never_collide_or_500(config):
    import asyncio

    model = ScriptedModel([Completion("one"), Completion("two")])
    async with serving(config, model) as (sdk, _, client_for, _):
        client = client_for()
        conversation = await client.conversations.create(metadata={})
        results = await asyncio.gather(
            client.responses.create(model="continuum-local", input="a",
                                    extra_body={"conversation": conversation.id}),
            client.responses.create(model="continuum-local", input="b",
                                    extra_body={"conversation": conversation.id}),
            return_exceptions=True)
        succeeded = [r for r in results if not isinstance(r, BaseException)]
        refused = [r for r in results if isinstance(r, BaseException)]
        assert succeeded, results
        # A loser is a clean 409 (the conversation admits one live run); never a 500.
        for error in refused:
            assert error.status_code == 409, error
        sequences = [(await sdk.store.responses.get(result.id))["sequence"]
                     for result in succeeded]
        # Discarded requests leave a gap, but no two live responses share a sequence.
        assert len(set(sequences)) == len(sequences)
        assert all(sequence >= 1 for sequence in sequences)
