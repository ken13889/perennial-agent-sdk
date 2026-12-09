"""Failover advances only after a failure known not to have generated output."""
import asyncio

import pytest
from sqlalchemy import func, select

from perennial_agent import (
    AdmissionBusy,
    Completion,
    EndpointConfig,
    GenerationHooks,
    ProtocolError,
    ProviderConnectionError,
    ProviderContextOverflow,
    ProviderError,
    ProviderRateLimited,
)
from perennial_agent import schema as s
from perennial_agent.admission import normalized_endpoint, queue_key_for
from tests.helpers import ScriptedModel, TestCounter
from tests.orch import make_sdk
from tests.test_admission import Gate


def configuration(config, **agent):
    return config.model_copy(update={"model_fallbacks": (
        EndpointConfig(base_url="http://backup.test/v1?PRIVATE_KEY=secret", model="backup"),),
        "agent": config.agent.model_copy(update=agent)})


def backup_model(sdk, model, monkeypatch):
    monkeypatch.setattr(sdk.router.models[1], "complete", model.complete)


async def test_connect_failure_routes_to_backup_and_records_serving_endpoint(config, monkeypatch):
    config = configuration(config)
    primary, backup = ScriptedModel([ProviderConnectionError("down")]), ScriptedModel([Completion("served")])
    observed = []
    async def before(request):
        observed.append(request)
    async with make_sdk(config, primary, generation_hooks=GenerationHooks(before_generation=before)) as sdk:
        backup_model(sdk, backup, monkeypatch)
        assert (await sdk.as_owner("alice").run("c", "go")).content == "served"
        events = await sdk.store.list_events("c")
        moves = [e for e in events if e.kind == "model.endpoint.failover"]
        assert len(moves) == 1 and moves[0].data["to"] == "http://backup.test/v1"
        records = [e.data for e in events if e.kind == "model.usage.recorded"]
        assert records[-1]["endpoint"] == "http://backup.test/v1"
        assert records[0]["model_invoked"] is False
        assert len({record["logical_generation_id"] for record in records}) == 1
        completed = [e for e in events if e.kind == "model.generation.completed"]
        assert completed[0].data["endpoint"] == "http://backup.test/v1"
        assert "PRIVATE_KEY" not in str([e.data for e in events])
        assert [r.configured_model for r in observed] == [config.model.model, "backup"]
        assert {r.owner_id for r in observed} == {"alice"}
        assert observed[1].model_is_injected is False
        assert await sdk.store.call(lambda conn: conn.scalar(select(func.count()).select_from(
            s.model_requests).where(s.model_requests.c.response_message_id.is_(None))), write=False) == 0


@pytest.mark.parametrize("error", [ProviderError("ambiguous"), ProtocolError("bad protocol"),
                                   ProviderError("rejected", status_code=400),
                                   ProviderContextOverflow("too big", limit_tokens=1000)])
async def test_ambiguous_protocol_rejection_and_overflow_never_fail_over(config, monkeypatch, error):
    config = configuration(config, context_recovery_attempts=0)
    primary, backup = ScriptedModel([error]), ScriptedModel([Completion("must not run")])
    async with make_sdk(config, primary) as sdk:
        backup_model(sdk, backup, monkeypatch)
        if isinstance(error, ProviderContextOverflow):
            assert (await sdk.as_owner("alice").run("c", "go")).reason == "context_configuration_required"
        else:
            with pytest.raises(type(error)):
                await sdk.as_owner("alice").run("c", "go")
        assert backup.calls == []
        assert not any(e.kind == "model.endpoint.failover" for e in await sdk.store.list_events("c"))


async def test_circuit_opens_skips_and_recovers_on_probe(config, monkeypatch):
    config = configuration(config, failover_trip_failures=1, failover_cooldown_seconds=30)
    primary = ScriptedModel([ProviderConnectionError("down"), Completion("primary recovered")])
    backup = ScriptedModel([Completion("backup one"), Completion("backup two")])
    clock = [0.0]
    async with make_sdk(config, primary) as sdk:
        backup_model(sdk, backup, monkeypatch)
        monkeypatch.setattr(sdk.router, "_now", lambda: clock[0])
        owner = sdk.as_owner("alice")
        assert (await owner.run("one", "one")).content == "backup one"
        assert sdk.router.open_until[0] == 30
        assert (await owner.run("two", "two")).content == "backup two"
        assert len(primary.calls) == 1
        clock[0] = 31
        assert (await owner.run("three", "three")).content == "primary recovered"
        assert len(primary.calls) == 2 and len(backup.calls) == 2
        assert sdk.router.failures[0] == 0 and sdk.router.open_until[0] == 0


