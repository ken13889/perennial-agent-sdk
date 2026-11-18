"""The durable event contract and the usage record: stable IDs, order, replay, atomicity."""
from __future__ import annotations

import asyncio
import re

import pytest
from sqlalchemy import select

from continuum_agent import (
    EVENT_SCHEMA_VERSION,
    AgentConfig,
    Completion,
    EndpointConfig,
    ExecutionIdentity,
    GenerationHooks,
    ProviderError,
    SDKConfig,
    UsageRecord,
)
from continuum_agent import schema as s
from continuum_agent.generation import GenerationLifecycle
from continuum_agent.routing import EndpointRouter
from continuum_agent.types import EventSpec
from tests.helpers import ScriptedModel, TestCounter, tool_completion
from tests.orch import PendingExecutor, build_then_answer, events_of, kinds, make_sdk


async def test_envelope_is_versioned_ordered_and_replayable(config):
    identity = ExecutionIdentity(agent_id="coder-1")
    async with make_sdk(config, build_then_answer("x"), run_command=PendingExecutor()) as sdk:
        waiting = await sdk.as_owner("test-owner").run("c", "go", correlation_id="corr-7", identity=identity)
        await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=waiting.waiting_on[0], result="r",
                                     executor_ref="docker-gw")
        await sdk.as_owner("test-owner").resume("c")
        page = await sdk.as_owner("test-owner").read_events("c", 0, limit=1000)
        envelopes = page.envelopes()
        assert [e["sequence"] for e in envelopes] == list(range(1, len(envelopes) + 1))
        assert len({e["event_id"] for e in envelopes}) == len(envelopes), "IDs are unique"
        assert page.next_cursor == len(envelopes)
        for envelope in envelopes:
            assert envelope["schema_version"] == EVENT_SCHEMA_VERSION == "1.0"
            assert re.fullmatch(r"evt_[0-9a-f]{32}", envelope["event_id"])
            assert re.fullmatch(r"\d{4}-\d\d-\d\dT[\d:.]+Z", envelope["occurred_at"])
            assert envelope["conversation_id"] == "c" and isinstance(envelope["payload"], dict)
            assert set(envelope) == {"schema_version", "event_id", "sequence", "kind",
                                     "occurred_at", "conversation_id", "run_id",
                                     "correlation_id", "causation_id", "actor_id", "payload"}
        run_events = [e for e in envelopes if e["run_id"]]
        assert {e["correlation_id"] for e in run_events} == {"corr-7"}
        assert {e["actor_id"] for e in envelopes} == {"coder-1"}
        queued = next(e for e in envelopes if e["kind"] == "agent.run.queued")
        submitted = next(e for e in envelopes if e["kind"] == "tool.result_submitted")
        assert queued["causation_id"] == submitted["event_id"], "the cause is recorded"
        # Replay from any cursor yields the identical suffix, with the same IDs.
        middle = envelopes[len(envelopes) // 2]["sequence"]
        replay = (await sdk.as_owner("test-owner").read_events("c", middle, limit=len(envelopes) - middle)).envelopes()
        assert replay == envelopes[middle:]
        again = (await sdk.as_owner("test-owner").read_events("c", 0, limit=len(envelopes))).envelopes()
        assert again == envelopes, "reading is repeatable and side-effect free"
        empty = await sdk.as_owner("test-owner").read_events("c", page.next_cursor)
        assert empty.events == [] and empty.next_cursor == page.next_cursor
        small = await sdk.as_owner("test-owner").read_events("c", 0, limit=3)
        assert [e.id for e in small.events] == [1, 2, 3] and small.next_cursor == 3
        with pytest.raises(ValueError):
            await sdk.as_owner("test-owner").read_events("c", -1)


async def test_required_event_families_are_present_for_a_normal_run(config):
    async def run_command(arguments, context):
        return "ok"
    async with make_sdk(config, build_then_answer("fin"), run_command=run_command) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
        names = set(kinds(await events_of(sdk, "c")))
        expected = {"agent.run.started", "agent.run.completed", "tool.requested",
                    "tool.dispatched", "tool.completed", "model.generation.started",
                    "model.generation.completed", "model.usage.recorded"}
        assert expected <= names, expected - names


async def test_event_ids_are_unique_across_conversations(config):
    async with make_sdk(config, ScriptedModel([Completion("a"), Completion("b")])) as sdk:
        await sdk.as_owner("test-owner").run("one", "go")
        await sdk.as_owner("test-owner").run("two", "go")
        ids = [e.uid for conv in ("one", "two") for e in await events_of(sdk, conv)]
        assert len(ids) == len(set(ids)) and all(ids)


async def test_a_state_change_and_its_event_commit_or_fail_together(config):
    async with make_sdk(config, ScriptedModel([Completion("done")])) as sdk:
        await sdk.as_owner("test-owner").create_conversation("c")
        await sdk.as_owner("test-owner").run("c", "go")
        before = len(await events_of(sdk, "c"))
        lease = await sdk.store.acquire("run:c", 30)
        assert lease is not None
        # An invalid state change must leave no event behind...
        from continuum_agent import RunStateError
        run_id = (await sdk.store.conversation("c"))["next_message_id"]  # any value; not used
        run = await sdk.store.call(lambda conn: conn.execute(
            select(s.runs.c.id).where(s.runs.c.conversation_id == "c")).scalar(), write=False)
        with pytest.raises(RunStateError):
            await sdk.store.set_run_status(lease, run, "running",
                                           events=[EventSpec("agent.run.started", {})])
        assert len(await events_of(sdk, "c")) == before
        assert run_id
        # ...and an event that cannot be written must roll back the state change.
        await sdk.store.release(lease)
    async with make_sdk(config, ScriptedModel([Completion("again")])) as sdk2:
        await sdk2.as_owner("test-owner").create_conversation("d")
        lease = await sdk2.store.acquire("run:d", 30)
        assert lease is not None
        started = await sdk2.store.start_run(lease, "d", "task", "r1")
        original = sdk2.store._event

        def broken(conn, conversation_id, kind, *args, **kwargs):
            if kind == "agent.run.completed":
                raise RuntimeError("event store unavailable")
            return original(conn, conversation_id, kind, *args, **kwargs)
        sdk2.store._event = broken  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            await sdk2.store.set_run_status(lease, started["id"], "completed",
                                            events=[EventSpec("agent.run.completed", {})])
        sdk2.store._event = original  # type: ignore[method-assign]
        run = await sdk2.store.get_run(started["id"])
        assert run["status"] == "running", "the state change rolled back with its event"
        assert (await sdk2.store.conversation("d"))["active_run_id"] == started["id"]
        await sdk2.store.release(lease)


async def test_a_stuck_observer_cannot_block_the_agent(config):
    cfg = config.model_copy(update={"agent": AgentConfig(
        context_window=32768, max_output_tokens=1000, summary_output_tokens=2000,
        safety_tokens=100, event_callback_timeout=0.05)})
    calls = []

    async def stuck(event):
        calls.append(event.kind)
        await asyncio.Event().wait()
    async with make_sdk(cfg, ScriptedModel([Completion("done")]), on_event=stuck) as sdk:
        result = await asyncio.wait_for(sdk.as_owner("test-owner").run("c", "go"), 20)
        assert result.status == "completed" and calls
        assert "agent.run.completed" in kinds(await events_of(sdk, "c")), \
            "the durable event exists even though its observer never returned"


# ----------------------------------------------------------------- usage ----
async def test_usage_record_reports_only_what_the_provider_said(config):
    seen = []

    async def success(event):
        seen.append(event)
    reply = Completion("answer", usage={
        "prompt_tokens": 120, "completion_tokens": 30, "total_tokens": 150,
        "prompt_tokens_details": {"cached_tokens": 64},
        "completion_tokens_details": {"reasoning_tokens": 12}},
        raw={"id": "chatcmpl-9", "model": "served-model"})
    async with make_sdk(config, ScriptedModel([reply]),
                        generation_hooks=GenerationHooks(after_generation_success=success)) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "go", correlation_id="corr-u")
        usage = seen[0].usage
        assert isinstance(usage, UsageRecord)
        assert (usage.input_tokens, usage.output_tokens, usage.total_tokens) == (120, 30, 150)
        assert (usage.cached_tokens, usage.reasoning_tokens) == (64, 12)
        assert usage.usage_source == "provider" and usage.status == "success"
        assert usage.conversation_id == "c" and usage.run_id == result.run_id
        assert usage.correlation_id == "corr-u" and usage.purpose == "normal"
        assert usage.provider_response_id == "chatcmpl-9" and usage.response_model == "served-model"
        assert usage.model == config.model.model and usage.attempt == 1
        assert usage.estimated_input_tokens > 0 and usage.elapsed_seconds >= 0
        assert re.fullmatch(r"usage_[0-9a-f]{32}", usage.usage_id)
        durable = [e for e in await events_of(sdk, "c") if e.kind == "model.usage.recorded"]
        assert len(durable) == 1 and durable[0].data["usage_id"] == usage.usage_id
        assert durable[0].data["input_tokens"] == 120


