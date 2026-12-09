"""Real PostgreSQL + Qdrant tests. No fake database/vector engine.

The deterministic embedder avoids a GPU/model dependency; these tests verify vector
storage and ranking integration, not learned semantic quality. Set both TEST_* URLs.
"""
from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

from perennial_agent import (
    AgentSDK,
    AttachmentConfig,
    DatabaseConfig,
    EmbeddingConfig,
    MemoryConfig,
    SDKConfig,
)
from perennial_agent import schema as schema
from perennial_agent.events import EventBus
from perennial_agent.memory import Memory
from perennial_agent.qdrant import QdrantIndex
from perennial_agent.store import Store
from perennial_agent.types import Completion, ToolResult
from tests.conftest import append_messages
from tests.helpers import FakeEmbedder, ScriptedModel, TestCounter, tool_completion

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def live(isolated_database_url):
    database_url, qdrant_url = isolated_database_url, os.getenv("TEST_QDRANT_URL")
    if not database_url or not qdrant_url:
        if os.getenv("REQUIRE_INTEGRATION") == "1":
            pytest.fail("REQUIRE_INTEGRATION=1 but TEST_DATABASE_URL/TEST_QDRANT_URL missing")
        pytest.skip("Real PostgreSQL/Qdrant URLs not supplied")
    if not database_url.startswith("postgresql+psycopg:"):
        pytest.fail("Integration suite requires PostgreSQL, not SQLite")
    collection = "test_" + uuid4().hex
    config = SDKConfig(database=DatabaseConfig(url=database_url), embedding=EmbeddingConfig(dimensions=4),
                       memory=MemoryConfig(qdrant_url=qdrant_url, collection=collection, embedding_workers=0,
                                           chunk_chars=400, overlap_chars=40, max_chunks_per_conversation=4))
    store = Store(config.database)
    index = QdrantIndex(config.memory, config.embedding)
    deadline = asyncio.get_running_loop().time() + 90
    async with httpx.AsyncClient(timeout=3) as client:
        while True:
            try:
                (await client.get(qdrant_url.rstrip("/") + "/readyz")).raise_for_status()
                break
            except (httpx.HTTPError, OSError):
                if asyncio.get_running_loop().time() >= deadline:
                    raise
                await asyncio.sleep(.5)
    await store.migrate()
    memory = Memory(store,index,FakeEmbedder(),config.memory,config.embedding,EventBus(store))
    await memory.initialize()
    try:
        yield config, store, memory, index
    finally:
        await memory.close()
        async with httpx.AsyncClient(timeout=10) as client:
            await client.delete(qdrant_url.rstrip("/") + "/collections/" + collection)
        await index.close()
        # Scope cleanup to this fixture's namespace. Never drop a database or
        # unrelated transcripts; no stale jobs from another collection can remain.
        def cleanup(connection):
            prefix = collection + "-"
            connection.execute(delete(schema.run_async_state).where(
                schema.run_async_state.c.run_id.in_(select(schema.runs.c.id).where(
                    schema.runs.c.conversation_id.startswith(prefix, autoescape=True)))))
            for table in reversed(schema.metadata.sorted_tables):
                if "conversation_id" in table.c:
                    connection.execute(delete(table).where(table.c.conversation_id.startswith(prefix, autoescape=True)))
            connection.execute(delete(schema.conversations).where(schema.conversations.c.id.startswith(prefix, autoescape=True)))
            connection.execute(delete(schema.leases).where(
                schema.leases.c.resource.startswith("run:" + prefix, autoescape=True)
                | schema.leases.c.resource.startswith("memory:" + prefix, autoescape=True)))
            connection.execute(delete(schema.index_profiles).where(schema.index_profiles.c.collection == collection))
        await store.call(cleanup)
        await store.close()