async def test_all_unavailable_defers_and_completes_after_recovery(config, monkeypatch):
    config = configuration(config, failover_trip_failures=1)
    primary = ScriptedModel([ProviderConnectionError("down"), Completion("recovered")])
    backup = ScriptedModel([ProviderError("unavailable", status_code=503)])
    clock = [0.0]
    async with make_sdk(config, primary) as sdk:
        backup_model(sdk, backup, monkeypatch)
        monkeypatch.setattr(sdk.router, "_now", lambda: clock[0])
        owner = sdk.as_owner("alice")
        result = await owner.run("c", "go")
        assert result.reason == "awaiting_generation_gate" and result.steps == 0
        deferred = [e for e in await sdk.store.list_events("c") if e.kind == "model.generation.deferred"]
        assert deferred[-1].data["reason"] == "no_endpoint_available"
        assert (await owner.resume("c")).reason == "awaiting_generation_gate"
        assert len(primary.calls) == 1 and len(backup.calls) == 1
        clock[0] = 31
        assert (await owner.resume("c")).content == "recovered"


async def test_summary_generation_fails_over_too(config, monkeypatch):
    config = configuration(config, compaction_ratio=0.1)
    primary = ScriptedModel([Completion("first")], summaries=[ProviderConnectionError("down")])
    backup = ScriptedModel([Completion("second")])
    async with make_sdk(config, primary) as sdk:
        backup_model(sdk, backup, monkeypatch)
        owner = sdk.as_owner("alice")
        await owner.run("c", "history " * 3000, history_search=False)
        assert (await owner.run("c", "continue", history_search=False)).content == "second"
        assert primary.calls[-1]["summarizing"] and backup.calls[0]["summarizing"]
        assert (await sdk.store.conversation("c"))["summary_until"] > 0
        records = [e.data for e in await sdk.store.list_events("c") if e.kind == "model.usage.recorded"]
        assert any(r["kind"] == "summary" and r["endpoint"] == "http://backup.test/v1" for r in records)


async def test_fallback_rerenders_with_its_own_window_and_output_reservation(config, monkeypatch):
    config = configuration(config, max_output_tokens=6000)
    config = config.model_copy(update={"model_fallbacks": (
        config.model_fallbacks[0].model_copy(update={"context_window": 4096}),)})
    primary, backup = ScriptedModel([ProviderConnectionError("down")]), ScriptedModel([Completion("ok")])
    async with make_sdk(config, primary) as sdk:
        backup_model(sdk, backup, monkeypatch)
        assert (await sdk.as_owner("alice").run("c", "go")).content == "ok"
        assert primary.calls[0]["max_output_tokens"] == 6000
        request = backup.calls[0]
        assert request["max_output_tokens"] < 4096
        assert TestCounter().count(request["messages"], request["tools"]) + request["max_output_tokens"] <= 4096
        with sdk.router.bind(0):
            first_profile = sdk._request_profile().key
        with sdk.router.bind(1):
            second_profile = sdk._request_profile().key
        assert first_profile != second_profile


async def test_busy_admission_can_fail_over_without_calling_the_primary(config, monkeypatch):
    config = configuration(config)
    class BusyPrimary(Gate):
        async def acquire(self, request, on_wait):
            if request.queue_key == queue_key_for(config.model):
                raise AdmissionBusy(60)
            return await super().acquire(request, on_wait)
    primary, backup = ScriptedModel([]), ScriptedModel([Completion("ok")])
    gate = BusyPrimary()
    async with make_sdk(config, primary, admission_gate=gate) as sdk:
        backup_model(sdk, backup, monkeypatch)
        assert (await sdk.as_owner("alice").run("c", "go")).content == "ok"
        assert not primary.calls and len(backup.calls) == 1 and not gate.lock.locked()


async def test_rate_limit_exhaustion_can_fail_over(config, monkeypatch):
    config = configuration(config)
    config = config.model_copy(update={"admission": config.admission.model_copy(update={"rate_limit_requeues": 0})})
    primary, backup = ScriptedModel([ProviderRateLimited(2)]), ScriptedModel([Completion("ok")])
    gate = Gate()
    async with make_sdk(config, primary, admission_gate=gate) as sdk:
        backup_model(sdk, backup, monkeypatch)
        assert (await sdk.as_owner("alice").run("c", "go")).content == "ok"
        assert [lease.outcomes[0].kind for lease in gate.leases] == ["rate_limited", "success"]


async def test_routing_is_request_local_under_concurrent_conversations(config, monkeypatch):
    config = configuration(config)
    backup_started, release_backup = asyncio.Event(), asyncio.Event()
    async def delayed_backup(messages):
        backup_started.set()
        await release_backup.wait()
        return Completion("backup")
    primary = ScriptedModel([ProviderConnectionError("down"), Completion("primary")])
    backup = ScriptedModel([delayed_backup])
    async with make_sdk(config, primary) as sdk:
        backup_model(sdk, backup, monkeypatch)
        owner = sdk.as_owner("alice")
        first = asyncio.create_task(owner.run("one", "one"))
        await asyncio.wait_for(backup_started.wait(), 5)
        assert (await owner.run("two", "two")).content == "primary"
        release_backup.set()
        assert (await first).content == "backup"
        usage = [e.data for e in await sdk.store.list_events("one") if e.kind == "model.usage.recorded"]
        assert usage[-1]["endpoint"] == normalized_endpoint(config.model_fallbacks[0].base_url)


