from __future__ import annotations

import asyncio

import pytest
from pydantic import ValidationError

from continuum_agent import AgentSDK
from continuum_agent.config import AgentConfig, EndpointConfig, MemoryConfig, SDKConfig
from continuum_agent.errors import ConversationBusy, LeaseLost
from continuum_agent.events import EventBus
from continuum_agent.leases import run_leased
from continuum_agent.tools import TOOL_SCHEMAS, parse_arguments
from continuum_agent.types import Completion, ToolResult
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter, tool_completion


async def test_event_observer_failure_does_not_break_persistence(store, caplog):
    await store.create_conversation("c", "system", owner_id="test-owner")
    async def broken(event):
        raise RuntimeError("observer-only failure")
    bus=EventBus(store, broken)
    await bus.emit("c","progress",{"n":1})
    assert len(await store.list_events("c"))==1
    assert "agent_event_callback_failed" in caplog.text
    assert "observer-only failure" not in caplog.text


async def test_event_observer_timeout(store):
    await store.create_conversation("c", "system", owner_id="test-owner")
    async def blocked(event):
        await asyncio.Event().wait()
    bus=EventBus(store, blocked, callback_timeout=0.01)
    await asyncio.wait_for(bus.emit("c","progress"),1)
    assert len(await store.list_events("c"))==1


async def test_event_watch_cursor_and_follow(store):
    await store.create_conversation("c", "system", owner_id="test-owner")
    bus=EventBus(store)
    for n in range(3):
        await bus.emit("c","progress",{"n":n})
    assert [e.id async for e in bus.watch("c",after=1,follow=False)]==[2,3]
    stream=bus.watch("c",after=3,poll_seconds=.01)
    reader=asyncio.create_task(anext(stream))
    await bus.emit("c","progress",{"n":3})
    assert (await asyncio.wait_for(reader,1)).id==4
    await stream.aclose()
    with pytest.raises(ValueError):
        await anext(bus.watch("c",after=-1))


async def test_lease_heartbeat_and_cancellation_releases(store):
    started=asyncio.Event()
    async def work(lease):
        started.set()
        # Several renewal intervals, with margin. The authority window has to stay wide
        # enough for a renewal round trip even when the whole suite is competing for the
        # database thread: a 0.15 s window flaked under load, and the assertion here is
        # "renewals keep it alive", not "the scheduler is precise to tens of milliseconds".
        await asyncio.sleep(1.8)
        return lease.fence
    # TTL is intentionally small to prove multiple renewals keep it alive.
    assert await run_leased(store,"resource",.6,work)==1
    assert (await store.acquire("resource",10)).fence==2


async def test_heartbeat_loss_cancels_work(store,monkeypatch):
    stopped=asyncio.Event()
    async def renew(lease):
        return False
    monkeypatch.setattr(store,"renew",renew)
    async def work(lease):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    with pytest.raises(LeaseLost):
        await run_leased(store,"resource",.03,work)
    assert stopped.is_set()
    assert await store.acquire("resource",10)


async def test_lease_contention_wait_and_cancellation(store):
    lease=await store.acquire("resource",5)
    async def work(acquired):
        return acquired.fence
    with pytest.raises(ConversationBusy):
        await run_leased(store,"resource",5,work)
    async def release():
        await asyncio.sleep(.02)
        await store.release(lease)
    task=asyncio.create_task(release())
    assert await run_leased(store,"resource",5,work,wait_seconds=1)==2
    await task
    started=asyncio.Event()
    async def blocked(acquired):
        started.set()
        await asyncio.Event().wait()
    task=asyncio.create_task(run_leased(store,"resource",5,blocked))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await store.acquire("resource",5)