async def test_native_bm25_then_rrf_tenant_filter_and_retention(live):
    config, store, memory, index = live
    a, b = config.memory.collection + "-a", config.memory.collection + "-b"
    messages = await append_messages(store,a,["Zebra compile failure fixed in worker.py", "Ship the repair after tests pass"])
    foreign = await append_messages(store,b,["Zebra secret from another conversation"])
    await memory.archive(a,messages,"test")
    await memory.archive(b,foreign,"test")
    search = await memory.search(a,"Zebra")
    assert search["mode"] == "bm25" and search["hits"][0]["message_id"] == 1
    assert "secret" not in str(search)
    while await memory.process_embedding_batch():
        pass
    search = await memory.search(a,"Zebra")
    assert search["mode"] == "hybrid" and search["hits"]
    semantic = await memory.search(a,"Zebra", mode="semantic")
    assert semantic["mode"] == "semantic" and semantic["hits"]
    more = await append_messages(store,a,[f"new record {i}" for i in range(6)])
    await memory.archive(a,more,"test")
    assert len(await index.point_ids(a)) == 4
    assert "Zebra" in (await memory.read(a,1))["text"]
    assert len(await index.point_ids(b)) == 1


async def test_postgres_multi_store_fencing_atomic_ids_and_job_claims(live):
    config, store, memory, index = live
    other = Store(config.database)
    conversation = config.memory.collection + "-concurrency"
    try:
        await asyncio.gather(store.migrate(), other.migrate())
        await store.create_conversation(conversation,"system", owner_id="test-owner")
        leases = await asyncio.gather(store.acquire("run:"+conversation,30), other.acquire("run:"+conversation,30))
        assert sum(lease is not None for lease in leases)==1
        lease=next(item for item in leases if item)
        messages=await asyncio.gather(*[store.append_message(lease,conversation,role="user",content=f"entry {i}") for i in range(30)])
        assert sorted(m.id for m in messages)==list(range(1,31))
        await store.release(lease)
        await memory.archive(conversation,sorted(messages,key=lambda m:m.id),"test")
        jobs1,jobs2=await asyncio.gather(store.claim_jobs(2,30,4),other.claim_jobs(2,30,4))
        assert len(jobs1)+len(jobs2)==4
        assert all(j["conversation_id"] == conversation for j in jobs1 + jobs2)
        assert not ({j["chunk_id"] for j in jobs1}&{j["chunk_id"] for j in jobs2})
    finally:
        await other.close()


async def test_postgres_end_to_end_sdk_compaction_and_restart(live):
    config, store, memory, index=live
    config=config.model_copy(update={"agent":config.agent.model_copy(update={
        "context_window":9000,"max_output_tokens":700,"summary_output_tokens":2000,
        "safety_tokens":100,"compaction_ratio":.6,"max_tool_context_chars":16000,
    })})
    from perennial_agent import ToolResultConfig
    config = config.model_copy(update={"tool_results": ToolResultConfig(inline_max_chars=16000)})
    conversation=config.memory.collection + "-sdk"
    model=ScriptedModel([tool_completion("run_command",{"command":"first"},"one"),
                         tool_completion("run_command",{"command":"second"},"two"),Completion("verified")])
    async def execute(arguments, context):
        return "unique diagnosis " + "x"*14000
    async with AgentSDK(config,model=model,embedder=FakeEmbedder(),index=index,
                        token_counter=TestCounter(),run_command=execute) as sdk:
        result=await sdk.as_owner("test-owner").run(conversation,"Run both checks",request_id="stable-request")
        assert result.content=="verified"
        assert (await sdk.as_owner("test-owner").status(conversation))["summary_until"]>0
    async with AgentSDK(config,model=ScriptedModel([]),embedder=FakeEmbedder(),index=index,
                        token_counter=TestCounter(),run_command=execute) as sdk:
        result=await sdk.as_owner("test-owner").run(conversation,"Run both checks",request_id="stable-request")
        assert result.content=="verified" and result.status=="completed"
        assert len(await sdk.store.read_messages(conversation))==6


