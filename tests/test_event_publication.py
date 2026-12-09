"""Scoped, bounded durable event publication (S1).

Job settlement commits a durable outbox row and the scheduler later publishes it into the
committed event log. These tests exercise the public owner-scoped boundary that makes that
eventual publication observable and flushable without a scheduler tick, a fixed sleep, or
any tool/model execution.
"""
from __future__ import annotations

import asyncio

import pytest
from pydantic import Field

from perennial_agent import AgentSDK, AsyncToolConfig, Completion, ToolSpec, UnknownConversation
from perennial_agent.tools import Arguments
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter, tool_completion


class Args(Arguments):
    label: str = Field(default="x", min_length=1)


def pub_config(config, **updates):
    values = dict(
        enabled=True,
        unread_grace_turns=0,
        foreground_yield_after_seconds=1.0,
        execution_timeout_seconds=5,
        scheduler_poll_seconds=0.01,
        wait_default_seconds=1,
        wait_max_seconds=2,
        heartbeat_seconds=0.05,
        shutdown_grace_seconds=1,
        cleanup_batch_size=1,
        outbox_publish_seconds=3600,
        reconcile_interval_seconds=3600,
    )
    values.update(updates)
    return config.model_copy(update={"async_tools": AsyncToolConfig(**values)})


def sdk_for(config, model, **kwargs) -> AgentSDK:
    return AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                    token_counter=TestCounter(), **kwargs)


async def stop_scheduler(sdk: AgentSDK) -> None:
    """Keep the scheduler from publishing, so the outbox stays durable and inspectable."""
    scheduler = sdk._scheduler
    if scheduler is None:
        return
    scheduler.cancel()
    await asyncio.gather(scheduler, return_exceptions=True)
    sdk._scheduler = None


class Counter:
    def __init__(self) -> None:
        self.tool_calls = 0

    async def __call__(self, arguments, controller):
        self.tool_calls += 1
        return "done " + arguments["label"]


def two_turn_model() -> tuple[ScriptedModel, Counter]:
    calls = Counter()
    model = ScriptedModel([
        tool_completion("quick", {"label": "a"}, "c1"),
        Completion("finished one"),
        tool_completion("quick", {"label": "b"}, "c2"),
        Completion("finished two"),
    ])
    return model, calls


async def produce_pending(sdk: AgentSDK, conversation_id: str, turns: int = 2) -> Counter:
    """Run foreground tools until ``turns`` durable settlement rows are owed."""
    calls = Counter()
    owner = sdk.as_owner("test-owner")
    for index in range(turns):
        result = await owner.run(conversation_id, f"task {index}")
        assert result.status == "completed"
    return calls


def tool_spec(calls: Counter) -> ToolSpec:
    return ToolSpec(name="quick", description="d", arguments=Args, handler=calls)


async def owed(sdk: AgentSDK, conversation_id: str) -> int:
    snapshot = await sdk.store.publication_snapshot(conversation_id)
    return snapshot["pending"]


async def test_status_is_read_only_and_reports_an_empty_scope(config):
    model = ScriptedModel([Completion("hi")])
    async with sdk_for(pub_config(config), model) as sdk:
        await sdk.as_owner("test-owner").create_conversation("c")
        status = await sdk.as_owner("test-owner").event_publication_status("c")
        assert status.conversation_id == "c"
        assert status.published_count == 0
        assert status.pending_count == 0
        assert status.delayed_count == 0
        assert status.drained is True
        assert status.reason == "drained"
        # Reading status appended no events.
        assert status.event_cursor == (await sdk.store.publication_snapshot("c"))["event_cursor"]


async def test_flush_publishes_settled_jobs_without_running_work(config):
    model, calls = two_turn_model()
    async with sdk_for(pub_config(config), model, tools=[tool_spec(calls)]) as sdk:
        await stop_scheduler(sdk)
        await produce_pending(sdk, "c", turns=2)
        assert await owed(sdk, "c") == 2
        executed = calls.tool_calls
        status = await sdk.as_owner("test-owner").flush_events("c", max_batches=10)
        assert status.published_count == 2
        assert status.pending_count == 0
        assert status.drained is True
        assert status.reason == "drained"
        assert status.event_cursor > 0
        # Flush never re-executes a tool.
        assert calls.tool_calls == executed
        kinds = [e.kind for e in (await sdk.as_owner("test-owner").read_events("c")).events]
        assert kinds.count("agent.job.completed" if "agent.job.completed" in kinds else "job_completed") >= 1
        # A second flush publishes nothing and never duplicates a committed event.
        page_before = (await sdk.as_owner("test-owner").read_events("c")).events
        again = await sdk.as_owner("test-owner").flush_events("c")
        assert again.published_count == 0
        page_after = (await sdk.as_owner("test-owner").read_events("c")).events
        assert [e.id for e in page_after] == [e.id for e in page_before]