async def test_wrong_conversation_lease_cannot_mutate_run_or_tool(store):
    for name in ("a","b"):
        await store.create_conversation(name,"system", owner_id="test-owner")
    a=await store.acquire("run:a",30)
    b=await store.acquire("run:b",30)
    with pytest.raises(LeaseLost):
        await store.start_run(a,"b","text","request")
    run=await store.start_run(b,"b","text","request")
    with pytest.raises(LeaseLost):
        await store.record_completion(a,"b",run["id"],Completion("done"))
    with pytest.raises(LeaseLost):
        await store.set_run_status(a,run["id"],"completed")
    await store.record_completion(b,"b",run["id"],tool_completion("run_command",{"command":"pwd"}))
    tool=(await store.pending_tools(run["id"]))[0]
    with pytest.raises(LeaseLost):
        await store.mark_tool_running(a,tool["key"])
    with pytest.raises(LeaseLost):
        await store.mark_tool_uncertain(a,tool["key"],"error")
    with pytest.raises(LeaseLost):
        await store.record_summary_attempt(a,"b",run["id"],1,"full",{},None,10)


@pytest.mark.parametrize("name,args", [
    ("read_history",'{"start_id":1,"start_id":2}'),
    ("search_history",'{"query":"x","limit":NaN}'),
    ("search_history",'{"query":"x","conversation_id":"victim"}'),
    ("run_command",'{"command":"x","timeout_seconds":-1}'),
    ("execute_skill",'{"name":"unexpected"}'),
    ("unknown",'{}'),
    ("read_history",'[]'),
    ("read_history",'{invalid'),
])
def test_tool_argument_hardening(name,args):
    with pytest.raises((ValueError,TypeError)):
        parse_arguments(name,args)


def test_tools_are_schema_scoped():
    assert {tool["function"]["name"] for tool in TOOL_SCHEMAS}=={"search_history","read_history","read_tool_result","run_command","execute_skill"}
    for tool in TOOL_SCHEMAS:
        schema=tool["function"]["parameters"]
        assert "conversation_id" not in schema["properties"]
        assert schema["additionalProperties"] is False


@pytest.mark.parametrize("kwargs", [{"base_url":"file:///tmp"},{"base_url":"http://user:secret@localhost"},{"extra_body":{"messages":[]}}])
def test_endpoint_configuration_guardrails(kwargs):
    with pytest.raises(ValidationError):
        EndpointConfig(**kwargs)


def test_configuration_and_env(monkeypatch):
    with pytest.raises(ValidationError):
        MemoryConfig(qdrant_url="ftp://localhost")
    with pytest.raises(ValidationError):
        AgentConfig(context_window=1024,max_output_tokens=1024)
    monkeypatch.setenv("MODEL_BASE_URL","http://localhost:9999/v1")
    monkeypatch.setenv("MODEL_NAME","local-test")
    monkeypatch.setenv("EMBEDDING_DIMENSIONS","4")
    monkeypatch.setenv("EMBEDDING_WORKERS","0")
    cfg=SDKConfig.from_env()
    assert cfg.model.model=="local-test" and cfg.embedding.dimensions==4
    assert cfg.embedding.base_url==cfg.model.base_url and cfg.memory.embedding_workers==0


async def test_invalid_model_finish_reason_and_usage_not_logged(config):
    # A `tool_calls` finish with no calls is an empty response, not a failed run.
    model=ScriptedModel([Completion("text",finish_reason="tool_calls"),Completion("recovered")])
    async with AgentSDK(config,model=model,embedder=FakeEmbedder(),index=FakeIndex(),token_counter=TestCounter()) as sdk:
        assert (await sdk.as_owner("test-owner").run("bad","request")).status=="completed"
    model=ScriptedModel([Completion("ok",usage={"total_tokens":10,"private":"NEVER LOG ME"})])
    async with AgentSDK(config,model=model,embedder=FakeEmbedder(),index=FakeIndex(),token_counter=TestCounter()) as sdk:
        await sdk.as_owner("test-owner").run("good","request")
        events=await sdk.store.list_events("good")
        event=next(e for e in events if e.kind=="model.generation.completed")
        assert event.data["usage"]=={"total_tokens":10}


def test_tool_results_validation():
    with pytest.raises(TypeError):
        ToolResult.from_value(object())
    assert ToolResult.from_value({"ok":True}).content=='{"ok":true}'
