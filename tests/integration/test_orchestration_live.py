"""Orchestration guarantees against real PostgreSQL (row locks, SKIP LOCKED, real races).

SQLite serialises every writer, so races that PostgreSQL permits cannot happen there. These
tests exist to show the compare-and-set and locking choices hold under real concurrency.
"""
from __future__ import annotations

import asyncio
import os
from uuid import uuid4

import pytest
import pytest_asyncio

from perennial_agent import (
    AgentSDK,
    Completion,
    DatabaseConfig,
    EmbeddingConfig,
    ExternalSignal,
    MemoryConfig,
    SDKConfig,
    ToolPending,
)
from perennial_agent.responses import Principal, ResponsesConfig, ResponsesService
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter, tool_completion

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def pg_config(isolated_database_url):
    database_url = isolated_database_url
    if not database_url:
        if os.getenv("REQUIRE_INTEGRATION") == "1":
            pytest.fail("REQUIRE_INTEGRATION=1 but TEST_DATABASE_URL is missing")
        pytest.skip("Real PostgreSQL URL not supplied")
    if not database_url.startswith("postgresql+psycopg:"):
        pytest.fail("Integration suite requires PostgreSQL, not SQLite")
    return SDKConfig(database=DatabaseConfig(url=database_url, auto_migrate=True, workers=16),
                     embedding=EmbeddingConfig(dimensions=4),
                     memory=MemoryConfig(embedding_workers=0))


def worker(config, model, **kwargs) -> AgentSDK:
    kwargs.setdefault("run_command", accept)
    return AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                    token_counter=TestCounter(), **kwargs)


async def accept(arguments, context):
    return ToolPending(external_job_id="job-" + context.conversation_id[:8], executor_ref="gw")


def builder() -> ScriptedModel:
    return ScriptedModel([tool_completion("run_command", {"command": "build"}, "b"),
                          Completion("built")])


async def test_two_workers_hand_a_waiting_run_over_on_postgres(pg_config):
    cid = "pg-" + uuid4().hex
    async with worker(pg_config, builder(), run_command=accept) as a:
        waiting = await a.as_owner("test-owner").run(cid, "build it")
        assert waiting.status == "waiting_tool"
        key = waiting.waiting_on[0]
    async with worker(pg_config, ScriptedModel([Completion("all good")])) as b:
        await b.as_owner("test-owner").submit_tool_result(cid, execution_key=key, result="done", executor_ref="gw")
        assert cid in [r.conversation_id for r in await b.as_system().list_runnable(500)]
        assert (await b.as_owner("test-owner").resume(cid)).content == "all good"
        assert cid not in [r.conversation_id for r in await b.as_system().list_runnable(500)]


async def test_parallel_duplicate_and_conflicting_results_on_postgres(pg_config):
    cid = "pg-" + uuid4().hex
    async with worker(pg_config, builder(), run_command=accept) as sdk:
        key = (await sdk.as_owner("test-owner").run(cid, "build it")).waiting_on[0]
        same = await asyncio.gather(*(sdk.as_owner("test-owner").submit_tool_result(
            cid, execution_key=key, result="same", executor_ref="gw") for _ in range(16)))
        assert sorted(r.status for r in same).count("accepted") == 1
        mixed = await asyncio.gather(*(sdk.as_owner("test-owner").submit_tool_result(
            cid, execution_key=key, result=f"different-{i}", executor_ref="gw")
            for i in range(6)), return_exceptions=True)
        assert all(isinstance(m, BaseException) for m in mixed), "all conflicts rejected"
        assert (await sdk.as_owner("test-owner").resume(cid)).status == "completed"
        replies = [m for m in await sdk.store.read_messages(cid) if m.role == "tool"]
        assert [m.content for m in replies] == ["same"]


async def test_a_result_racing_the_runner_is_never_lost(pg_config):
    """Submit lands at every point between 'executor accepted' and 'run released'."""
    for attempt in range(8):
        cid = f"pg-race-{attempt}-" + uuid4().hex
        holder: dict[str, AgentSDK] = {}

        async def on_event(event, cid=cid, holder=holder, attempt=attempt):
            if event.kind == "tool.awaiting_completion":
                await asyncio.sleep(0.001 * (event.data["blocking"] and attempt % 4))
                await holder["sdk"].as_owner("test-owner").submit_tool_result(
                    cid, execution_key=event.data["execution_key"], result="instant",
                    executor_ref="gw")
        async with worker(pg_config, builder(), run_command=accept, on_event=on_event) as sdk:
            holder["sdk"] = sdk
            result = await sdk.as_owner("test-owner").run(cid, "build it")
            if result.status != "completed":
                # The run was released first; the result still made it resumable.
                assert result.status == "waiting_tool" or (await sdk.as_owner("test-owner").status(cid))[
                    "run_state"] in {"queued", "waiting_tool"}
                assert (await sdk.as_owner("test-owner").resume(cid)).status == "completed"
            replies = [m for m in await sdk.store.read_messages(cid) if m.role == "tool"]
            assert [m.content for m in replies] == ["instant"]


