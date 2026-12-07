"""Shared-history branching: no copies, lineage reads, deletion rules, search scopes."""
from __future__ import annotations

import pytest
from sqlalchemy import func, select

from continuum_agent import (
    AgentConfig,
    ArchiveUnavailable,
    Attachment,
    Completion,
    ConversationHasBranches,
    PendingRun,
    SDKConfig,
    UnknownConversation,
)
from continuum_agent import schema as s
from continuum_agent.conversations import scoped_predicate
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import make_sdk
from tests.test_archive import Blobs, age


async def row_count(sdk, table, cid):
    return await sdk.store.call(
        lambda conn: conn.scalar(select(func.count()).select_from(table).where(
            table.c.conversation_id == cid)), write=False)


async def test_branch_writes_no_history_rows_and_reads_inherited(config):
    model = ScriptedModel([Completion("source"), Completion("fork reply"),
                           Completion("source reply")])
    async with make_sdk(config, model) as sdk:
        scope = sdk.as_owner("alice")
        await scope.run("source", "hello")
        await scope.fork_conversation("source", "fork")
        for table in (s.run_items, s.chunks, s.summaries, s.summary_attempts,
                      s.archive_segments):
            assert await row_count(sdk, table, "fork") == 0, table.name
        inherited = await sdk.store.read_messages("fork")
        assert [m.content for m in inherited] == ["hello", "source"]
        assert all(m.run_id is None for m in inherited)
        assert all(m.conversation_id == "fork" for m in inherited)
        fork = await sdk.store.conversation("fork")
        assert fork["parent_id"] == "source" and fork["parent_until"] == 2
        # The branch sees inherited history and then diverges.
        assert (await scope.run("fork", "new")).content == "fork reply"
        assert "hello" in str(model.calls[-1]["messages"])
        assert (await scope.run("source", "other")).content == "source reply"
        assert [m.content for m in await sdk.store.read_messages("source")][-2:] == [
            "other", "source reply"]
        assert [m.content for m in await sdk.store.read_messages("fork")][-2:] == [
            "new", "fork reply"]
        await scope.delete_conversation("fork")
        assert await sdk.store.read_messages("source")


async def test_branch_of_branch_normalizes_to_the_owning_ancestor(config):
    model = ScriptedModel([Completion("s"), Completion("a"), Completion("b")])
    async with make_sdk(config, model) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "one")
        await alice.fork_conversation("source", "a")            # a at message 2
        await alice.run("a", "two")                              # a owns messages 3,4
        await alice.fork_conversation("a", "b")                  # b at message 4 (owned by a)
        assert (await sdk.store.conversation("b"))["parent_id"] == "a"
        await alice.fork_conversation("b", "c", through_message_id=2)
        # Message 2 is owned by source, so the new branch attaches there, not to b.
        c = await sdk.store.conversation("c")
        assert c["parent_id"] == "source" and c["parent_until"] == 2
        assert len(await sdk.store.read_messages("c")) == 2


async def test_branch_depth_is_bounded_at_creation(config):
    bounded = SDKConfig.model_validate({
        **config.model_dump(),
        "agent": AgentConfig(**{**config.agent.model_dump(), "max_branch_depth": 2}),
    })
    model = ScriptedModel([Completion("s"), Completion("a"), Completion("b")])
    async with make_sdk(bounded, model) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("root", "one")                     # root owns 1,2
        await alice.fork_conversation("root", "a")          # a at 2
        await alice.run("a", "two")                         # a owns 3,4
        await alice.fork_conversation("a", "b")             # b at 4
        await alice.run("b", "three")                       # b owns 5,6
        await alice.fork_conversation("b", "c")             # c at 6
        # Branching at an inherited message walks the whole chain: c -> b -> a -> root.
        with pytest.raises(ValueError, match="Branch depth"):
            await alice.fork_conversation("c", "d", through_message_id=2)


async def test_branch_while_the_parent_has_a_run_in_progress(config):
    from continuum_agent import ToolPending

    async def pending(args, context):
        return ToolPending(external_job_id="job")

    model = ScriptedModel([Completion("first answer"),
                           tool_completion("run_command", {"command": "work"}, "call")])
    async with make_sdk(config, model, run_command=pending) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "first")
        result = await alice.run("source", "work")
        assert result.status == "waiting_tool"
        # The branch point is the completed first run; the parent's unfinished run
        # does not hold a lease needed by branching.
        await alice.fork_conversation("source", "branch", through_message_id=2)
        assert [m.content for m in await sdk.store.read_messages("branch")] == [
            "first", "first answer"]
        with pytest.raises(ValueError, match="nearest valid boundary"):
            await alice.fork_conversation("source", "bad")


async def test_deleting_a_parent_with_branches_is_refused(config):
    model = ScriptedModel([Completion("answer")])
    async with make_sdk(config, model) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "hello")
        await alice.fork_conversation("source", "branch")
        with pytest.raises(ConversationHasBranches):
            await alice.delete_conversation("source")
        assert (await alice.status("source"))["last_message_id"] == 2
        await alice.delete_conversation("branch")
        await alice.delete_conversation("source")


