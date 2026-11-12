import asyncio

import pytest
from sqlalchemy import func, select

from continuum_agent import (
    ArchiveUnavailable,
    Completion,
    ConversationBusy,
    PendingRun,
    UnknownConversation,
)
from continuum_agent import schema as s
from continuum_agent.conversations import scoped_predicate
from continuum_agent.types import Chunk
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import make_sdk
from tests.test_archive import Blobs, age


async def test_fork_continues_independently_and_delete_cleans_metadata(config):
    async with make_sdk(
        config,
        ScriptedModel([Completion("source"), Completion("fork reply"), Completion("source reply")]),
    ) as sdk:
        scope = sdk.as_owner("alice")
        await scope.run("source", "hello")
        lease = await sdk.store.acquire("memory:source", 30)
        await sdk.store.stage_chunks(
            lease, "source", [Chunk("chunk-source", "source", 1, "content", 0, 0, 5, "hello")], 100
        )
        await sdk.store.release(lease)
        await sdk.memory.reconcile("source")
        await scope.fork_conversation("source", "fork")
        assert all(m.run_id is None for m in await sdk.store.read_messages("fork"))
        assert (await sdk.store.conversation("fork"))["owner_id"] == "alice"
        assert await sdk.index.point_ids("fork")
        assert not (await sdk.index.point_ids("fork")) & (await sdk.index.point_ids("source"))
        assert (await scope.run("fork", "new")).content == "fork reply"
        assert (await scope.run("source", "other")).content == "source reply"
        assert [m.content for m in await sdk.store.read_messages("source")][-2:] == [
            "other",
            "source reply",
        ]
        result = await scope.delete_conversation("fork")
        assert result["conversations"] == 1 and result["points"] == 1
        assert not await sdk.index.point_ids("fork")
        for table in s.metadata.sorted_tables:
            predicate = scoped_predicate(table, "fork")
            if predicate is not None:
                assert (
                    await sdk.store.call(
                        lambda c, table=table, predicate=predicate: c.scalar(
                            select(func.count()).select_from(table).where(predicate)
                        )
                    )
                    == 0
                ), table.name
        assert await sdk.store.read_messages("source")
        with pytest.raises(UnknownConversation):
            await scope.status("fork")


async def test_fork_cold_prefix_clipped_and_shared_blob_deletion(config):
    blobs = Blobs()
    async with make_sdk(config, ScriptedModel([Completion("answer")]), archive_store=blobs) as sdk:
        scope = sdk.as_owner("alice")
        await scope.run("source", "question")
        await age(sdk.store, "source", 2)
        await sdk.archive.archive("source", "messages")
        await scope.fork_conversation("source", "fork", through_message_id=1)
        messages = await sdk.store.read_messages("fork")
        assert [m.content for m in messages] == ["question"]
        assert messages[0].run_id is None
        assert len(blobs.data) == 1
        await scope.delete_conversation("source")
        assert len(blobs.data) == 1
        assert [m.content for m in await sdk.store.read_messages("fork")] == ["question"]
        await scope.delete_conversation("fork")
        assert blobs.data == {}


async def test_failed_cleanup_is_durable_and_blocks_work(config):
    blobs = Blobs()
    async with make_sdk(config, ScriptedModel([Completion("answer")]), archive_store=blobs) as sdk:
        scope = sdk.as_owner("alice")
        await scope.run("delete", "question")
        await age(sdk.store, "delete", 2)
        await sdk.archive.archive("delete", "messages")
        original = blobs.delete

        def failure(key):
            raise OSError("private path")

        blobs.delete = failure
        with pytest.raises(ArchiveUnavailable):
            await scope.delete_conversation("delete")
        assert (await sdk.store.conversation("delete"))["status"] == "deleting"
        assert (
            await sdk.store.call(lambda c: c.scalar(select(func.count()).select_from(s.archive_gc)))
            == 1
        )
        for action in [
            scope.run("delete", "new"),
            scope.resume("delete"),
            scope.fork_conversation("delete", "fork"),
        ]:
            with pytest.raises(PendingRun):
                await action
        assert all(row.conversation_id != "delete" for row in await sdk.as_system().list_runnable())
        blobs.delete = original
        await sdk.conversations.retry_deletions()
        with pytest.raises(KeyError):
            await sdk.store.conversation("delete")
        assert blobs.data == {}


async def test_busy_and_unfinished_refused_and_unclean_boundary(config):
    from continuum_agent import ToolPending

    async def pending(args, context):
        return ToolPending(external_job_id="job")

    async with make_sdk(
        config,
        ScriptedModel([tool_completion("run_command", {"command": "work"}, "call")]),
        run_command=pending,
    ) as sdk:
        scope = sdk.as_owner("alice")
        result = await scope.run("source", "work")
        assert result.status == "waiting_tool"
        with pytest.raises(PendingRun):
            await scope.delete_conversation("source")
        with pytest.raises(ValueError, match="nearest valid boundary is 0"):
            await scope.fork_conversation("source", "fork")
        await scope.fork_conversation("source", "empty", through_message_id=0)
        assert await sdk.store.read_messages("empty") == []
        lease = await sdk.store.acquire("run:source", 30)
        with pytest.raises(ConversationBusy):
            await scope.delete_conversation("source")
        with pytest.raises(ConversationBusy):
            await scope.fork_conversation("source", "busy")
        await sdk.store.release(lease)


