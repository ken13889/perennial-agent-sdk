"""Offline admission contracts: durable transitions, live position, and lease settlement."""
import asyncio

import pytest

from perennial_agent import (
    AdmissionBusy,
    AdmissionConfig,
    AdmissionEstimate,
    AdmissionMisconfigured,
    AdmissionOutcome,
    AdmissionUnavailable,
    Completion,
    GenerationHooks,
    ProviderError,
    ProviderRateLimited,
    QueueStats,
)
from perennial_agent.admission import queue_key_for
from tests.helpers import ScriptedModel
from tests.orch import make_sdk


class Lease:
    def __init__(self, gate):
        self.gate = gate
        self.outcomes = []

    async def complete(self, outcome):
        assert not self.outcomes, "each lease is settled once"
        self.outcomes.append(outcome)
        self.gate.lock.release()


class Gate:
    def __init__(self, error=None, wait=False):
        self.error, self.wait = error, wait
        self.lock = asyncio.Lock()
        self.requests, self.leases = [], []
        self.waiting = asyncio.Event()
        self.third_request = asyncio.Event()
        self.proceed = asyncio.Event()
        self.callback = None

    async def acquire(self, request, on_wait):
        self.requests.append(request)
        if len(self.requests) == 3:
            self.third_request.set()
        if self.error:
            raise self.error
        if self.wait:
            self.callback = on_wait
            on_wait(AdmissionEstimate(10, 4))
            self.waiting.set()
            await self.proceed.wait()
        elif self.lock.locked():
            on_wait(AdmissionEstimate(1, len(self.requests) - len(self.leases)))
            self.waiting.set()
        await self.lock.acquire()
        lease = Lease(self)
        self.leases.append(lease)
        return lease

    async def stats(self, key):
        return QueueStats(key, running_count=int(self.lock.locked()), admitted_total=len(self.leases))

    async def aclose(self):
        pass


async def test_wait_events_live_status_and_observer_throttle(config):
    gate, observed, requests = Gate(wait=True), [], []
    async def observe(snapshot):
        observed.append(snapshot)
    async def before(request):
        requests.append(request)
    async with make_sdk(config, ScriptedModel([Completion("ok", usage={"total_tokens": 12,
            "completion_tokens": 2})]), admission_gate=gate, on_queue_update=observe,
            generation_hooks=GenerationHooks(before_generation=before)) as sdk:
        owner = sdk.as_owner("alice")
        task = asyncio.create_task(owner.run("c", "go"))
        await asyncio.wait_for(gate.waiting.wait(), 5)
        assert (await owner.status("c"))["queue"]["position"] == 4
        gate.callback(AdmissionEstimate(8, 3))
        gate.callback(AdmissionEstimate(7, 2))
        assert (await owner.status("c"))["queue"]["position"] == 2
        gate.proceed.set()
        assert (await task).content == "ok"
        assert (await owner.status("c"))["queue"] is None
        events = [e for e in await sdk.store.list_events("c") if e.kind.startswith("model.queue.")]
        assert [e.kind for e in events] == ["model.queue.entered", "model.queue.admitted"]
        assert events[0].data["position"] == 4
        assert len(observed) == 1
        assert gate.requests[0].estimated_tokens == requests[0].estimated_input_tokens + requests[0].max_output_tokens
        assert gate.leases[0].outcomes[0].kind == "success"
        assert gate.leases[0].outcomes[0].total_tokens == 12
        assert gate.leases[0].outcomes[0].output_tokens == 2
        assert (await sdk.queue_stats())[0]["admitted_total"] == 1


@pytest.mark.parametrize("error,reason,retry_after", [
    (AdmissionBusy(40, 3), "provider_busy", 40),
    (AdmissionUnavailable(), "admission_unavailable", None),
    (AdmissionMisconfigured(), "admission_misconfigured", None)])
async def test_busy_and_unavailable_defer_and_resume(config, error, reason, retry_after):
    gate, model = Gate(error=error), ScriptedModel([Completion("ok")])
    async with make_sdk(config, model, admission_gate=gate) as sdk:
        owner = sdk.as_owner("alice")
        result = await owner.run("c", "go")
        assert result.reason == "awaiting_generation_gate" and not model.calls
        event = next(e for e in await sdk.store.list_events("c") if e.kind == "model.generation.deferred")
        assert event.data["reason"] == reason and event.data["generation_id"]
        if retry_after is not None:
            # A busy queue defers for its own ETA, not a generic backoff.
            assert event.data["retry_in_seconds"] == retry_after
        else:
            assert event.data["retry_in_seconds"] <= config.agent.gate_retry_max_seconds
        gate.error = None
        assert (await owner.resume("c")).content == "ok"
        assert not gate.lock.locked()


