"""Regression tests for terminal replay, storage identity and tool guidance."""
from __future__ import annotations

import copy

import pytest

from continuum_agent import Completion, ConfigurationError
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import make_sdk
from tests.test_sdk_audit_fixes import stop_scheduler
from tests.test_sdk_upgrades import role


async def test_hidden_history_tool_is_absent_from_truncation_guidance(config):
    config = config.model_copy(update={"agent": config.agent.model_copy(
        update={"max_tool_context_chars": 128})})
    async def execute(arguments, context):
        return "TOOL_RESULT_" * 100
    model = ScriptedModel([tool_completion("run_command", {"command": "go"}), Completion("done")])
    async with make_sdk(config, model, default_tools=frozenset({"run_command"}), run_command=execute) as sdk:
        await stop_scheduler(sdk)
        await sdk.as_owner("owner").run("c", "go")
        last = model.calls[-1]
        assert {tool["function"]["name"] for tool in last["tools"]} == {"run_command"}
        assert "use read_history(" not in str(last["messages"])


async def test_hidden_history_call_is_rejected(config):
    model = ScriptedModel([tool_completion("read_history", {"start_id": 1, "end_id": 1}),
                           Completion("done")])
    async with make_sdk(config, model, default_tools=frozenset()) as sdk:
        await stop_scheduler(sdk)
        await sdk.as_owner("owner").run("c", "go")
        assert model.calls[-1]["tools"] == []
        assert any(message["role"] == "tool" and "not available in this configuration" in message["content"]
                   for message in model.calls[-1]["messages"])


async def test_infrastructure_rejects_different_effective_storage_roots(config, tmp_path, monkeypatch):
    first_root, second_root = tmp_path / "worker-a", tmp_path / "worker-b"
    first_root.mkdir()
    second_root.mkdir()
    config = config.model_copy(update={"attachments": config.attachments.model_copy(
        update={"directory": "files"})})
    monkeypatch.chdir(first_root)
    async with make_sdk(config, ScriptedModel([]), partition="a") as a:
        await stop_scheduler(a)
        file = await a.as_owner("owner").upload_file(b"PRIVATE_SHARED_SQL_FILE", media_type="text/plain", filename="private.txt")
        monkeypatch.chdir(second_root)
        with pytest.raises(ConfigurationError, match="infrastructure"):
            async with make_sdk(role(config, "role B"), ScriptedModel([]), partition="b"):
                pass
        assert await a.as_owner("owner").read_file(file["id"]) == b"PRIVATE_SHARED_SQL_FILE"



async def test_embedding_maintenance_is_private_to_its_profile(config):
    observed = []
    async def observer(event):
        observed.append(copy.deepcopy(event))
    async with make_sdk(config, ScriptedModel([Completion("PRIVATE_A_TRANSCRIPT")]), partition="a") as a, \
            make_sdk(role(config, "role B"), ScriptedModel([]), partition="b", on_event=observer) as b:
        await stop_scheduler(a)
        await stop_scheduler(b)
        result = await a.as_owner("owner").run("a", "PRIVATE_A_INPUT")
        await a.memory.archive("a", await a.store.read_messages("a"), result.run_id)
        assert await b.memory.process_embedding_batch() == 0
        assert not observed and not b.embedder.calls
        assert await a.memory.process_embedding_batch() > 0


@pytest.mark.parametrize("terminal", ["completed", "cancelled"])
async def test_terminal_reassertion_preserves_the_promoted_run(store, terminal):
    await store.create_conversation("c", "prompt", owner_id="owner")
    lease = await store.acquire("run:c", 30)
    assert lease is not None
    try:
        old = await store.start_run(lease, "c", "first", "first")
        await store.requests.accept("c", "second", "second", files=[], correlation_id=None,
                                    max_count=100, max_bytes=10000)
        final = await store.append_message(lease, "c", role="assistant", content="settled", run_id=old["id"])
        await store.set_run_status(lease, old["id"], terminal, final_message_id=final.id)
        promoted = (await store.conversation("c"))["active_run_id"]
        assert promoted and promoted != old["id"]
        assert await store.set_run_status(lease, old["id"], terminal) == []
        assert (await store.get_run(old["id"]))["final_message_id"] == final.id
        assert (await store.conversation("c"))["active_run_id"] == promoted
        assert (await store.get_run(promoted))["status"] == "queued"
        assert (await store.control.list_runnable())[0]["conversation_id"] == "c"
    finally:
        await store.release(lease)


