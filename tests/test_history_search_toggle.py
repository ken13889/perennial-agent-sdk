"""Per-conversation history-search toggle.

Some conversations do not need retrieval over their own history. Building the chunk
index, then BM25 and embedding jobs, is the most expensive part of compaction, so it
must be possible to skip it entirely — and when it is skipped the model must not be
offered tools that read an index nobody builds.
"""
from __future__ import annotations

import pytest
from pydantic import Field
from sqlalchemy import select

from continuum_agent import (
    AgentSDK,
    Completion,
)
from continuum_agent import schema as s
from continuum_agent.compaction import Compactor
from continuum_agent.errors import ConfigurationError
from continuum_agent.events import EventBus
from continuum_agent.store import Store
from continuum_agent.tools import Arguments
from tests.helpers import (
    FakeEmbedder,
    FakeIndex,
    ScriptedModel,
    TestCounter,
    tool_completion,
)
from tests.test_compaction import SUMMARY, seed_rounds


class Args(Arguments):
    label: str = Field(default="x", min_length=1)


def sdk_for(config, model, **kwargs):
    return AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                    token_counter=TestCounter(), **kwargs)


def tool_names(schemas):
    return [schema["function"]["name"] for schema in schemas]


# -- the tool surface --------------------------------------------------------- #
async def test_history_tools_are_absent_when_search_is_disabled(config):
    model = ScriptedModel([Completion("done")])
    async with sdk_for(config, model) as sdk:
        assert "search_history" in tool_names(sdk._schemas_for(True))
        assert "read_history" in tool_names(sdk._schemas_for(True))
        disabled = tool_names(sdk._schemas_for(False))
        assert "search_history" not in disabled
        assert "read_history" not in disabled
        # Everything else is untouched: disabling retrieval must not shrink the surface
        # beyond the two history tools.
        assert [n for n in tool_names(sdk._schemas_for(True)) if n not in
                {"search_history", "read_history"}] == disabled


async def test_system_prompt_does_not_promise_retrieval_when_disabled(config):
    model = ScriptedModel([Completion("done")])
    async with sdk_for(config, model) as sdk:
        enabled = sdk._system_prompt(True)
        disabled = sdk._system_prompt(False)
        # The enabled prompt tells the model to use them.
        assert "search_history then read_history" in enabled
        # The disabled one names them only to state they do not exist. Instructing the
        # model to call a tool it was not given is what this guards against.
        assert "search_history then read_history" not in disabled
        assert "no search_history or read_history tool" in disabled
        assert "disabled for this conversation" in disabled
        # And the exposed-tool list itself no longer contains them.
        names = tool_names(sdk._schemas_for(False))
        assert "search_history" not in names and "read_history" not in names


async def test_conversation_records_the_flag_and_rejects_implicit_change(config):
    model = ScriptedModel([Completion("one"), Completion("two")])
    async with sdk_for(config, model) as sdk:
        await sdk.run("plain", "task", history_search=False)
        stored = await sdk.store.conversation("plain")
        assert bool(stored["history_search"]) is False
        assert "search_history then read_history" not in stored["system_prompt"]

        # Reopening with a different setting would leave a prompt describing tools the
        # model no longer has, so it must fail loudly instead of drifting.
        with pytest.raises(ConfigurationError):
            await sdk.run("plain", "again", history_search=True)

        # The same setting is idempotent.
        await sdk.run("plain", "again", history_search=False)


async def test_reconfigure_updates_prompt_and_flag_together(config):
    model = ScriptedModel([Completion("done"), Completion("done")])
    async with sdk_for(config, model) as sdk:
        await sdk.run("c", "task")
        assert bool((await sdk.store.conversation("c"))["history_search"]) is True
        updated = await sdk.reconfigure_history_search("c", False)
        assert bool(updated["history_search"]) is False
        assert "search_history then read_history" not in updated["system_prompt"]
        assert "disabled for this conversation" in updated["system_prompt"]
        # A fresh run now agrees with the stored configuration.
        await sdk.run("c", "continue", history_search=False)


async def test_global_default_applies_to_new_conversations(config):
    tuned = config.model_copy(update={
        "memory": config.memory.model_copy(update={"history_search": False})})
    model = ScriptedModel([Completion("done")])
    async with sdk_for(tuned, model) as sdk:
        await sdk.run("c", "task")
        stored = await sdk.store.conversation("c")
        assert bool(stored["history_search"]) is False
        assert "search_history then read_history" not in stored["system_prompt"]


# -- runtime enforcement ------------------------------------------------------ #
async def test_unavailable_history_tool_cannot_run(config):
    """A model can emit any name; the runtime must refuse it without side effects."""
    model = ScriptedModel([
        tool_completion("search_history", {"query": "anything"}, "c1"),
        Completion("done"),
        Completion("done"),
    ])
    async with sdk_for(config, model) as sdk:
        await sdk.run("c", "task", history_search=False)
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert replies, "the call must be answered so the round can complete"
        assert "not available" in replies[-1].content
        # Nothing was indexed, so there was nothing to search in the first place.
        stats = await sdk.store.memory_stats("c")
        assert int(stats["chunks"]) == 0


# -- no indexing work --------------------------------------------------------- #
async def test_archive_is_a_no_op_when_disabled(store, memory, config):
    lease, run = await seed_rounds(store)
    conversation = await store.conversation("c")
    messages = await store.read_messages("c")
    await memory.archive("c", messages, run["id"], enabled=False)
    # No chunks, no BM25, no embedding jobs: the expensive part is skipped entirely.
    assert (await store.memory_stats("c"))["chunks"] == 0
    assert memory.index.points == {}
    assert memory.embedder.calls == []
    kinds = [e.kind for e in await store.list_events("c")]
    assert "history_indexing_skipped" in kinds
    assert "history_lexical_ready" not in kinds
    assert conversation["id"] == "c"