async def test_owner_override_is_not_accepted_and_branch_keeps_the_parent_owner(config):
    model = ScriptedModel([Completion("answer")])
    async with make_sdk(config, model) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "hello")
        # The system scope cannot hand a branch to another owner.
        with pytest.raises(TypeError):
            await sdk.as_system().fork_conversation("source", "mallory-copy", owner_id="mallory")
        await sdk.as_system().fork_conversation("source", "copy")
        assert (await sdk.store.conversation("copy"))["owner_id"] == "alice"
        assert await sdk.as_owner("mallory").list_conversations() == []
        with pytest.raises(UnknownConversation):
            await sdk.as_owner("mallory").status("copy")
        with pytest.raises(ValueError, match="already exists"):
            await alice.fork_conversation("source", "copy")


async def test_branch_reads_a_cold_parent_prefix(config):
    blobs = Blobs()
    model = ScriptedModel([Completion("answer")])
    async with make_sdk(config, model, archive_store=blobs) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "question")
        await age(sdk.store, "source", 2)
        await sdk.archive.archive("source", "messages")
        await alice.fork_conversation("source", "branch", through_message_id=2)
        messages = await sdk.store.read_messages("branch")
        assert [m.content for m in messages] == ["question", "answer"]
        assert all(m.run_id is None for m in messages)
        assert len(blobs.data) == 1


async def test_parent_archiving_after_branch_keeps_it_readable(config):
    blobs = Blobs()
    model = ScriptedModel([Completion("answer"), Completion("later")])
    async with make_sdk(config, model, archive_store=blobs) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "question")
        await alice.fork_conversation("source", "branch", through_message_id=2)
        await alice.run("source", "later")
        await age(sdk.store, "source", 4)
        await sdk.archive.archive("source", "messages")
        assert [m.content for m in await sdk.store.read_messages("branch")] == [
            "question", "answer"]
        assert [m.content for m in await sdk.store.read_messages("source")][-2:] == [
            "later", "later"]


async def test_summary_is_referenced_not_copied(config):
    blobs = Blobs()
    model = ScriptedModel([Completion("one"), Completion("two")])
    async with make_sdk(config, model, archive_store=blobs) as sdk:
        alice = sdk.as_owner("alice")
        first = await alice.run("source", "first")
        lease = await sdk.store.acquire("run:source", 30)
        attempt = await sdk.store.record_summary_attempt(
            lease, "source", first.run_id, 2, "full", {}, None, 1)
        previous = await sdk.store.commit_summary(
            lease, "source", 2, "summary one", attempt, None)
        await sdk.store.release(lease)
        await alice.fork_conversation("source", "branch", through_message_id=2)
        branch = await sdk.store.conversation("branch")
        assert branch["summary_id"] == previous and branch["summary_until"] == 2
        assert await row_count(sdk, s.summaries, "branch") == 0


async def test_branch_search_finds_inherited_content_only_up_to_the_branch_point(config):
    from continuum_agent.types import Chunk

    model = ScriptedModel([Completion("the needle answer"), Completion("branchword reply")])
    cfg = config.model_copy(update={
        "memory": config.memory.model_copy(update={"embedding_workers": 0})})
    async with make_sdk(cfg, model) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "needle question")
        lease = await sdk.store.acquire("memory:source", 30)
        await sdk.store.stage_chunks(lease, "source", [
            Chunk("chunk-1", "source", 1, "content", 0, 0, 15, "needle question"),
            Chunk("chunk-2", "source", 2, "content", 0, 0, 17, "the needle answer"),
        ], 100)
        await sdk.store.release(lease)
        await sdk.memory.reconcile("source")
        await alice.fork_conversation("source", "branch", through_message_id=2)
        await alice.run("branch", "branchword")
        lease = await sdk.store.acquire("memory:branch", 30)
        await sdk.store.stage_chunks(lease, "branch", [
            Chunk("chunk-3", "branch", 3, "content", 0, 0, 17, "branchword reply")], 100)
        await sdk.store.release(lease)
        await sdk.memory.reconcile("branch")
        # The branch indexes only its own messages.
        source_points = await sdk.index.point_ids("source")
        branch_points = await sdk.index.point_ids("branch")
        assert branch_points and not (branch_points & source_points)
        scopes = await sdk.store.history_scopes("branch")
        inherited = await sdk.memory.search("branch", "needle", scopes=scopes)
        assert inherited["hits"]
        assert all(hit["message_id"] <= 2 for hit in inherited["hits"])
        own = await sdk.memory.search("branch", "branchword", scopes=scopes)
        assert own["hits"]


async def test_inherited_attachment_renders_with_the_parent_note(config, tmp_path):
    async def handler(context):
        return "sandbox: /work/file.bin"

    cfg = config.model_copy(update={
        "attachments": config.attachments.model_copy(update={
            "enabled": True, "directory": str(tmp_path / "attachments")}),
        "model": config.model.model_copy(update={"input_modalities": frozenset({"text"})})})
    model = ScriptedModel([Completion("stored"), Completion("branched")])
    async with make_sdk(cfg, model, attachment_handler=handler) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "see",
                        attachments=[Attachment(b"PK\x03\x04zip", "application/zip", "f.bin")])
        await alice.fork_conversation("source", "branch", through_message_id=2)
        await alice.run("branch", "again")
        assert "sandbox: /work/file.bin" in str(model.calls[-1]["messages"])