async def test_custom_shared_services_need_a_declared_namespace(config):
    from continuum_agent import AgentSDK
    class UndeclaredEmbedder:
        async def embed(self, texts):
            return []
    with pytest.raises(ConfigurationError, match="infrastructure_identity"):
        AgentSDK(config, embedder=UndeclaredEmbedder())


async def test_object_store_namespaces_are_checked_at_startup(config):
    from types import SimpleNamespace

    from continuum_agent import S3BlobStore

    client = SimpleNamespace(meta=SimpleNamespace(endpoint_url="http://object-store", region_name="test"))
    async with make_sdk(config, ScriptedModel([]), partition="a",
                        archive_store=S3BlobStore("bucket-a", client=client)) as a:
        await stop_scheduler(a)
        with pytest.raises(ConfigurationError, match="infrastructure"):
            async with make_sdk(role(config, "other"), ScriptedModel([]), partition="b",
                                archive_store=S3BlobStore("bucket-b", client=client)):
                pass


async def test_equivalent_local_paths_use_the_same_effective_namespace(config, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    first = config.model_copy(update={"attachments": config.attachments.model_copy(update={"directory": "files"})})
    second = config.model_copy(update={"attachments": config.attachments.model_copy(update={"directory": str(tmp_path / "files")})})
    async with make_sdk(first, ScriptedModel([]), partition="a") as a, \
            make_sdk(role(second, "other"), ScriptedModel([]), partition="b") as b:
        assert a.infrastructure_fingerprint == b.infrastructure_fingerprint


async def test_head_schema_rejects_a_missing_replay_index(store):
    await store.call(lambda conn: conn.exec_driver_sql("DROP INDEX ix_event_feed_order"))
    with pytest.raises(ConfigurationError, match="indexes"):
        await store.check_schema()


async def test_schema20_upgrade_reattests_infrastructure_without_resetting_data(store):
    from sqlalchemy import select, update

    from continuum_agent import schema as s
    from continuum_agent.migrations import HEAD

    await store.create_conversation("preserved", "prompt", owner_id="owner")
    original = await store.conversation("preserved")
    epoch = await store.call(lambda conn: conn.scalar(select(s.sdk_state.c.feed_epoch)))
    # Reverse only the additive v22 DDL to represent the actual schema-20/21 shape.
    await store.call(lambda conn: conn.exec_driver_sql("DROP TABLE response_input_files"))
    await store.call(lambda conn: conn.exec_driver_sql("ALTER TABLE responses DROP COLUMN input_files"))
    await store.call(lambda conn: conn.exec_driver_sql("DROP INDEX ix_event_feed_conversation_kind"))
    await store.call(lambda conn: conn.execute(update(s.schema_revision).values(revision=20)))
    await store.call(lambda conn: conn.execute(update(s.sdk_state).values(infrastructure="old-config-only-hash")))
    await store.migrate()
    assert await store.conversation("preserved") == original
    assert await store.call(lambda conn: conn.scalar(select(s.schema_revision.c.revision))) == HEAD
    assert await store.call(lambda conn: conn.scalar(select(s.sdk_state.c.feed_epoch))) == epoch
    assert await store.call(lambda conn: conn.scalar(select(s.sdk_state.c.infrastructure))) is None


@pytest.mark.parametrize("names", [set(), {"read_history"}, {"search_history"}, {"read_history", "search_history"}])
async def test_compaction_handoff_uses_effective_history_subset(store, memory, config, names):
    from continuum_agent import TOOL_SCHEMAS
    from continuum_agent.compaction import Compactor
    from continuum_agent.events import EventBus
    from tests.helpers import SUMMARY, TestCounter
    from tests.test_history_search_toggle import seed_rounds

    lease, run = await seed_rounds(store)
    model = ScriptedModel([], [Completion(SUMMARY)])
    schemas = [tool for tool in TOOL_SCHEMAS if tool["function"]["name"] in names]
    compactor = Compactor(store, model, memory, TestCounter(), config.agent, EventBus(store), tool_schemas=schemas)
    await compactor.compact(lease, await store.conversation("c"), await store.read_messages("c"),
                            None, run["id"], history_search=True)
    summary = await store.get_summary((await store.conversation("c"))["summary_id"])
    assert summary
    hint = summary["text"].split("[Permanent transcript:")[-1]
    assert ("read_history" in hint) == ("read_history" in names)
    assert ("search_history" in hint) == ({"read_history", "search_history"} <= names)
    assert (await store.memory_stats("c"))["chunks"] > 0