@pytest.mark.parametrize("outcome", ["success", "error", "cancelled"])
async def test_lease_is_settled_on_every_model_exit(config, outcome):
    started = asyncio.Event()
    async def response(messages):
        started.set()
        if outcome == "cancelled":
            await asyncio.Event().wait()
        if outcome == "error":
            raise ProviderError("PRIVATE_PROVIDER_BODY")
        return Completion("ok")
    gate = Gate()
    async with make_sdk(config, ScriptedModel([response]), admission_gate=gate) as sdk:
        task = asyncio.create_task(sdk.as_owner("alice").run("c", "go"))
        await asyncio.wait_for(started.wait(), 5)
        if outcome == "cancelled":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif outcome == "error":
            with pytest.raises(ProviderError):
                await task
        else:
            await task
        assert gate.leases[0].outcomes[0].kind == {"cancelled": "released"}.get(outcome, outcome)
        assert not gate.lock.locked()
        assert not any(e.kind.startswith("model.queue.") for e in await sdk.store.list_events("c"))


async def test_429_requeues_to_priority_then_defers(config):
    gate = Gate()
    config = config.model_copy(update={"admission": AdmissionConfig(rate_limit_requeues=1)})
    model = ScriptedModel([ProviderRateLimited(2), ProviderRateLimited(3), Completion("ok")])
    async with make_sdk(config, model, admission_gate=gate) as sdk:
        owner = sdk.as_owner("alice")
        result = await owner.run("c", "go")
        assert result.reason == "awaiting_generation_gate"
        assert [r.priority for r in gate.requests] == [False, True]
        assert gate.requests[0].job_id == gate.requests[1].job_id
        assert [lease.outcomes[0].kind for lease in gate.leases] == ["rate_limited", "rate_limited"]
        assert gate.leases[0].outcomes[0].retry_after_seconds == 2
        assert not gate.lock.locked()
        assert (await owner.resume("c")).content == "ok"


async def test_admission_fifo_is_preserved_between_conversations(config):
    first_started, release_first = asyncio.Event(), asyncio.Event()
    order = []
    async def response(messages):
        text = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        order.append(text)
        if text == "one":
            first_started.set()
            await release_first.wait()
        return Completion(text)
    gate = Gate()
    async with make_sdk(config, ScriptedModel([response, response, response]), admission_gate=gate) as sdk:
        owner = sdk.as_owner("alice")
        one = asyncio.create_task(owner.run("one", "one"))
        await asyncio.wait_for(first_started.wait(), 5)
        two = asyncio.create_task(owner.run("two", "two"))
        await asyncio.wait_for(gate.waiting.wait(), 5)
        three = asyncio.create_task(owner.run("three", "three"))
        await asyncio.wait_for(gate.third_request.wait(), 5)
        release_first.set()
        assert [r.content for r in await asyncio.gather(one, two, three)] == ["one", "two", "three"]
        assert order == ["one", "two", "three"]
        assert all(len(lease.outcomes) == 1 for lease in gate.leases)


async def test_embedding_calls_use_the_embedding_queue_without_queue_events(config):
    gate = Gate()
    async with make_sdk(config, ScriptedModel([]), admission_gate=gate) as sdk:
        vectors = await sdk.memory._embed(["embedding query"])
        assert len(vectors) == 1
        assert gate.requests[0].queue_key == queue_key_for(config.embedding)
        assert gate.requests[0].priority is False
        assert gate.leases[0].outcomes == [AdmissionOutcome("success")]


def test_queue_keys_strip_credentials_query_and_fragment(config):
    endpoint = config.model.model_copy(update={"queue_key": "https://user:SECRET@host.test/v1?key=PRIVATE#fragment"})
    assert queue_key_for(endpoint) == "https://host.test/v1"


async def test_no_gate_has_no_queue_behavior(config):
    async with make_sdk(config, ScriptedModel([Completion("ok")])) as sdk:
        await sdk.as_owner("alice").run("c", "go")
        assert "queue" not in await sdk.as_owner("alice").status("c")
        assert await sdk.queue_stats() == []