async def test_failed_cleanup_is_durable_and_blocks_work(config):
    blobs = Blobs()
    async with make_sdk(config, ScriptedModel([Completion("answer")]), archive_store=blobs) as sdk:
        scope = sdk.as_owner("alice")
        await scope.run("delete", "question")
        await age(sdk.store, "delete", 2)
        await sdk.archive.archive("delete", "messages")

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
        for action in [scope.run("delete", "new"), scope.resume("delete")]:
            with pytest.raises(PendingRun):
                await action
        blobs.delete = lambda key: blobs.data.pop(key, None)
        await sdk.conversations.retry_deletions()
        with pytest.raises(KeyError):
            await sdk.store.conversation("delete")
        assert blobs.data == {}


async def test_deleting_a_branch_removes_only_its_own_rows(config):
    model = ScriptedModel([Completion("source"), Completion("second"), Completion("branch")])
    async with make_sdk(config, model) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "hello")
        await alice.run("source", "second")
        await alice.fork_conversation("source", "branch", through_message_id=2)
        await alice.run("branch", "own")
        await alice.delete_conversation("branch")
        for table in (s.run_items, s.timeline_beats, s.chunks, s.attachments):
            predicate = scoped_predicate(table, "branch")
            if predicate is not None:
                assert await sdk.store.call(
                    lambda conn, table=table, predicate=predicate: conn.scalar(
                        select(func.count()).select_from(table).where(predicate))) == 0
        assert [m.content for m in await sdk.store.read_messages("source")][-2:] == [
            "second", "second"]


async def test_branching_a_cold_conversation_reads_no_archive(config):
    blobs = Blobs()
    model = ScriptedModel([Completion("answer")])
    async with make_sdk(config, model, archive_store=blobs) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "question")
        await age(sdk.store, "source", 2)
        await sdk.archive.archive("source", "messages")
        before = blobs.reads
        await alice.fork_conversation("source", "branch")
        assert blobs.reads == before, "branch validation must not read cold segments"


async def test_branch_is_refused_while_the_parent_is_being_deleted(config):
    from sqlalchemy import update

    model = ScriptedModel([Completion("answer")])
    async with make_sdk(config, model) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "hello")
        await sdk.store.call(lambda conn: conn.execute(
            update(s.conversations).where(s.conversations.c.id == "source")
            .values(status="deleting")))
        with pytest.raises(PendingRun):
            await alice.fork_conversation("source", "branch")


async def test_branch_summary_resolves_through_the_lineage(config):
    model = ScriptedModel([Completion("one"), Completion("two"), Completion("three")])
    async with make_sdk(config, model) as sdk:
        alice = sdk.as_owner("alice")
        first = await alice.run("source", "first")
        lease = await sdk.store.acquire("run:source", 30)
        attempt = await sdk.store.record_summary_attempt(
            lease, "source", first.run_id, 2, "full", {}, None, 1)
        source_summary = await sdk.store.commit_summary(
            lease, "source", 2, "summary one", attempt, None)
        await sdk.store.release(lease)
        await alice.run("source", "second")
        await alice.fork_conversation("source", "a")            # a at 4
        await alice.run("a", "third")                            # a owns 5,6
        await alice.fork_conversation("a", "b")                  # b at 6, no own summary
        branch = await sdk.store.conversation("b")
        # a never summarized itself; the summary is inherited from source.
        assert branch["summary_id"] == source_summary
        assert branch["summary_until"] == 2


async def test_branch_compaction_indexes_inherited_messages(config):
    from continuum_agent.compaction import Compactor
    from continuum_agent.events import EventBus
    from tests.helpers import TestCounter

    model = ScriptedModel(
        [Completion("needle answer")]
        + [Completion("branch answer " + "x" * 2000) for _ in range(10)])
    async with make_sdk(config, model) as sdk:
        alice = sdk.as_owner("alice")
        await alice.run("source", "needle question")
        await alice.fork_conversation("source", "branch", through_message_id=2)
        last = None
        for index in range(10):
            last = await alice.run("branch", f"own turn {index} " + "y" * 2000)
        conversation = await sdk.store.conversation("branch")
        lease = await sdk.store.acquire("run:branch", 30)
        compactor = Compactor(sdk.store, model, sdk.memory, TestCounter(),
                              sdk.config.agent, EventBus(sdk.store))
        try:
            await compactor.compact(
                lease, conversation, await sdk.store.read_messages("branch"),
                None, last.run_id)
        finally:
            await sdk.store.release(lease)
        scopes = await sdk.store.history_scopes("branch")
        hits = await sdk.memory.search("branch", "needle", scopes=scopes)
        assert hits["hits"], "an inherited summarized message must be searchable"
        assert all(hit["message_id"] <= 2 for hit in hits["hits"])