async def test_postgres_supervised_execution_persistence(live):
    """Supervised execution must work on real PostgreSQL, not only SQLite.

    The pending-work query builds its clock expression per dialect, and a Python
    conditional-expression precedence mistake there produced valid SQLite and invalid
    PostgreSQL. This test exists so that class of bug fails here instead of in a live
    run.
    """
    config, store, memory, index = live
    conversation = config.memory.collection + "-jobs"
    await store.create_conversation(conversation, "system", owner_id="test-owner")
    lease = await store.acquire("run:" + conversation, 60)
    assert lease is not None
    try:
        run = await store.start_run(lease, conversation, "supervise", "req-jobs")
        await store.record_completion(lease, conversation, run["id"], tool_completion("run_command", {"command": "x"}))
        execution = (await store.pending_tools(run["id"]))[0]
        job = await store.register_execution(
            lease, conversation, run_id=run["id"], execution_key=execution["key"],
            tool_name="run_command", arguments={}, requested_mode="background",
            background_visible=True,
        )
        claimed = await store.claim_job(job["id"], "owner-1", 30)
        assert claimed is not None and claimed["state"] == "running"
        done = await store.settle_job(job["id"], "owner-1", None, state="completed",
                                      content="payload")
        assert done["state"] == "completed"

        # The scheduler entry point: this is the query that must be valid PostgreSQL.
        pending = await store.pending_work_conversations()
        assert any(row["conversation_id"] == conversation for row in pending)

        work = await store.pending_work(conversation)
        assert await store.claim_work(conversation, generation_window=10,
                                      revision=int(work["pending_revision"]))
        await store.ack_work(conversation, int(work["pending_revision"]))
        remaining = await store.pending_work_conversations()
        assert all(row["conversation_id"] != conversation for row in remaining)

        # Character-based retrieval coverage must also hold on PostgreSQL.
        acknowledged = await store.acknowledge_retrieval(
            conversation, job["id"], start_char=0, end_char=len("payload"),
            model_message_id=None)
        assert acknowledged["retrieved_at"] is not None
        await store.finish_tool(lease, execution["key"], ToolResult("payload"))
        await store.materialize_job_archive(lease, conversation, job["id"])
        archived = await store.archive_jobs(conversation, [job["id"]])
        assert archived["archived"] == [job["id"]]
    finally:
        await store.release(lease)

async def test_delete_and_fork_real_qdrant_points(live):
    config, store, memory, index = live
    source = config.memory.collection + '-delete-source'
    fork = config.memory.collection + '-fork'
    other = config.memory.collection + '-other'
    async with AgentSDK(config, model=ScriptedModel([Completion('answer')]), embedder=FakeEmbedder(),
                        index=index, token_counter=TestCounter()) as sdk:
        scope = sdk.as_owner('alice')
        await scope.run(source, 'source content')
        await memory.archive(source, await sdk.store.read_messages(source), 'test')
        await scope.create_conversation(other)
        lease = await sdk.store.acquire('run:' + other, 30)
        await sdk.store.append_message(lease, other, role='user', content='keep other')
        await sdk.store.release(lease)
        await memory.archive(other, await sdk.store.read_messages(other), 'test')
        assert await index.point_ids(source)
        await scope.fork_conversation(source, fork)
        # A branch stores no history, so it owns no index points of its own; its
        # inherited history is searched through the lineage.
        assert not await index.point_ids(fork)
        assert [m.content for m in await sdk.store.read_messages(fork)]
        await scope.delete_conversation(fork)
        await scope.delete_conversation(source)
        assert not await index.point_ids(source)
        assert await index.point_ids(other)

async def test_operator_query_and_cli_on_postgres(live, monkeypatch):
    import perennial_agent.manage as manage
    from tests.test_operators import quiet_scheduler, seed_run
    config, store, memory, index = live
    owner = 'operator-' + uuid4().hex
    cid = config.memory.collection + '-operator'
    def factory(cfg, **kwargs):
        return AgentSDK(cfg, model=ScriptedModel([]), embedder=FakeEmbedder(), index=index,
                        token_counter=TestCounter(), **kwargs)
    monkeypatch.setattr(manage, 'AgentSDK', factory)
    async with factory(config) as sdk:
        await quiet_scheduler(sdk)
        await seed_run(sdk, cid, owner, 'paused', 'awaiting_generation_gate')
        rows = await sdk.as_system().list_runs(owner_id=owner, older_than_seconds=60)
        assert len(rows) == 1 and rows[0]['execution_keys'] == ['key-' + cid]
    result, output_json = await manage.operator_command(config, ['runs', '--owner', owner, '--json'])
    assert output_json and result[0]['conversation_id'] == cid
    assert 'PRIVATE_' not in manage.format_operator_result(result, json_output=True)


