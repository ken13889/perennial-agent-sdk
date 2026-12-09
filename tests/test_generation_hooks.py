"""Generation hook contracts across billing-relevant success and failure paths."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from perennial_agent import (
    Completion,
    GenerationHookError,
    GenerationHooks,
    ProviderError,
)
from perennial_agent import schema as s
from perennial_agent.compaction import Compactor
from perennial_agent.events import EventBus
from perennial_agent.generation import GenerationLifecycle
from perennial_agent.routing import EndpointRouter
from tests.helpers import SUMMARY, EchoModel, ScriptedModel, TestCounter, tool_completion
from tests.test_compaction import seed_rounds
from tests.test_context_recovery import MeteredModel, bulk, sized
from tests.test_context_recovery import sdk_for as recovery_sdk_for
from tests.test_sdk import sdk_for


async def test_success_context_usage_snapshots_metadata_and_request_replay(config):
    seen = []
    failures = []
    response = Completion("answer", "reasoning", usage={"prompt_tokens": 12,
        "completion_tokens": 4, "completion_tokens_details": {"reasoning_tokens": 2}},
        raw={"id": "provider-123", "model": "actual-model"})
    model = ScriptedModel([response])

    async def before(request):
        assert request.metadata == {"application": "test"}
        request.messages[-1]["content"] = "HOOK MUTATION"
        return {"reservation_id": request.generation_id, "account_id": "account-7"}

    async def success(event):
        seen.append(event)
        assert event.request.messages[-1]["content"] == "question"
        event.completion.usage["prompt_tokens"] = 999

    async def failure(event):
        failures.append(event)

    hooks = GenerationHooks(before, success, failure, metadata={"application": "test"})
    async with sdk_for(config, model, generation_hooks=hooks) as sdk:
        first = await sdk.as_owner("test-owner").run("c", "question", request_id="caller-request")
        again = await sdk.as_owner("test-owner").run("c", "question", request_id="caller-request")
        assert first == again
        event = seen[0]
        request = event.request
        assert request.request_id == "caller-request" and request.run_id == first.run_id
        assert request.conversation_id == "c" and request.kind == "agent"
        assert request.step == 1 and request.attempt == 1
        assert request.model_is_injected
        assert request.metadata["reservation_id"] == request.generation_id
        assert request.max_output_tokens == config.agent.max_output_tokens
        assert request.estimated_input_tokens > 0
        assert request.started_at.tzinfo is not None and event.finished_at >= request.started_at
        assert event.elapsed_seconds >= event.model_elapsed_seconds >= 0
        assert event.completion.raw["id"] == "provider-123"
        assert response.usage["prompt_tokens"] == 12
        assert model.calls[0]["messages"][-1]["content"] == "question"
        intent = await sdk.store.call(lambda conn: conn.execute(select(s.model_requests).where(
            s.model_requests.c.id == request.generation_id)).mappings().one(), write=False)
        assert intent["response_message_id"] == first.message_id
    assert len(seen) == 1 and failures == [] and len(model.calls) == 1


@pytest.mark.parametrize("times_out", [False, True])
async def test_pre_hook_rejection_or_timeout_prevents_model_call(config, times_out):
    failures = []
    model = ScriptedModel([Completion("must not run")])

    async def before(request):
        if times_out:
            await asyncio.Event().wait()
        raise ValueError("reservation denied")

    async def failure(event):
        failures.append(event)

    async with sdk_for(config, model, generation_hooks=GenerationHooks(
            before_generation=before, after_generation_failure=failure,
            timeout_seconds=0.03)) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.status == "paused" and result.reason == "awaiting_generation_gate"
    assert model.calls == [] and len(failures) == 1
    assert failures[0].phase == "before_generation"
    assert failures[0].model_invoked is False and failures[0].model_elapsed_seconds is None
    assert failures[0].cancelled is False


async def test_model_failure_preserves_error_and_pre_hook_metadata(config):
    events = []
    error = ProviderError("provider unavailable", status_code=503)

    async def before(request):
        return {"reservation": "r1"}

    async def failure(event):
        events.append(event)

    async with sdk_for(config, ScriptedModel([error]), generation_hooks=GenerationHooks(
            before_generation=before, after_generation_failure=failure)) as sdk:
        # A retryable status from a single endpoint is an outage, not a run failure: the
        # run waits for the generation gate so it can complete when the provider returns.
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.reason == "awaiting_generation_gate"
    event = events[0]
    assert event.error is error and event.error.status_code == 503
    assert event.model_invoked and event.phase == "model"
    assert event.request.metadata == {"reservation": "r1"}


async def test_model_cancellation_reaches_only_failure_hook(config):
    started = asyncio.Event()
    events = []

    async def blocked(messages):
        started.set()
        await asyncio.Event().wait()

    async def success(event):
        events.append("success")

    async def failure(event):
        events.append(event)

    async with sdk_for(config, ScriptedModel([blocked]), generation_hooks=GenerationHooks(
            after_generation_success=success, after_generation_failure=failure)) as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task"))
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(events) == 1 and events[0].cancelled and events[0].model_invoked


async def test_cancellation_during_success_hook_finishes_delivery_and_propagates(config):
    started, release = asyncio.Event(), asyncio.Event()
    delivered = []

    async def success(event):
        started.set()
        await release.wait()
        delivered.append(event.request.generation_id)

    async def failure(event):
        pytest.fail("a completed model call cannot also report failure")

    async with sdk_for(config, ScriptedModel([Completion("answer")]),
                       generation_hooks=GenerationHooks(after_generation_success=success,
                           after_generation_failure=failure)) as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task"))
        await asyncio.wait_for(started.wait(), 3)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert len(delivered) == 1


@pytest.mark.parametrize("provider_fails", [False, True])
async def test_post_hook_failure_does_not_repeat_or_replace_generation(config, caplog, provider_fails):
    error = ProviderError("model failed")
    model = ScriptedModel([error if provider_fails else Completion("answer")])

    async def broken(event):
        raise RuntimeError("PRIVATE_BILLING_MARKER")

    hooks = GenerationHooks(after_generation_success=broken, after_generation_failure=broken)
    async with sdk_for(config, model, generation_hooks=hooks) as sdk:
        if provider_fails:
            with pytest.raises(ProviderError) as raised:
                await sdk.as_owner("test-owner").run("c", "task")
            assert raised.value is error
        else:
            assert (await sdk.as_owner("test-owner").run("c", "task")).content == "answer"
    assert len(model.calls) == 1
    assert "generation_hook_failed" in caplog.text
    assert "PRIVATE_BILLING_MARKER" not in caplog.text


async def test_cancellation_resistant_post_hook_is_bounded(config):
    release, finished = asyncio.Event(), asyncio.Event()

    async def stubborn(event):
        try:
            await release.wait()
        except asyncio.CancelledError:
            await release.wait()
        finally:
            finished.set()

    async with sdk_for(config, ScriptedModel([Completion("answer")]),
                       generation_hooks=GenerationHooks(after_generation_success=stubborn,
                                                        timeout_seconds=0.03)) as sdk:
        try:
            result = await asyncio.wait_for(sdk.as_owner("test-owner").run("c", "task"), 3)
            assert result.content == "answer"
        finally:
            release.set()
            await asyncio.wait_for(finished.wait(), 3)


async def test_summary_attempts_are_hooked_before_summary_validation(store, memory, config):
    lease, run = await seed_rounds(store)
    events = []

    async def success(event):
        events.append(event)

    model = ScriptedModel([], [Completion("invalid summary"), Completion(SUMMARY)])
    lifecycle = GenerationLifecycle(model, TestCounter(), config.model,
        GenerationHooks(after_generation_success=success), model_is_injected=True,
        router=EndpointRouter(config, model, admission=False))
    compactor = Compactor(store, model, memory, TestCounter(), config.agent,
                          EventBus(store), generation=lifecycle)
    await compactor.compact(lease, await store.conversation("c"),
        await store.read_messages("c"), None, run["id"])
    assert len(events) == 2
    assert {event.request.kind for event in events} == {"summary"}
    assert [event.request.details["summary_mode"] for event in events] == ["full", "simple"]
    assert events[0].request.generation_id != events[1].request.generation_id
    assert events[0].request.tools and events[1].request.tools is None
    assert events[0].request.request_id == "r"
    await store.release(lease)


async def test_pre_hook_rejection_does_not_fall_back_to_simple_summary(store, memory, config):
    lease, run = await seed_rounds(store)
    events = []

    async def before(request):
        raise ValueError("no reservation")

    async def failure(event):
        events.append(event)

    model = ScriptedModel([])
    lifecycle = GenerationLifecycle(model, TestCounter(), config.model,
        GenerationHooks(before_generation=before, after_generation_failure=failure),
        model_is_injected=True, router=EndpointRouter(config, model, admission=False))
    compactor = Compactor(store, model, memory, TestCounter(), config.agent,
                          EventBus(store), generation=lifecycle)
    with pytest.raises(GenerationHookError):
        await compactor.compact(lease, await store.conversation("c"),
            await store.read_messages("c"), None, run["id"])
    assert model.calls == [] and len(events) == 1
    await store.release(lease)


async def test_context_recovery_reports_distinct_attempt_outcomes(config):
    events = []

    async def before(request):
        events.append(("before", request.generation_id))

    async def success(event):
        events.append(("success", event.request.generation_id))

    async def failure(event):
        events.append(("failure", event.request.generation_id))

    model = MeteredModel([
        tool_completion("run_command", {"command": "one"}, "a"),
        tool_completion("run_command", {"command": "two"}, "b"),
        Completion("answer")], limit_agent=6000, limit_summary=6000)

    async def execute(arguments, context):
        return bulk("payload")

    async with recovery_sdk_for(sized(config, window=50000), model, run_command=execute,
            generation_hooks=GenerationHooks(before, success, failure)) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "task")).content == "answer"
    assert model.rejected
    assert len(events) == 2 * (len(model.accepted) + len(model.rejected))
    assert len({generation_id for kind, generation_id in events if kind == "before"}) == len(events) // 2
    for start in range(0, len(events), 2):
        assert events[start][0] == "before"
        assert events[start + 1][0] in {"failure", "success"}
        assert events[start][1] == events[start + 1][1]


async def test_concurrent_conversations_keep_hook_context_separate(config):
    events = []

    async def before(request):
        await asyncio.sleep(0)
        return {"account": request.conversation_id}

    async def success(event):
        events.append(event)

    async with sdk_for(config, EchoModel(), generation_hooks=GenerationHooks(
            before_generation=before, after_generation_success=success)) as sdk:
        await asyncio.gather(sdk.as_owner("test-owner").run("one", "first"), sdk.as_owner("test-owner").run("two", "second"))
    assert len({event.request.generation_id for event in events}) == 2
    assert {event.request.metadata["account"] for event in events} == {"one", "two"}
    assert all(event.request.metadata["account"] == event.request.conversation_id for event in events)