async def test_single_endpoint_outage_defers_and_completes_after_recovery(config, monkeypatch):
    """One endpoint is a router of one: an outage waits instead of failing the run."""
    config = config.model_copy(update={"agent": config.agent.model_copy(
        update={"failover_trip_failures": 1})})
    assert not config.model_fallbacks
    primary = ScriptedModel([ProviderConnectionError("down"), Completion("recovered")])
    clock = [0.0]
    async with make_sdk(config, primary) as sdk:
        monkeypatch.setattr(sdk.router, "_now", lambda: clock[0])
        owner = sdk.as_owner("alice")
        result = await owner.run("c", "go")
        assert result.reason == "awaiting_generation_gate" and result.steps == 0
        deferred = [e for e in await sdk.store.list_events("c")
                    if e.kind == "model.generation.deferred"]
        assert deferred[-1].data["reason"] == "no_endpoint_available"
        clock[0] = 31
        assert (await owner.resume("c")).content == "recovered"


async def test_busy_admission_never_opens_the_circuit(config):
    """Queue pressure is saturation, not breakage: ten deferrals leave the circuit closed."""
    gate, model = Gate(error=AdmissionBusy(5, 2)), ScriptedModel([])
    async with make_sdk(config, model, admission_gate=gate) as sdk:
        owner = sdk.as_owner("alice")
        assert (await owner.run("c", "go")).reason == "awaiting_generation_gate"
        for _ in range(9):
            assert (await owner.resume("c")).reason == "awaiting_generation_gate"
        assert sdk.router.failures[0] == 0 and sdk.router.open_until[0] == 0
        assert not model.calls


async def test_primary_broken_and_fallback_busy_is_an_outage(config, monkeypatch):
    """Broken plus saturated is reported as no endpoint, not as a busy queue."""
    config = configuration(config)

    class BusyBackup(Gate):
        async def acquire(self, request, on_wait):
            if request.queue_key == queue_key_for(config.model_fallbacks[0]):
                raise AdmissionBusy(10)
            return await super().acquire(request, on_wait)

    primary, backup = ScriptedModel([ProviderConnectionError("down")]), ScriptedModel([])
    gate = BusyBackup()
    async with make_sdk(config, primary, admission_gate=gate) as sdk:
        backup_model(sdk, backup, monkeypatch)
        result = await sdk.as_owner("alice").run("c", "go")
        assert result.reason == "awaiting_generation_gate"
        deferred = [e for e in await sdk.store.list_events("c")
                    if e.kind == "model.generation.deferred"]
        assert deferred[-1].data["reason"] == "no_endpoint_available"
        assert not backup.calls


async def test_a_cooled_down_endpoint_opens_to_all_requests(config, monkeypatch):
    """After the cooldown the endpoint is open to everyone, not to a single probe."""
    config = config.model_copy(update={"agent": config.agent.model_copy(update={
        "failover_trip_failures": 1, "failover_cooldown_seconds": 30})})
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(messages):
        started.set()
        await release.wait()
        return Completion("slow")

    model = ScriptedModel([ProviderConnectionError("down"), slow, Completion("second")])
    clock = [0.0]
    async with make_sdk(config, model) as sdk:
        monkeypatch.setattr(sdk.router, "_now", lambda: clock[0])
        owner = sdk.as_owner("alice")
        assert (await owner.run("a", "go")).reason == "awaiting_generation_gate"
        assert sdk.router.open_until[0] == 30
        clock[0] = 31
        first = asyncio.create_task(owner.run("b", "go"))
        await asyncio.wait_for(started.wait(), 5)
        # The first request is still generating, yet a second is allowed through.
        assert (await owner.run("c", "go")).content == "second"
        release.set()
        assert (await first).content == "slow"


async def test_a_failure_right_after_the_cooldown_reopens_the_circuit(config, monkeypatch):
    """One qualifying failure after the cooldown re-opens the circuit immediately."""
    config = config.model_copy(update={"agent": config.agent.model_copy(update={
        "failover_trip_failures": 1, "failover_cooldown_seconds": 30})})
    model = ScriptedModel([
        ProviderConnectionError("down"),
        ProviderConnectionError("still down"),
        Completion("never"),
    ])
    clock = [0.0]
    async with make_sdk(config, model) as sdk:
        monkeypatch.setattr(sdk.router, "_now", lambda: clock[0])
        owner = sdk.as_owner("alice")
        assert (await owner.run("a", "go")).reason == "awaiting_generation_gate"
        assert sdk.router.open_until[0] == 30
        clock[0] = 31
        assert (await owner.run("b", "go")).reason == "awaiting_generation_gate"
        assert sdk.router.open_until[0] == 61