async def test_missing_usage_is_unknown_not_zero_and_the_estimate_is_labelled(config):
    async with make_sdk(config, ScriptedModel([Completion("no usage reported")])) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
        data = next(e.data for e in await events_of(sdk, "c")
                    if e.kind == "model.usage.recorded")
        assert data["usage_source"] == "unavailable"
        for field in ("input_tokens", "output_tokens", "total_tokens", "cached_tokens",
                      "reasoning_tokens"):
            assert data[field] is None, field
        assert data["estimated_input_tokens"] > 0


async def test_a_retry_is_a_new_attempt_of_the_same_logical_generation(config):
    records = []
    model = ScriptedModel([ProviderError("503 upstream"), Completion("second try works")])

    async def failure(event):
        records.append(event.usage)

    async def success(event):
        records.append(event.usage)
    hooks = GenerationHooks(after_generation_success=success, after_generation_failure=failure)
    async with make_sdk(config, model, generation_hooks=hooks) as sdk:
        with pytest.raises(ProviderError):
            await sdk.as_owner("test-owner").run("c", "go", request_id="r")
        await sdk.as_owner("test-owner").resume("c")
    failed, ok = records
    assert (failed.status, failed.model_invoked, failed.error_type) == (
        "failure", True, "ProviderError")
    assert failed.generation_id != ok.generation_id and failed.usage_id != ok.usage_id
    assert failed.logical_generation_id == ok.logical_generation_id, \
        "same transcript position, so the same logical generation"
    assert failed.input_tokens is None and ok.status == "success"


