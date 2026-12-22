from __future__ import annotations

import asyncio
import json
import logging

import pytest
from sqlalchemy import update

from perennial_agent import (
    AgentSDK,
    Completion,
    ConfigurationError,
    DatabaseConfig,
    ProtocolError,
    ToolContext,
)
from perennial_agent import schema as s
from perennial_agent.events import EventBus
from perennial_agent.json_logging import JsonEventFormatter
from perennial_agent.manage import main
from perennial_agent.memory import Memory
from perennial_agent.store import Store
from tests.conftest import append_messages
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter


async def test_async_worker_processes_and_restarts_persisted_jobs(config):
    index=FakeIndex()
    store=Store(config.database)
    await store.migrate()
    before=Memory(store,index,FakeEmbedder(),config.memory,config.embedding,EventBus(store))
    await before.initialize()
    messages=await append_messages(store,"c",["durable restart job"])
    await before.archive("c",messages,"run")
    await before.close()
    await store.close()
    # New store/worker instances read the same database. No process-local queue is used.
    store=Store(config.database)
    after=Memory(store,index,FakeEmbedder(),config.memory.model_copy(update={"embedding_workers":2,"poll_seconds":.01}),config.embedding,EventBus(store))
    await after.initialize()
    after.start_workers()
    after.start_workers()
    try:
        async with asyncio.timeout(3):
            while (await store.memory_stats("c"))["dense_ready"] != 1:  # noqa: ASYNC110 -- poll durable state across worker tasks
                await asyncio.sleep(.01)
    finally:
        await after.close()
        await store.close()
    assert index.points


async def test_worker_cancellation_returns_claim_to_queue(memory,store):
    messages=await append_messages(store,"c",["cancelled embedding is recoverable"])
    await memory.archive("c",messages,"run")
    memory.embedder.started=asyncio.Event()
    memory.embedder.release=asyncio.Event()
    worker=asyncio.create_task(memory.process_embedding_batch())
    await memory.embedder.started.wait()
    worker.cancel()
    with pytest.raises(asyncio.CancelledError):
        await worker
    assert (await store.memory_stats("c"))["jobs"]=={"pending":1}
    memory.embedder.release.set()
    await memory.process_embedding_batch()
    assert (await store.memory_stats("c"))["dense_ready"]==1


async def test_worker_failure_does_not_kill_background_loop(memory,store,monkeypatch):
    calls=0
    original=memory.process_embedding_batch
    async def flaky():
        nonlocal calls
        calls+=1
        if calls==1:
            raise RuntimeError("transient store failure")
        return await original()
    monkeypatch.setattr(memory,"process_embedding_batch",flaky)
    memory.config=memory.config.model_copy(update={"embedding_workers":1,"poll_seconds":.01})
    messages=await append_messages(store,"c",["retried background loop"])
    await memory.archive("c",messages,"r")
    memory.start_workers()
    async with asyncio.timeout(3):
        while (await store.memory_stats("c"))["dense_ready"]!=1:  # noqa: ASYNC110 -- poll durable state across worker tasks
            await asyncio.sleep(.01)
    assert calls>=2


async def test_status_detects_stale_runner_and_resume(config):
    async with AgentSDK(config,model=ScriptedModel([Completion("recovered")]),embedder=FakeEmbedder(),index=FakeIndex(),token_counter=TestCounter()) as sdk:
        await sdk.store.create_conversation("c",sdk._system_prompt(), owner_id="test-owner")
        lease=await sdk.store.acquire("run:c",30)
        await sdk.store.start_run(lease,"c","task","r")
        assert (await sdk.as_owner("test-owner").status("c"))["runner_live"]
        await sdk.store.call(lambda conn: conn.execute(update(s.leases).values(expires_at=0)))
        status=await sdk.as_owner("test-owner").status("c")
        assert status["requires_resume"] and not status["runner_live"]
        await sdk.as_owner("test-owner").resume("c")
        status=await sdk.as_owner("test-owner").status("c")
        assert not status["requires_resume"] and not status["runner_live"]


async def test_history_reader_never_loses_page_offsets_to_context_truncation(config):
    async with AgentSDK(config,model=ScriptedModel([]),embedder=FakeEmbedder(),index=FakeIndex(),token_counter=TestCounter()) as sdk:
        original='\\"\n'*15000
        await append_messages(sdk.store,"c",[original])
        args={"start_id":1,"end_id":1,"offset":0,"max_chars":24000}
        collected=[]
        while True:
            page=await sdk._read_history(ToolContext("c","r",1,"call","key"),args)
            assert len(json.dumps(page,ensure_ascii=False,separators=(",",":")))<=config.agent.max_tool_context_chars
            collected.append(page["text"])
            if page["next_offset"] is None:
                break
            args["offset"]=page["next_offset"]
        assert original in "".join(collected)


async def test_index_configuration_cannot_silently_change(memory,config,store):
    different=Memory(store,memory.index,memory.embedder,
                     config.memory.model_copy(update={"chunk_chars":800}),config.embedding,EventBus(store))
    with pytest.raises(ConfigurationError):
        await different.initialize()


async def test_schema_migration_version_guard(config):
    store=Store(config.database)
    try:
        with pytest.raises(ConfigurationError):
            await store.check_schema()
        await store.migrate()
        await store.call(lambda conn: conn.execute(update(s.schema_revision).values(revision=999)))
        with pytest.raises(ConfigurationError):
            await store.check_schema()
        with pytest.raises(ConfigurationError):
            await store.migrate()
    finally:
        await store.close()


@pytest.mark.parametrize("url", ["mysql://localhost/test","sqlite:///:memory:"])
def test_unsupported_databases(url):
    with pytest.raises(ConfigurationError):
        Store(DatabaseConfig(url=url))


async def test_manage_help_bad_command_and_migrate(config,monkeypatch,capsys):
    assert await main(["help"])==0
    assert "migrate" in capsys.readouterr().out
    assert await main(["not-a-command"])==2
    monkeypatch.setenv("DATABASE_URL",config.database.url)
    assert await main(["migrate"])==0
    store=Store(config.database)
    try:
        await store.check_schema()
    finally:
        await store.close()


def test_json_event_formatter_only_selected_metadata():
    record=logging.LogRecord("perennial_agent",logging.INFO,"test.py",1,"agent_event",(),None)
    record.agent_event={"kind":"model_request"}
    record.private="DO NOT INCLUDE"
    result=json.loads(JsonEventFormatter().format(record))
    assert result["agent_event"]=={"kind":"model_request"}
    assert "private" not in result and "DO NOT INCLUDE" not in str(result)


@pytest.mark.parametrize("vectors,count,dimensions", [([],1,2),([[0,0]],1,2),([[1]],1,2),([[float('nan'),1]],1,2),([[True,1]],1,2)])
def test_worker_vector_validation(vectors,count,dimensions):
    with pytest.raises(ProtocolError):
        Memory._validate_vectors(vectors,count,dimensions)


async def test_database_cannot_share_job_queue_across_different_collections(memory,config,store):
    other=Memory(store,memory.index,memory.embedder,
                 config.memory.model_copy(update={"collection":"another_collection"}),
                 config.embedding,EventBus(store))
    with pytest.raises(ConfigurationError,match="One SQL database"):
        await other.initialize()


async def test_competing_index_profiles_are_serialized(store):
    results=await asyncio.gather(store.register_index_profile("one","hash"),
                                 store.register_index_profile("two","hash"),
                                 return_exceptions=True)
    assert sum(isinstance(result,ConfigurationError) for result in results)==1
    assert sum(result is None for result in results)==1