async def test_completed_tool_round_boundary_and_cross_owner(config):
    async def command(args, context):
        return "done"

    async with make_sdk(
        config,
        ScriptedModel(
            [tool_completion("run_command", {"command": "work"}, "call"), Completion("answer")]
        ),
        run_command=command,
    ) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "go")
        with pytest.raises(ValueError, match="nearest valid boundary"):
            await alice.fork_conversation("source", "bad", through_message_id=2)
        await alice.fork_conversation("source", "good", through_message_id=3)
        await sdk.as_system().fork_conversation("source", "bob-copy", owner_id="bob")
        assert (await sdk.as_owner("bob").status("bob-copy"))["last_message_id"] == 4
        with pytest.raises(UnknownConversation):
            await alice.fork_conversation("bob-copy", "steal")
        with pytest.raises(UnknownConversation):
            await alice.fork_conversation("source", "bob-copy")
        with pytest.raises(ValueError):
            await alice.fork_conversation("source", "good")
        with pytest.raises(ValueError):
            await alice.fork_conversation("source", "source")


async def test_recreated_id_does_not_overwrite_shared_archive(config):
    blobs = Blobs()
    async with make_sdk(
        config, ScriptedModel([Completion("old"), Completion("new")]), archive_store=blobs
    ) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("reuse", "old question")
        await age(sdk.store, "reuse", 2)
        await sdk.archive.archive("reuse", "messages")
        await alice.fork_conversation("reuse", "fork")
        await sdk.store.read_messages("fork")
        await alice.delete_conversation("reuse")
        bob = sdk.as_owner("bob")
        await bob.run("reuse", "new question")
        await age(sdk.store, "reuse", 2)
        await sdk.archive.archive("reuse", "messages")
        assert len(blobs.data) == 2
        assert (await sdk.store.read_messages("fork"))[0].content == "old question"
        assert (await sdk.store.read_messages("reuse"))[0].content == "new question"
        with pytest.raises(UnknownConversation):
            await alice.status("reuse")


async def test_summary_chain_checkpoints_and_concurrent_shared_cleanup(config):
    blobs = Blobs()
    async with make_sdk(
        config, ScriptedModel([Completion("one"), Completion("two")]), archive_store=blobs
    ) as sdk:
        scope = sdk.as_owner("alice")
        first = await scope.run("source", "first")
        lease = await sdk.store.acquire("run:source", 30)
        attempt = await sdk.store.record_summary_attempt(
            lease, "source", first.run_id, 2, "full", {}, None, 1
        )
        previous = await sdk.store.commit_summary(lease, "source", 2, "summary one", attempt, None)
        await sdk.store.save_context_checkpoint(
            lease,
            "source",
            {
                "profile_key": "profile",
                "kind": "agent",
                "window": 2000,
                "summary_id": previous,
                "summary_through": 2,
            },
        )
        await sdk.store.release(lease)
        second = await scope.run("source", "second")
        lease = await sdk.store.acquire("run:source", 30)
        attempt = await sdk.store.record_summary_attempt(
            lease, "source", second.run_id, 4, "full", {}, None, 1
        )
        await sdk.store.commit_summary(lease, "source", 4, "summary two", attempt, previous)
        await sdk.store.release(lease)
        await age(sdk.store, "source", 4)
        await sdk.archive.archive("source", "messages")
        await scope.fork_conversation("source", "fork", through_message_id=2)
        fork = await sdk.store.conversation("fork")
        assert fork["summary_until"] == 2
        assert fork["summary_id"] != previous
        summary = await sdk.store.get_summary(fork["summary_id"])
        assert summary["text"] == "summary one" and summary["previous_id"] is None
        checkpoint = (await sdk.store.load_context_checkpoints("fork"))[0]
        assert checkpoint["summary_id"] == fork["summary_id"]
        await asyncio.gather(scope.delete_conversation("source"), scope.delete_conversation("fork"))
        assert blobs.data == {}
        assert (
            await sdk.store.call(lambda c: c.scalar(select(func.count()).select_from(s.archive_gc)))
            == 0
        )


async def test_index_delete_failure_keeps_intent_and_rows(config):
    async with make_sdk(config, ScriptedModel([Completion("answer")])) as sdk:
        scope = sdk.as_owner("alice")
        await scope.run("source", "hello")
        sdk.index.fail_delete = True
        from continuum_agent import IndexUnavailable

        with pytest.raises(IndexUnavailable):
            await scope.delete_conversation("source")
        assert (await sdk.store.conversation("source"))["status"] == "deleting"
        assert len(await sdk.store.read_messages("source")) == 2
        sdk.index.fail_delete = False
        await scope.delete_conversation("source")
        with pytest.raises(UnknownConversation):
            await scope.delete_conversation("source")


async def test_fork_at_a_summary_boundary_is_valid_from_cold_history(config):
    """A boundary at or before summary_until is clean by construction and needs no hot rows."""
    blobs = Blobs()
    async with make_sdk(config, ScriptedModel([Completion("answer"), Completion("answer")]), archive_store=blobs) as sdk:
        scope = sdk.as_owner("alice")
        await scope.run("source", "question")
        await scope.run("source", "follow-up")
        await age(sdk.store, "source", 2)
        await sdk.archive.archive("source", "messages")
        assert (await sdk.store.conversation("source"))["archived_until"] == 2
        result = await scope.fork_conversation("source", "fork", through_message_id=2)
        assert result["through_message_id"] == 2
        assert [m.content for m in await sdk.store.read_messages("fork")] == [
            "question", "answer"]