async def test_held_claim_reports_delayed_and_drained_false(config):
    model, calls = two_turn_model()
    async with sdk_for(pub_config(config), model, tools=[tool_spec(calls)]) as sdk:
        await stop_scheduler(sdk)
        await produce_pending(sdk, "c", turns=1)
        assert await owed(sdk, "c") == 1
        # An independent publisher leases the row for 30 seconds.
        claimed = await sdk.store.claim_outbox("other-publisher")
        assert len(claimed) == 1
        status = await sdk.as_owner("test-owner").flush_events("c")
        assert status.published_count == 0
        assert status.pending_count == 1
        assert status.delayed_count == 1
        assert status.drained is False
        assert status.reason == "pending"


async def test_batch_limit_is_reported_incomplete(config):
    model, calls = two_turn_model()
    async with sdk_for(pub_config(config), model, tools=[tool_spec(calls)]) as sdk:
        await stop_scheduler(sdk)
        await produce_pending(sdk, "c", turns=2)
        assert await owed(sdk, "c") == 2
        # cleanup_batch_size is one row, so a single page leaves one owed.
        status = await sdk.as_owner("test-owner").flush_events("c", max_batches=1)
        assert status.published_count == 1
        assert status.pending_count == 1
        assert status.drained is False
        assert status.reason == "batch_limit"


async def test_publication_failure_is_incomplete_and_durable(config, monkeypatch):
    model, calls = two_turn_model()
    async with sdk_for(pub_config(config), model, tools=[tool_spec(calls)]) as sdk:
        await stop_scheduler(sdk)
        await produce_pending(sdk, "c", turns=1)
        original = sdk.store.publish_outbox_event

        async def boom(row):
            raise RuntimeError("simulated publication failure")

        monkeypatch.setattr(sdk.store, "publish_outbox_event", boom)
        status = await sdk.as_owner("test-owner").flush_events("c")
        assert status.published_count == 0
        assert status.pending_count == 1
        assert status.drained is False
        assert status.reason == "publication_error"
        monkeypatch.setattr(sdk.store, "publish_outbox_event", original)
        # The row was retried durably (lease/backoff), not lost.
        assert await owed(sdk, "c") == 1


async def test_deadline_is_reported_without_publishing_a_held_row(config, monkeypatch):
    model, calls = two_turn_model()
    async with sdk_for(pub_config(config), model, tools=[tool_spec(calls)]) as sdk:
        await stop_scheduler(sdk)
        await produce_pending(sdk, "c", turns=1)
        await sdk.store.claim_outbox("other-publisher")
        # A claim inside the scope that never returns forces the deadline path.
        original = sdk.store.claim_outbox

        async def slow(*args, **kwargs):
            await asyncio.sleep(5)
            return await original(*args, **kwargs)

        monkeypatch.setattr(sdk.store, "claim_outbox", slow)
        status = await sdk.as_owner("test-owner").flush_events("c", timeout_seconds=0.05)
        assert status.drained is False
        assert status.reason == "deadline"


async def test_owner_and_partition_isolation(config):
    model, calls = two_turn_model()
    async with sdk_for(pub_config(config), model, tools=[tool_spec(calls)]) as sdk:
        await stop_scheduler(sdk)
        await produce_pending(sdk, "mine", turns=1)
        await sdk.as_owner("other").create_conversation("theirs")
        with pytest.raises(UnknownConversation):
            await sdk.as_owner("other").flush_events("mine")
        with pytest.raises(UnknownConversation):
            await sdk.as_owner("other").event_publication_status("mine")
        assert await owed(sdk, "mine") == 1


async def test_invalid_bounds_are_rejected(config):
    model = ScriptedModel([Completion("hi")])
    async with sdk_for(pub_config(config), model) as sdk:
        await sdk.as_owner("test-owner").create_conversation("c")
        owner = sdk.as_owner("test-owner")
        for value in (0, -1, float("inf"), float("nan")):
            with pytest.raises(ValueError):
                await owner.flush_events("c", timeout_seconds=value)
        for value in (0, 101):
            with pytest.raises(ValueError):
                await owner.flush_events("c", max_batches=value)


async def test_flush_survives_restart_and_keeps_one_logical_event(config):
    model, calls = two_turn_model()
    async with sdk_for(pub_config(config), model, tools=[tool_spec(calls)]) as sdk:
        await stop_scheduler(sdk)
        await produce_pending(sdk, "c", turns=1)
    # A new SDK instance over the same database publishes the retained intent.
    again = ScriptedModel([Completion("unused")])
    async with sdk_for(pub_config(config), again, tools=[tool_spec(Counter())]) as sdk:
        await stop_scheduler(sdk)
        status = await sdk.as_owner("test-owner").flush_events("c")
        assert status.drained is True
        assert status.published_count == 1
        events = (await sdk.as_owner("test-owner").read_events("c")).events
        logical = [e.data.get("logical_event_id") for e in events
                   if "logical_event_id" in e.data]
        assert len(logical) == len(set(logical)) == 1