async def test_concurrent_resumes_run_the_model_once(pg_config):
    cid = "pg-" + uuid4().hex
    model = ScriptedModel([Completion("ran once")])
    async with worker(pg_config, model) as a, worker(pg_config, model) as b, \
            worker(pg_config, model) as c:
        await a.as_owner("test-owner").enqueue(cid, "work", request_id="r")
        outcomes = await asyncio.gather(a.as_owner("test-owner").resume(cid), b.as_owner("test-owner").resume(cid), c.as_owner("test-owner").resume(cid),
                                        return_exceptions=True)
        assert len(model.calls) == 1
        assert any(getattr(o, "status", None) == "completed" for o in outcomes)


async def test_signal_deduplication_and_event_order_under_concurrency(pg_config):
    cid = "pg-" + uuid4().hex
    async with worker(pg_config, ScriptedModel([])) as sdk:
        await sdk.as_owner("test-owner").create_conversation(cid)
        same = await asyncio.gather(*(sdk.as_owner("test-owner").submit_signal(cid, ExternalSignal(
            event_id="dup", event_type="timer.triggered", source="clock",
            delivery={"attempt": i})) for i in range(10)))
        assert sorted(r.status for r in same).count("queued") == 1
        assert len({r.seq for r in same}) == 1
        await asyncio.gather(*(sdk.as_owner("test-owner").submit_signal(cid, ExternalSignal(
            event_id=f"e{i}", event_type="timer.triggered", source="clock")) for i in range(20)))
        seqs = sorted(s["seq"] for s in await sdk.as_owner("test-owner").pending_signals(cid, limit=100))
        assert seqs == list(range(1, 22)), "sequence numbers are unique and gap-free"
        events = (await sdk.as_owner("test-owner").read_events(cid, 0, limit=1000)).events
        assert [e.id for e in events] == list(range(1, len(events) + 1))
        assert len({e.uid for e in events}) == len(events)


async def test_response_lineage_branches_share_history_under_postgres_concurrency(pg_config):
    async with worker(pg_config, ScriptedModel([
            Completion("first")] + [Completion(f"answer {i}") for i in range(4)])) as sdk:
        service = ResponsesService(sdk, ResponsesConfig())
        principal = Principal("pg-" + uuid4().hex)
        first = await service.create(principal, {"model": "perennial-local", "input": "start"})
        outcomes = await asyncio.gather(*(service.create(principal, {
            "model": "perennial-local", "previous_response_id": first["id"],
            "input": f"branch {i}"}) for i in range(4)), return_exceptions=True)
        # Continuing an older response is a branch, never a 409 and never two responses
        # in one slot: exactly one continuation in place and three new conversations.
        assert all(not isinstance(o, BaseException) for o in outcomes), outcomes
        conversations = {o["conversation"]["id"] for o in outcomes}
        assert len(conversations) == 4
        assert first["conversation"]["id"] in conversations
        await service.close()


async def test_overdue_waits_are_expired_once_even_with_several_reconcilers(pg_config):
    cid = "pg-" + uuid4().hex

    async def short_deadline(arguments, context):
        return ToolPending(external_job_id="slow", executor_ref="gw", deadline_seconds=0.05)
    async with worker(pg_config, builder(), run_command=short_deadline) as a, \
            worker(pg_config, ScriptedModel([])) as b:
        await a.as_owner("test-owner").run(cid, "build it")
        await asyncio.sleep(0.2)
        counts = await asyncio.gather(a.as_system().reconcile_pending_tools(), b.as_system().reconcile_pending_tools(),
                                      a.as_system().reconcile_pending_tools())
        assert sum(counts) >= 1
        assert (await a.as_owner("test-owner").status(cid))["run_state"] == "needs_recovery"
        events = [e.kind for e in (await a.as_owner("test-owner").read_events(cid, 0, limit=500)).events]
        assert events.count("tool.requires_recovery") == 1


async def test_concurrent_retries_with_one_idempotency_key_create_one_response(pg_config):
    async with worker(pg_config, ScriptedModel([Completion("once")])) as sdk:
        service = ResponsesService(sdk, ResponsesConfig())
        principal = Principal("pg-" + uuid4().hex)
        body = {"model": "perennial-local", "input": "charge the card once"}
        outcomes = await asyncio.gather(*(service.create(
            principal, body, idempotency_key="retry-1") for _ in range(6)),
            return_exceptions=True)
        assert all(isinstance(o, dict) for o in outcomes), outcomes
        assert len({o["id"] for o in outcomes}) == 1
        await service.close()