async def test_actual_provider_429_is_deferred_without_holding_a_slot(config):
    import httpx

    from perennial_agent import OpenAICompatible
    from tests.test_provider_streaming import delta, sse
    calls = []
    def handle(request):
        calls.append(request)
        if len(calls) < 3:
            return httpx.Response(429, headers={"Retry-After": "2"}, json={})
        return httpx.Response(200, content=sse([delta({"content": "ok"}, "stop")]))
    gate = Gate()
    config = config.model_copy(update={"admission": AdmissionConfig(rate_limit_requeues=1)})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatible(config.model, client)
        async with make_sdk(config, provider, admission_gate=gate) as sdk:
            owner = sdk.as_owner("alice")
            assert (await owner.run("c", "go")).reason == "awaiting_generation_gate"
            assert len(calls) == 2 and not gate.lock.locked()
            assert [lease.outcomes[0].kind for lease in gate.leases] == ["rate_limited"] * 2
            assert (await owner.resume("c")).content == "ok"
            assert len(calls) == 3


async def test_cancelling_a_queue_wait_leaves_no_local_waiter(config):
    gate = Gate(wait=True)
    async with make_sdk(config, ScriptedModel([]), admission_gate=gate) as sdk:
        task = asyncio.create_task(sdk.as_owner("alice").run("c", "go"))
        await asyncio.wait_for(gate.waiting.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not gate.leases and not gate.lock.locked()
        assert (await sdk.as_owner("alice").status("c"))["queue"] is None


@pytest.mark.parametrize("cancel", [False, True])
async def test_embedding_error_and_cancellation_settle_the_lease(config, cancel):
    gate = Gate()
    async with make_sdk(config, ScriptedModel([]), admission_gate=gate) as sdk:
        if cancel:
            sdk.embedder.started, sdk.embedder.release = asyncio.Event(), asyncio.Event()
            task = asyncio.create_task(sdk.memory._embed(["query"]))
            await asyncio.wait_for(sdk.embedder.started.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            sdk.embedder.failure = ValueError("PRIVATE_EMBEDDING_ERROR")
            with pytest.raises(ValueError):
                await sdk.memory._embed(["query"])
        assert gate.leases[0].outcomes[0].kind == ("released" if cancel else "error")
        assert not gate.lock.locked()


async def test_observer_reports_changed_position_after_throttle_window(config, monkeypatch):
    from types import SimpleNamespace

    from perennial_agent import admission
    clock = [0.0]
    real_time = admission.time.time
    monkeypatch.setattr(admission, "time", SimpleNamespace(monotonic=lambda: clock[0], time=real_time))
    updates = asyncio.Queue()
    async def observe(snapshot):
        await updates.put(snapshot)
    gate = Gate(wait=True)
    async with make_sdk(config, ScriptedModel([Completion("ok")]), admission_gate=gate,
                        on_queue_update=observe) as sdk:
        task = asyncio.create_task(sdk.as_owner("alice").run("c", "go"))
        await asyncio.wait_for(gate.waiting.wait(), 5)
        assert (await asyncio.wait_for(updates.get(), 5))["position"] == 4
        clock[0] = 0.5
        gate.callback(AdmissionEstimate(8, 3))
        assert updates.empty()
        clock[0] = 1.1
        gate.callback(AdmissionEstimate(7, 2))
        assert (await asyncio.wait_for(updates.get(), 5))["position"] == 2
        clock[0] = 2.2
        gate.callback(AdmissionEstimate(6, 2))
        assert updates.empty()
        gate.proceed.set()
        assert (await task).content == "ok"


async def test_queue_observer_failure_is_isolated_and_redacted(config, caplog):
    async def observer(snapshot):
        raise ValueError("PRIVATE_OBSERVER_BODY")
    gate = Gate(wait=True)
    async with make_sdk(config, ScriptedModel([Completion("ok")]), admission_gate=gate,
                        on_queue_update=observer) as sdk:
        task = asyncio.create_task(sdk.as_owner("alice").run("c", "go"))
        await asyncio.wait_for(gate.waiting.wait(), 5)
        gate.proceed.set()
        assert (await task).content == "ok"
        assert "PRIVATE_OBSERVER_BODY" not in caplog.text
        assert not gate.lock.locked()


async def test_embedding_429_releases_and_reports_rate_limit_feedback(config):
    import httpx

    from perennial_agent import AgentSDK, OpenAICompatible
    from tests.helpers import FakeIndex, TestCounter
    seen = []
    def handle(request):
        seen.append(request)
        return httpx.Response(429, headers={"Retry-After": "3"}, json={})
    gate = Gate()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        embedder = OpenAICompatible(config.embedding, client)
        async with AgentSDK(config, model=ScriptedModel([]), embedder=embedder,
                            index=FakeIndex(), token_counter=TestCounter(), admission_gate=gate) as sdk:
            with pytest.raises(ProviderRateLimited):
                await sdk.memory._embed(["query"])
    assert len(seen) == 1 and not gate.lock.locked()
    assert gate.leases[0].outcomes == [AdmissionOutcome("rate_limited", retry_after_seconds=3)]