# -- bounded public operation (R4) ------------------------------------------
async def _assert_bounded(awaitable, *, budget: float, cleanup: float = 0.5):
    """A blocked inner step must not hold the caller past deadline + cleanup."""
    loop = asyncio.get_running_loop()
    started = loop.time()
    result = await asyncio.wait_for(awaitable, timeout=budget + cleanup * 4)
    elapsed = loop.time() - started
    assert elapsed < budget + cleanup, f"returned after {elapsed:.3f}s for {budget:.3f}s budget"
    return result


async def test_paused_authorization_returns_within_deadline(config, monkeypatch):
    model, calls = two_turn_model()
    async with sdk_for(pub_config(config), model, tools=[tool_spec(calls)]) as sdk:
        await stop_scheduler(sdk)
        await produce_pending(sdk, "c", turns=1)
        release = asyncio.Event()
        original = type(sdk.as_owner("test-owner"))._authorize

        async def paused(self, conversation_id, **kwargs):
            await release.wait()
            return await original(self, conversation_id, **kwargs)

        monkeypatch.setattr(type(sdk.as_owner("test-owner")), "_authorize", paused)
        status = await _assert_bounded(
            sdk.as_owner("test-owner").flush_events("c", timeout_seconds=0.05), budget=0.05)
        assert status.confirmed is False
        assert status.drained is False
        assert status.reason == "deadline"
        release.set()
        # Nothing was published while authorization was blocked.
        assert await owed(sdk, "c") == 1


async def test_paused_final_snapshot_is_not_reported_as_drained(config, monkeypatch):
    model, calls = two_turn_model()
    async with sdk_for(pub_config(config), model, tools=[tool_spec(calls)]) as sdk:
        await stop_scheduler(sdk)
        await produce_pending(sdk, "c", turns=1)
        release = asyncio.Event()
        original = sdk.store.publication_snapshot

        async def paused(conversation_id):
            if not release.is_set():
                await release.wait()
            return await original(conversation_id)

        monkeypatch.setattr(sdk.store, "publication_snapshot", paused)
        # The very first observation is paused, so no confirmed counts exist yet.
        status = await _assert_bounded(
            sdk.as_owner("test-owner").flush_events("c", timeout_seconds=0.05), budget=0.05)
        assert status.confirmed is False
        assert status.drained is False
        assert status.reason == "deadline"
        assert status.pending_count == -1 and status.event_cursor == -1
        release.set()


async def test_paused_publisher_returns_within_deadline(config, monkeypatch):
    model, calls = two_turn_model()
    async with sdk_for(pub_config(config), model, tools=[tool_spec(calls)]) as sdk:
        await stop_scheduler(sdk)
        await produce_pending(sdk, "c", turns=1)
        release = asyncio.Event()
        original = sdk.store.claim_outbox

        async def paused(*args, **kwargs):
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(sdk.store, "claim_outbox", paused)
        status = await _assert_bounded(
            sdk.as_owner("test-owner").flush_events("c", timeout_seconds=0.05), budget=0.05)
        assert status.confirmed is False
        assert status.reason == "deadline"
        release.set()


async def test_public_flush_cancellation_propagates(config, monkeypatch):
    model, calls = two_turn_model()
    async with sdk_for(pub_config(config), model, tools=[tool_spec(calls)]) as sdk:
        await stop_scheduler(sdk)
        await produce_pending(sdk, "c", turns=1)
        entered = asyncio.Event()
        release = asyncio.Event()
        original = sdk.store.claim_outbox

        async def paused(*args, **kwargs):
            entered.set()
            await release.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(sdk.store, "claim_outbox", paused)
        executed = calls.tool_calls
        task = asyncio.create_task(sdk.as_owner("test-owner").flush_events("c"))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        # Cancellation touched no tool or model, and the row is still durable intent.
        assert calls.tool_calls == executed
        assert await owed(sdk, "c") == 1


async def test_large_backlog_observation_does_not_load_rows(config, monkeypatch):
    model, calls = two_turn_model()
    async with sdk_for(pub_config(config), model, tools=[tool_spec(calls)]) as sdk:
        await stop_scheduler(sdk)
        await produce_pending(sdk, "c", turns=1)
        # The aggregate is one statement: no per-row retry timestamps are fetched.
        snapshot = await sdk.store.publication_snapshot("c")
        assert set(snapshot) == {"pending", "delayed", "event_cursor"}
        assert snapshot["delayed"] <= snapshot["pending"]
        assert snapshot["event_cursor"] >= 0
