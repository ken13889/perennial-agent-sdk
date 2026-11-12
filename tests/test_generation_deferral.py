"""Gate waits are durable, unbounded, and never acknowledge an unsent prompt."""
import asyncio

import pytest
from sqlalchemy import func, select, update

from continuum_agent import Completion, GenerationDeferred, GenerationHooks
from continuum_agent import schema as s
from tests.helpers import ScriptedModel
from tests.orch import make_sdk


@pytest.mark.parametrize("reason", ["", "free text", "A", "secret\n", "x" * 65])
def test_deferral_reason_is_a_machine_label(reason):
    with pytest.raises(ValueError):
        GenerationDeferred(reason)


@pytest.mark.parametrize("delay", [-1, float("nan"), float("inf"), True])
def test_deferral_delay_is_finite_and_nonnegative(delay):
    with pytest.raises(ValueError):
        GenerationDeferred("credit", delay)


async def work_row(sdk):
    return await sdk.store.call(lambda conn: dict(conn.execute(select(s.conversation_work)
        .where(s.conversation_work.c.conversation_id == "c")).mappings().one()), write=False)


async def test_defers_twice_then_allows_and_stale_wakeup_is_harmless(config):
    attempts = []
    async def before(request):
        attempts.append(request)
        if len(attempts) <= 2:
            raise GenerationDeferred("credit", 42)

    model = ScriptedModel([Completion("done")])
    async with make_sdk(config, model, generation_hooks=GenerationHooks(before_generation=before)) as sdk:
        owner = sdk.as_owner("alice")
        first = await owner.run("c", "go")
        assert first.status == "paused" and first.reason == "awaiting_generation_gate"
        assert first.steps == 0 and model.calls == []
        delay = await sdk.store.call(lambda conn: conn.scalar(select(
            s.conversation_work.c.retry_at).where(s.conversation_work.c.conversation_id == "c"))
            - sdk.store._now(conn), write=False)
        assert 40 < delay <= 42
        assert await sdk.store.call(lambda conn: conn.scalar(select(func.count())
            .select_from(s.model_requests)), write=False) == 0
        assert (await owner.resume("c")).status == "paused"
        stale = await work_row(sdk)
        assert (await owner.resume("c")).content == "done"
        await sdk._handle_work(stale)
        assert len(attempts) == 3 and len(model.calls) == 1
        state = await sdk.store.run_async_state(first.run_id)
        assert state["gate_attempts"] == 0
        events = [e for e in await sdk.store.list_events("c") if e.kind == "model.generation.deferred"]
        assert len(events) == 2
        assert [e.data["attempt"] for e in events] == [1, 2]
        assert all(e.data["retry_in_seconds"] == 42 for e in events)
        assert {r.owner_id for r in attempts} == {"alice"}


async def test_counter_survives_restart_and_backoff_doubles_and_caps(config, monkeypatch):
    monkeypatch.setattr("continuum_agent.sdk.random.uniform", lambda a, b: 1)
    config = config.model_copy(update={"agent": config.agent.model_copy(update={
        "gate_retry_base_seconds": 10, "gate_retry_max_seconds": 25})})
    async def before(request):
        raise GenerationDeferred("credit")
    hooks = GenerationHooks(before_generation=before)
    async with make_sdk(config, ScriptedModel([]), generation_hooks=hooks) as first:
        run = await first.as_owner("alice").run("c", "go")
    async with make_sdk(config, ScriptedModel([]), generation_hooks=hooks) as second:
        for _ in range(3):
            result = await second.as_owner("alice").resume("c")
            assert result.status == "paused"
        assert (await second.store.run_async_state(run.run_id))["gate_attempts"] == 4
        events = [e for e in await second.store.list_events("c") if e.kind == "model.generation.deferred"]
        assert [e.data["retry_in_seconds"] for e in events] == [10, 20, 25, 25]


async def test_hook_error_retries_without_leaking_message(config):
    attempts = 0
    async def before(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise ValueError("PRIVATE_EXCEPTION_BODY")
    model = ScriptedModel([Completion("done")])
    async with make_sdk(config, model, generation_hooks=GenerationHooks(before_generation=before)) as sdk:
        assert (await sdk.as_owner("alice").run("c", "go")).status == "paused"
        events = await sdk.store.list_events("c")
        event = next(e for e in events if e.kind == "model.generation.deferred")
        assert event.data["cause"] == "hook_error" and event.data["reason"] == "ValueError"
        assert "PRIVATE_EXCEPTION_BODY" not in str([e.data for e in events])
        assert (await sdk.as_owner("alice").resume("c")).content == "done"


async def test_automatic_wakeup_works_with_background_tools_disabled(config):
    assert not config.async_tools.enabled
    calls = 0
    async def before(request):
        nonlocal calls
        calls += 1
        if calls < 3:
            raise GenerationDeferred("credit", 60)
    model = ScriptedModel([Completion("done")])
    async with make_sdk(config, model, generation_hooks=GenerationHooks(before_generation=before)) as sdk:
        result = await sdk.as_owner("alice").run("c", "go")
        for _ in range(2):
            await sdk.store.call(lambda conn: conn.execute(update(s.conversation_work).values(retry_at=0)))
            rows = await sdk.store.pending_work_conversations(gate_only=True)
            assert len(rows) == 1
            await sdk._handle_work(rows[0])
        assert len(model.calls) == 1
        assert (await sdk.as_owner("alice").get_run_result("c", result.run_id)).status == "completed"


async def test_scheduler_consumes_gate_work_without_async_tools(config):
    completed = asyncio.Event()
    calls = 0
    async def before(request):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise GenerationDeferred("credit", 0)
        completed.set()
    model = ScriptedModel([Completion("done")])
    async with make_sdk(config, model, generation_hooks=GenerationHooks(before_generation=before)) as sdk:
        await sdk.as_owner("alice").run("c", "go")
        await asyncio.wait_for(completed.wait(), 5)
        for _ in range(500):
            if (await sdk.as_owner("alice").status("c"))["status"] == "completed":
                break
            await asyncio.sleep(0.01)
        assert len(model.calls) == 1
        assert calls == 2


@pytest.mark.parametrize("hook_error", [False, True])
async def test_summary_gate_defers_the_run_and_preserves_history(config, hook_error):
    config = config.model_copy(update={"agent": config.agent.model_copy(update={"compaction_ratio": 0.1})})
    refused = False
    async def before(request):
        nonlocal refused
        if request.kind == "summary" and not refused:
            refused = True
            if hook_error:
                raise ValueError("private summary rejection")
            raise GenerationDeferred("credit", 120)
    model = ScriptedModel([Completion("first"), Completion("second")])
    async with make_sdk(config, model, generation_hooks=GenerationHooks(before_generation=before)) as sdk:
        owner = sdk.as_owner("alice")
        await owner.run("c", "history " * 3000, history_search=False)
        before_rows = await sdk.store.read_messages("c")
        result = await owner.run("c", "continue", history_search=False)
        assert result.reason == "awaiting_generation_gate" and result.steps == 0
        assert len(model.calls) == 1
        assert (await sdk.store.conversation("c"))["summary_until"] == 0
        assert (await sdk.store.read_messages("c"))[:len(before_rows)] == before_rows
        assert (await owner.resume("c")).content == "second"
        assert any(call["summarizing"] for call in model.calls)
        assert (await sdk.store.run_async_state(result.run_id))["gate_attempts"] == 0