async def test_rejected_pre_hook_is_recorded_as_not_invoked(config):
    seen = []

    async def before(request):
        raise ValueError("quota exceeded")

    async def failure(event):
        seen.append(event.usage)
    async with make_sdk(config, ScriptedModel([Completion("never")]),
                        generation_hooks=GenerationHooks(
                            before_generation=before, after_generation_failure=failure)) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "go")
        assert result.reason == "awaiting_generation_gate"
    assert seen[0].model_invoked is False and seen[0].status == "failure"
    assert seen[0].total_tokens is None


async def test_summary_and_recovery_purposes_and_logical_ids():
    records = []

    async def sink(record):
        records.append(record)
    endpoint = EndpointConfig()
    model = ScriptedModel([], summaries=[Completion("s1"), Completion("s2")])
    router = EndpointRouter(SDKConfig(model=endpoint), model, admission=False)
    lifecycle = GenerationLifecycle(model, TestCounter(), endpoint, None,
                                    model_is_injected=True, usage_sink=sink, router=router)
    for refine in (False, True):
        await lifecycle.complete(
            [{"role": "user", "content": "x"}], tools=None, max_output_tokens=10,
            conversation_id="c", run_id="r", request_id="q", kind="summary",
            details={"refine": refine, "through_message_id": 5})
    assert [r.purpose for r in records] == ["summary", "recovery"]
    assert records[0].logical_generation_id == records[1].logical_generation_id
    assert records[0].generation_id != records[1].generation_id


async def test_usage_sink_failure_never_changes_the_generation(config):
    model = ScriptedModel([Completion("fine")])
    async with make_sdk(config, model) as sdk:
        async def broken(record):
            raise RuntimeError("event log unavailable")
        sdk.generation.usage_sink = broken
        assert (await sdk.as_owner("test-owner").run("c", "go")).content == "fine"


async def test_tool_events_carry_no_arguments_or_output(config):
    async def run_command(arguments, context):
        return "SECRET-OUTPUT"
    model = ScriptedModel([tool_completion("run_command", {"command": "echo SECRET-ARG"}, "x"),
                           Completion("end")])
    async with make_sdk(config, model, run_command=run_command) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
        dump = str([e.data for e in await events_of(sdk, "c")])
        assert "SECRET-ARG" not in dump and "SECRET-OUTPUT" not in dump


def test_event_registry_identity_never_exposes_database_credentials():
    """The in-memory registry key must not be a password-bearing URL."""
    from sqlalchemy.engine import make_url

    from continuum_agent.events import EventBus

    class FakeStore:
        sqlite = False
        engine = type("Engine", (), {
            "url": make_url("postgresql+psycopg://user:secret-password@db.example/app")
        })()

    bus = EventBus(FakeStore())
    assert bus._identity.startswith("sha256:")
    assert "secret-password" not in bus._identity