async def test_a_slow_blob_write_holds_no_connection(live, tmp_path):
    """One worker: if the upload held its connection, the unrelated run could not run."""
    import threading

    config, store, memory, index = live
    cfg = config.model_copy(update={
        "attachments": AttachmentConfig(directory=str(tmp_path / "att")),
        "database": DatabaseConfig(url=config.database.url, workers=1,
                                   statement_timeout_seconds=10),
    })
    async with AgentSDK(cfg, model=ScriptedModel([Completion("done")]),
                        embedder=FakeEmbedder(), index=index,
                        token_counter=TestCounter()) as sdk:
        original = sdk.attachment_store.blobs.put_file
        entered = threading.Event()
        release = threading.Event()
        first_key: dict[str, str] = {}

        def slow(key, path):
            if not first_key:
                first_key["key"] = key
            if key == first_key["key"]:
                entered.set()
                # Held until the assertions below have passed.
                assert release.wait(30), "the slow write was never released"
            original(key, path)

        sdk.attachment_store.blobs.put_file = slow
        upload = asyncio.create_task(sdk.as_owner("alice").upload_file(
            b"payload", filename="a.bin", media_type="application/octet-stream"))
        assert await asyncio.to_thread(entered.wait, 15)
        result = await asyncio.wait_for(sdk.as_owner("bob").run("other", "hello"), 15)
        assert result.status == "completed"
        other = await asyncio.wait_for(sdk.as_owner("alice").upload_file(
            b"second", filename="b.bin", media_type="application/octet-stream"), 15)
        assert (await sdk.as_owner("alice").get_file(other["id"]))["filename"] == "b.bin"
        release.set()
        first = await asyncio.wait_for(upload, 15)
        assert (await sdk.as_owner("alice").get_file(first["id"]))["filename"] == "a.bin"


async def test_concurrent_identical_uploads_never_hit_lock_timeout(live, tmp_path):
    """Two processes, the same bytes, both writes blocked past the lock timeout."""
    import threading

    config, store, memory, index = live
    database = DatabaseConfig(url=config.database.url, workers=2,
                              statement_timeout_seconds=0.5)
    cfg = config.model_copy(update={
        "attachments": AttachmentConfig(directory=str(tmp_path / "att")),
        "database": database,
    })
    payload = b"identical over the wire"
    both = threading.Event()
    seen = {"count": 0}
    guard = threading.Lock()

    def slow(original):
        def put(key, path):
            with guard:
                seen["count"] += 1
                if seen["count"] == 2:
                    both.set()
            # Longer than lock_timeout (0.5 s). Any lock held across the transfer would
            # make the other writer fail rather than reach this barrier.
            assert both.wait(30), "the second upload never reached the write"
            original(key, path)
        return put

    async with AgentSDK(cfg, model=ScriptedModel([]), embedder=FakeEmbedder(),
                        index=index, token_counter=TestCounter()) as a, \
            AgentSDK(cfg, model=ScriptedModel([]), embedder=FakeEmbedder(),
                     index=index, token_counter=TestCounter()) as b:
        a.attachment_store.blobs.put_file = slow(a.attachment_store.blobs.put_file)
        b.attachment_store.blobs.put_file = slow(b.attachment_store.blobs.put_file)
        results = await asyncio.wait_for(asyncio.gather(
            a.as_owner("owner").upload_file(
                payload, filename="a.bin", media_type="application/octet-stream"),
            b.as_owner("owner").upload_file(
                payload, filename="b.bin", media_type="application/octet-stream")), 30)
        assert sorted(row["filename"] for row in results) == ["a.bin", "b.bin"]
        key = (await a.store.get_file(results[0]["id"], "owner"))["key"]
        assert a.attachment_store.blobs.get(key) == payload