async def test_compaction_skips_indexing_and_does_not_promise_search(store, memory, config):
    lease, run = await seed_rounds(store)
    model = ScriptedModel([], [Completion(SUMMARY)])
    compactor = Compactor(store, model, memory, TestCounter(), config.agent, EventBus(store))
    original = await store.read_messages("c")
    await compactor.compact(lease, await store.conversation("c"), original, None, run["id"],
                            history_search=False)
    conversation = await store.conversation("c")
    assert conversation["summary_until"] == 3, "compaction itself must still happen"
    summary = await store.get_summary(conversation["summary_id"])
    # The handoff must not instruct the model to call tools this conversation lacks.
    assert "search_history" not in summary["text"]
    assert "read_history" not in summary["text"]
    assert "History search is disabled" in summary["text"]
    assert (await store.memory_stats("c"))["chunks"] == 0
    assert (await memory.search("c", "zircon", mode="bm25"))["hits"] == []


async def test_disabled_handoff_names_a_recovery_action(store, memory, config):
    """Without retrieval the model needs a way to re-establish state.

    A live run compacted 65k -> 4.5k tokens with history search off and the model then
    produced empty responses: the handoff said the detail was gone but named no action it
    could take. Re-reading the workspace is the recovery path that conversation has.
    """
    lease, run = await seed_rounds(store)
    model = ScriptedModel([], [Completion(SUMMARY)])
    compactor = Compactor(store, model, memory, TestCounter(), config.agent, EventBus(store))
    original = await store.read_messages("c")
    await compactor.compact(lease, await store.conversation("c"), original, None, run["id"],
                            history_search=False)
    text = (await store.get_summary((await store.conversation("c"))["summary_id"]))["text"]
    assert "cannot be read back" in text
    # A concrete recovery instruction, not just a warning.
    assert "re-establish" in text and "workspace" in text
    assert "as unknown rather than" in text


async def test_disabled_summarizer_is_told_the_summary_is_the_only_record(store, memory, config):
    lease, run = await seed_rounds(store)
    model = ScriptedModel([], [Completion(SUMMARY)])
    compactor = Compactor(store, model, memory, TestCounter(), config.agent, EventBus(store))
    original = await store.read_messages("c")
    await compactor.compact(lease, await store.conversation("c"), original, None, run["id"],
                            history_search=False)
    system = model.calls[0]["messages"][0]["content"]
    assert "Earlier transcript rows remain retained" in system
    assert "no history tools" in system
    assert "exact file paths" in system


async def test_enabled_summarizer_keeps_the_terse_handoff(store, memory, config):
    """The extra preservation demand belongs only to the no-retrieval case."""
    lease, run = await seed_rounds(store)
    model = ScriptedModel([], [Completion(SUMMARY)])
    compactor = Compactor(store, model, memory, TestCounter(), config.agent, EventBus(store))
    original = await store.read_messages("c")
    await compactor.compact(lease, await store.conversation("c"), original, None, run["id"])
    system = model.calls[0]["messages"][0]["content"]
    assert "replaces the transcript completely" not in system


# -- migration ---------------------------------------------------------------- #
async def test_migration_backfills_existing_conversations_to_enabled(tmp_path):
    """A v4 database must keep its current behaviour: search stays on."""
    from continuum_agent import DatabaseConfig

    database = DatabaseConfig(url="sqlite:///" + str(tmp_path / "v4.db"), auto_migrate=True)
    store = Store(database)
    try:
        await store.migrate()
        # Rewind to the v4 shape: drop the column and stamp the version back to 4, the
        # way a database that predates this feature actually looks.
        def rewind(conn):
            conn.exec_driver_sql("ALTER TABLE conversations DROP COLUMN history_search")
            # Every version stamp at or above the feature must go: the current schema is
            # newer than v5, and a leftover stamp would make `migrate` think there is
            # nothing left to do.
            conn.exec_driver_sql("DELETE FROM schema_versions WHERE version >= 5")
            conn.exec_driver_sql("INSERT INTO schema_versions (version) VALUES (4)")
        await store.call(rewind)
        await store.call(lambda conn: conn.exec_driver_sql(
            "INSERT INTO conversations (id, system_prompt, next_message_id, next_event_id,"
            " summary_until, status, created_at) VALUES ('old', 'p', 1, 1, 0, 'idle', 0)"))
        await store.migrate()
        row = await store.call(lambda c: c.execute(select(s.conversations).where(
            s.conversations.c.id == "old")).mappings().one(), write=False)
        assert bool(row["history_search"]) is True, (
            "an existing v4 conversation must keep the behaviour it had: search on")
        from sqlalchemy import func as sqlfunc
        version = await store.call(
            lambda c: c.scalar(select(sqlfunc.max(s.versions.c.version))), write=False)
        assert int(version) == s.SCHEMA_VERSION
    finally:
        await store.close()


async def test_new_database_starts_at_the_current_version(tmp_path):
    from continuum_agent import DatabaseConfig

    store = Store(DatabaseConfig(url="sqlite:///" + str(tmp_path / "fresh.db"),
                                 auto_migrate=True))
    try:
        await store.migrate()
        from sqlalchemy import func
        version = await store.call(
            lambda c: c.scalar(select(func.max(s.versions.c.version))), write=False)
        assert int(version) == s.SCHEMA_VERSION
        await store.check_schema()
    finally:
        await store.close()
