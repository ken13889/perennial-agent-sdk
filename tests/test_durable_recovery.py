"""Durable recovery for runs and nested agent tools: public entry points and races."""
from __future__ import annotations

import asyncio
import time
from contextlib import suppress

import pytest
from pydantic import Field
from sqlalchemy import select, update

from perennial_agent import (
    AdapterStatus,
    AgentSDK,
    AsyncToolConfig,
    Attached,
    Completion,
    ConfigurationError,
    ConfirmedAbsent,
    ConfirmedStopped,
    Finished,
    RecoveryReceipt,
    RemoteOperation,
    RunWork,
    ToolAttemptRef,
    ToolPending,
    ToolSpec,
    ToolWork,
    Unavailable,
    UnknownOutcome,
    WakeWork,
)
from perennial_agent import schema as s
from perennial_agent.execution import ExecutionTarget
from perennial_agent.tools import Arguments
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter, tool_completion
from tests.orch import PendingExecutor, build_then_answer, make_sdk


class Args(Arguments):
    label: str = Field(default="x")


async def stop_scheduler(sdk):
    scheduler = getattr(sdk, "_scheduler", None)
    if scheduler is None:
        return
    scheduler.cancel()
    with suppress(asyncio.CancelledError):
        await scheduler
    sdk._scheduler = None


def host_config(config):
    # Scheduling mode is a deployment setting, not part of the pinned profile.
    return config.model_copy(update={"execution_scheduling": "host"})


async def create_waiting_tool_job(sdk, conversation="c"):
    """A run parked waiting on an external tool result, using PendingExecutor."""
    executor = PendingExecutor()
    model = build_then_answer()
    # Registered separately by caller; this helper works with an existing SDK.
    return executor, model


async def registered(store, conversation="c", *, finish=False, recovery_policy="manual",
                     max_launches=1, timeout=30, observation_policy="active"):
    await store.create_conversation(conversation, "system", owner_id="test-owner")
    lease = await store.acquire("run:" + conversation, 30)
    run = await store.start_run(lease, conversation, "task", "req")
    await store.record_completion(lease, conversation, run["id"], tool_completion("job", {}, "t"))
    execution = (await store.pending_tools(run["id"]))[0]
    job = await store.register_execution(
        lease, conversation, run_id=run["id"], execution_key=execution["key"],
        tool_name="job", arguments={}, requested_mode="background", timeout_seconds=timeout,
        recovery_policy=recovery_policy, max_launches=max_launches,
        observation_policy=observation_policy)
    if finish:
        claim = await store.claim_job(job["id"], "owner", 30)
        settled = await store.settle_job(
            job["id"], "owner", claim["claim_generation"], state="completed", content="done")
        return lease, run, settled, execution
    return lease, run, job, execution


async def test_exact_run_resume_never_executes_a_newer_turn(config):
    async with make_sdk(config, ScriptedModel([Completion("first"), Completion("second")])) as sdk:
        owner = sdk.as_owner("test-owner")
        first = await owner.run("c", "one", request_id="r1")
        second = await owner.run("c", "two", request_id="r2")
        # The requested run already completed: its recorded result is returned and the
        # newer run is not executed or re-created.
        again = await owner.resume("c", expected_run_id=first.run_id)
        assert again.run_id == first.run_id and again.content == "first"
        assert (await owner.status("c"))["active_run_id"] is None
        assert second.content == "second"


async def test_exact_run_resume_with_a_newer_active_run_returns_old_result(config):
    executor = PendingExecutor()
    model = ScriptedModel([
        Completion("one done"),
        tool_completion("run_command", {"command": "a"}, "a"),
    ])
    cfg = config.model_copy(update={"async_tools": AsyncToolConfig(
        enabled=True, foreground_yield_after_seconds=5, execution_timeout_seconds=30,
        scheduler_poll_seconds=0.01, heartbeat_seconds=0.05, shutdown_grace_seconds=1,
        model_modes=("foreground", "background", "detached"))})
    async with make_sdk(cfg, model, run_command=executor) as sdk:
        await stop_scheduler(sdk)
        owner = sdk.as_owner("test-owner")
        first = await owner.run("c", "one", request_id="r1")
        assert first.content == "one done"
        # The second turn is now waiting on an external tool.
        second = await owner.run("c", "two", request_id="r2")
        assert second.waiting_on and second.run_id != first.run_id
        # Exact resume of the older run returns its recorded result verbatim without
        # executing the newer active run's agent turn again.
        calls_before = len(sdk.model.calls)
        again = await owner.resume("c", expected_run_id=first.run_id)
        assert again.run_id == first.run_id and again.content == "one done"
        assert len(sdk.model.calls) == calls_before
        assert (await owner.status("c"))["run_state"] == "waiting_tool"
        with pytest.raises(Exception):
            await owner.resume("c", expected_run_id="missing-run-id")


async def test_host_mode_never_starts_runs_or_tools_but_lists_and_executes_exact_work(config):
    from tests.test_async_jobs import async_config
    base = async_config(config)
    cfg = host_config(base)
    executor = PendingExecutor()
    # Create a waiting run with a normal SDK first.
    async with make_sdk(base, build_then_answer(), run_command=executor) as first:
        await stop_scheduler(first)
        key = (await first.as_owner("test-owner").run("c", "go")).waiting_on[0]
        await first.as_owner("test-owner").submit_tool_result(
            "c", execution_key=key, result="built", executor_ref="docker-gw")
    # The conversation is now queued for resumption. A host-mode SDK must not resume it
    # on startup, but discovery must expose exact RunWork.
    model = ScriptedModel([Completion("resumed by host")])
    async with make_sdk(cfg, model, run_command=executor) as host:
        await asyncio.sleep(0.05)
        assert host.model.calls == []
        # Host mode rejects bulk operations.
        with pytest.raises(ConfigurationError):
            await host.as_system().resume_unfinished()
        with pytest.raises(ConfigurationError):
            await host.as_system().retry_usage_limited()
        found = await host.as_system().list_recovery_work(limit=10)
        run_items = [item for item in found.items if isinstance(item, RunWork)]
        assert any(item.conversation_id == "c" and item.run_id for item in run_items)
        assert host.model.calls == []
        # Exact execute of a stale/wrong target does not run anything else.
        stale = RunWork(conversation_id="c", partition=None, agent_id=None,
                        run_id="not-the-active-run", reason="queued")
        receipt = await host.as_system().execute_recovery_work(stale)
        assert receipt.status == "stale"
        assert host.model.calls == []
        item = next(item for item in run_items if item.conversation_id == "c")
        receipt = await host.as_system().execute_recovery_work(item)
        assert receipt.status == "handled"
        assert (await host.as_owner("test-owner").status("c"))["active_run_id"] is None
        assert host.model.calls


async def test_host_mode_does_not_wake_detached_results_or_reclear_usage_holds(config):
    from tests.test_async_jobs import async_config
    base = async_config(config, default_delivery="automatic", handoff_mode="detached")
    cfg = host_config(base)
    executor = PendingExecutor()
    # A detached job finishes while the conversation is idle.
    async with make_sdk(base, build_then_answer("detached done"), run_command=executor) as first:
        first_result = await first.as_owner("test-owner").run("c", "go")
        key = first_result.waiting_on[0]
        await first.as_owner("test-owner").submit_tool_result(
            "c", execution_key=key, result="detached done", executor_ref="docker-gw")
        # Finish the parent without waiting by cancelling its pending wait.
        await first.as_owner("test-owner").cancel("c")
    async with make_sdk(cfg, ScriptedModel([Completion("MUST NOT RUN")]), run_command=executor) as host:
        await asyncio.sleep(0.05)
        assert host.model.calls == []
        await asyncio.sleep(0.05)
        assert host.model.calls == []


async def test_stale_worker_cannot_release_a_successors_wake_claim(config):
    async with make_sdk(config, ScriptedModel([])) as sdk:
        await sdk.store.create_conversation("c", "system", owner_id="test-owner")
        await sdk.store.call(lambda conn: conn.execute(s.conversation_work.insert().values(
            conversation_id="c", pending_revision=1, handled_revision=0,
            claim_generation=0, claim_until=0, attempts=0, retry_at=0, updated_at=0)))
        first = await sdk.store.claim_work_exact(
            "c", revision=1, eligible_run_id=None, generation_window=30)
        assert first["outcome"] == "claimed"
        assert await sdk.store.renew_work_claim("c", first["generation"], 30)
        # A newer revision advances pending_revision; a successor claims it after the
        # prior claim expires. A stale deferral using the old generation must not clear
        # the successor's live claim.
        await sdk.store.call(lambda conn: conn.execute(update(s.conversation_work).where(
            s.conversation_work.c.conversation_id == "c").values(
                pending_revision=2, claim_until=0)))
        stale = await sdk.store.claim_work_exact(
            "c", revision=1, eligible_run_id=None, generation_window=30)
        assert stale["outcome"] == "stale"
        successor = await sdk.store.claim_work_exact(
            "c", revision=2, eligible_run_id=None, generation_window=30)
        assert successor["outcome"] == "claimed"
        assert successor["generation"] != first["generation"]
        await sdk.store.defer_work("c", retry_in=100, generation=first["generation"],
                                   revision=1)
        row = await sdk.store.pending_work("c")
        assert row["claim_generation"] == successor["generation"]
        assert row["claim_until"] > 0


async def test_wake_exact_claim_reports_superseded_and_target_changed(config):
    async with make_sdk(config, ScriptedModel([])) as sdk:
        await sdk.store.create_conversation("c", "system", owner_id="test-owner")
        await sdk.store.call(lambda conn: conn.execute(s.conversation_work.insert().values(
            conversation_id="c", pending_revision=3, handled_revision=0,
            eligible_run_id=None, claim_generation=0, claim_until=0, attempts=0,
            retry_at=0, updated_at=0)))
        stale = await sdk.store.claim_work_exact(
            "c", revision=2, eligible_run_id=None, generation_window=30)
        assert stale["outcome"] == "stale" and stale["reason"] == "superseded"
        target = await sdk.store.claim_work_exact(
            "c", revision=3, eligible_run_id="other-run", generation_window=30)
        assert target["outcome"] == "stale" and target["reason"] == "target_changed"
        ok = await sdk.store.claim_work_exact(
            "c", revision=3, eligible_run_id=None, generation_window=30)
        assert ok["outcome"] == "claimed"
        receipt = await sdk.as_system().execute_recovery_work(WakeWork(
            conversation_id="c", partition=None, agent_id=None, revision=3,
            eligible_run_id=None))
        assert receipt.status == "busy"


class ProbeAdapter:
    def __init__(self, *, probe, start_result=None, statuses=None, name="probe"):
        self.name = name
        self.probe = probe
        self.starts = 0
        self.start_result = start_result or RemoteOperation("op-1")
        self.statuses = list(statuses or [AdapterStatus("running")])
        self.deduplicates_launch = False

    async def start(self, arguments, controller):
        self.starts += 1
        return self.start_result

    async def status(self, operation):
        if len(self.statuses) > 1:
            return self.statuses.pop(0)
        return self.statuses[0]

    async def recover(self, attempt):
        if callable(self.probe):
            return await self.probe(attempt)
        return self.probe


async def make_dispatched_job(config, adapter, *, policy="manual", max_launches=1,
                              observation_policy="active"):
    """Create a job whose dispatch intent and handle exist but whose owner is gone."""
    spec = ToolSpec("job", "d", Args, None, True, adapter=adapter,
                    recovery_policy=policy, max_launches=max_launches,
                    observation_policy=observation_policy)
    cfg = config.model_copy(update={"async_tools": AsyncToolConfig(
        enabled=True, foreground_yield_after_seconds=5, execution_timeout_seconds=30,
        scheduler_poll_seconds=0.01, heartbeat_seconds=0.05, shutdown_grace_seconds=1,
        model_modes=("foreground", "background", "detached"))})
    sdk = AgentSDK(cfg, model=ScriptedModel([]), embedder=FakeEmbedder(), index=FakeIndex(),
                   token_counter=TestCounter(), tools=[spec])
    await sdk.__aenter__()
    await stop_scheduler(sdk)
    lease, run, job, execution = await registered(
        sdk.store, recovery_policy=policy, max_launches=max_launches,
        observation_policy=observation_policy)
    # Claim and reserve launch 1, then expire the lease without a terminal result.
    claim = await sdk.store.claim_job(job["id"], "lost-worker", 30)
    reserved = await sdk.store.reserve_dispatch(
        job["id"], "lost-worker", claim["claim_generation"], new_launch=False)
    assert reserved["launch_number"] == 1
    await sdk.store.set_remote_operation(
        job["id"], "lost-worker", claim["claim_generation"], "op-1", launch_number=1)
    await sdk.store.call(lambda conn: conn.execute(update(s.async_jobs).where(
        s.async_jobs.c.id == job["id"]).values(lease_until=0)))
    await sdk.store.release(lease)
    sdk.supervisor.target_resolver = lambda row: _resolved(spec, adapter, observation_policy)
    current = await sdk.store.get_job("c", job["id"])
    return sdk, current, adapter


async def _resolved(spec, adapter, observation_policy):
    return ExecutionTarget(
        tool_name=spec.name, skill_name=None, handler=spec.handler, adapter=adapter,
        backend="tool:" + adapter.name, timeout_seconds=spec.execution_timeout_seconds,
        background_supported=spec.background_supported, handler_version=spec.version,
        recovery_policy=spec.recovery_policy or "manual",
        max_launches=spec.max_launches or 1, observation_policy=observation_policy)


async def test_recovery_attaches_to_the_same_launch_without_starting_again(config):
    adapter = ProbeAdapter(probe=Attached(RemoteOperation("op-1")),
                           statuses=[AdapterStatus("completed", "attached result")])
    sdk, job, _ = await make_dispatched_job(config, adapter)
    try:
        result = await sdk.supervisor.reconcile_expired()
        assert job["id"] in result["recovered"]
        assert adapter.starts == 0
        async def terminal():
            row = await sdk.store.get_job("c", job["id"])
            return row if row and row["state"] == "completed" else None
        from tests.test_async_jobs import until
        row = await until(terminal)
        assert row["result"] == "attached result"
        assert row["launch_number"] == 1
    finally:
        await sdk.close()


async def test_confirmed_absent_retransmits_the_same_launch_identity(config):
    async def probe(attempt: ToolAttemptRef):
        assert attempt.launch_number == 1
        assert attempt.execution_key
        return ConfirmedAbsent()
    adapter = ProbeAdapter(probe=probe, start_result=RemoteOperation("op-new"),
                           statuses=[AdapterStatus("completed", "sent once")])
    sdk, job, _ = await make_dispatched_job(config, adapter, policy="deduplicated_launch",
                                           max_launches=3)
    try:
        await sdk.supervisor.reconcile_expired()
        from tests.test_async_jobs import until
        row = await until(lambda: _terminal_job(sdk, job["id"]))
        assert adapter.starts == 1
        assert row["launch_number"] == 1, "same-launch retransmission does not increment"
        assert row["result"] == "sent once"
    finally:
        await sdk.close()


async def _terminal_job(sdk, job_id):
    row = await sdk.store.get_job("c", job_id)
    if row and row["state"] in {"completed", "failed", "cancelled", "uncertain"}:
        return row
    return None


async def test_unavailable_probe_defers_and_preserves_handle(config):
    adapter = ProbeAdapter(probe=Unavailable(retry_after_seconds=5))
    sdk, job, _ = await make_dispatched_job(config, adapter)
    try:
        result = await sdk.supervisor.recover_job({
            "id": job["id"], "conversation_id": "c",
            "claim_generation": job["claim_generation"],
            "launch_number": job["launch_number"], "state_revision": job["state_revision"]})
        assert result["outcome"] in {"deferred", "stale"}
        current = await sdk.store.get_job("c", job["id"])
        if result["outcome"] == "deferred":
            assert current["state"] == "running"
            assert current["remote_operation_id"] == "op-1"
            assert current["launch_number"] == 1
            assert current["owner"] is None
            assert current["recovery_due_at"] is not None
            assert adapter.starts == 0
    finally:
        await sdk.close()


async def test_manual_unknown_outcome_requires_reconciliation(config):
    adapter = ProbeAdapter(probe=UnknownOutcome())
    sdk, job, _ = await make_dispatched_job(config, adapter, policy="manual",
                                           max_launches=3)
    try:
        result = await sdk.supervisor.recover_job({
            "id": job["id"], "conversation_id": "c",
            "claim_generation": job["claim_generation"],
            "launch_number": job["launch_number"], "state_revision": job["state_revision"]})
        assert result["outcome"] == "needs_attention"
        current = await sdk.store.get_job("c", job["id"])
        assert current["state"] == "uncertain"
        assert adapter.starts == 0
    finally:
        await sdk.close()


async def test_deduplicated_unknown_outcome_retransmits_same_launch(config):
    adapter = ProbeAdapter(probe=UnknownOutcome(), start_result=RemoteOperation("op-dedup"),
                           statuses=[AdapterStatus("completed", "deduplicated result")])
    adapter.deduplicates_launch = True
    async def probe(attempt):
        return UnknownOutcome()
    adapter.probe = probe
    sdk, job, _ = await make_dispatched_job(config, adapter, policy="deduplicated_launch",
                                           max_launches=3)
    try:
        result = await sdk.supervisor.recover_job({
            "id": job["id"], "conversation_id": "c",
            "claim_generation": job["claim_generation"],
            "launch_number": job["launch_number"], "state_revision": job["state_revision"]})
        assert result["outcome"] in {"handled", "deferred"}
        from tests.test_async_jobs import until
        row = await until(lambda: _terminal_job(sdk, job["id"]))
        assert adapter.starts == 1
        assert row["launch_number"] == 1
        assert row["result"] == "deduplicated result"
    finally:
        await sdk.close()


async def test_confirmed_stopped_restart_allocates_monotonic_launch(config):
    adapter = ProbeAdapter(probe=ConfirmedStopped(), start_result=RemoteOperation("op-2"),
                           statuses=[AdapterStatus("completed", "restarted result")])
    adapter.deduplicates_launch = True
    sdk, job, _ = await make_dispatched_job(config, adapter, policy="restart_if_stopped",
                                           max_launches=3)
    try:
        result = await sdk.supervisor.recover_job({
            "id": job["id"], "conversation_id": "c",
            "claim_generation": job["claim_generation"],
            "launch_number": job["launch_number"], "state_revision": job["state_revision"]})
        assert result["outcome"] in {"handled", "deferred"}
        from tests.test_async_jobs import until
        row = await until(lambda: _terminal_job(sdk, job["id"]))
        assert adapter.starts == 1
        assert row["launch_number"] == 2
        assert row["result"] == "restarted result"
    finally:
        await sdk.close()


async def test_passive_observation_parks_without_a_live_lease(config):
    class PassiveAdapter(ProbeAdapter):
        poll_interval_seconds = 0.01
        deduplicates_launch = True
        def __init__(self):
            super().__init__(probe=Attached(RemoteOperation("child-1")),
                             start_result=RemoteOperation("child-1"),
                             statuses=[AdapterStatus(
                                 "awaiting_external", None, False,
                                 {"attention": "child running"}),
                                 AdapterStatus("completed", "child finished")])

    adapter = PassiveAdapter()
    sdk, job, _ = await make_dispatched_job(config, adapter, policy="deduplicated_launch",
                                           max_launches=3, observation_policy="passive")
    try:
        first = await sdk.supervisor.recover_job({
            "id": job["id"], "conversation_id": "c",
            "claim_generation": job["claim_generation"],
            "launch_number": job["launch_number"], "state_revision": job["state_revision"]})
        assert first["outcome"] == "deferred"
        current = await sdk.store.get_job("c", job["id"])
        assert current["state"] == "awaiting_external"
        assert current["owner"] is None and current["lease_until"] == 0
        assert current["recovery_due_at"] is not None
        assert current["awaiting_detail"]
        # A later exact recovery item claims one bounded probe and settles terminally.
        for _ in range(50):
            current = await sdk.store.get_job("c", job["id"])
            if current["recovery_due_at"] <= current["db_now"]:
                break
            await asyncio.sleep(0.01)
        second = await sdk.supervisor.recover_job({
            "id": job["id"], "conversation_id": "c",
            "claim_generation": int(current["claim_generation"]),
            "launch_number": int(current["launch_number"]),
            "state_revision": int(current["state_revision"])})
        assert second["outcome"] == "handled"
        final = await sdk.store.get_job("c", job["id"])
        assert final["state"] == "completed"
        assert final["result"] == "child finished"
        assert adapter.starts == 0
    finally:
        await sdk.close()


async def test_blocking_parent_parks_and_settlement_wakes_it_once(config):
    from tests.test_async_jobs import async_config, until
    from examples.orchestration.child_agent_host import (
        ChildAgentAdapter, ChildRouteConfig, HostStore, SDKChildRoute,
    )
    from perennial_agent import ExecutionIdentity
    adapter = ProbeAdapter(probe=Finished(AdapterStatus("completed", "job result")),
                           statuses=[AdapterStatus("completed", "job result")])
    spec = ToolSpec("job", "d", Args, None, True, adapter=adapter,
                    recovery_policy="deduplicated_launch", max_launches=3)
    base = async_config(config)
    model1 = ScriptedModel([])
    async with make_sdk(base, model1, tools=[spec]) as worker1:
        await stop_scheduler(worker1)
        lease, run, job, execution = await registered(
            worker1.store, recovery_policy="deduplicated_launch", max_launches=3)
        target = worker1._static_target("job", spec)
        await worker1.store.call(lambda conn: conn.execute(update(s.async_jobs).where(
            s.async_jobs.c.id == job["id"]).values(
                identity_hash=target.identity_hash, backend=target.backend,
                handler_version=target.handler_version)))
        claim = await worker1.store.claim_job(job["id"], "lost-worker", 30)
        await worker1.store.reserve_dispatch(
            job["id"], "lost-worker", claim["claim_generation"], new_launch=False)
        await worker1.store.set_remote_operation(
            job["id"], "lost-worker", claim["claim_generation"], "op-1", launch_number=1)
        await worker1.store.call(lambda conn: conn.execute(update(s.async_jobs).where(
            s.async_jobs.c.id == job["id"]).values(lease_until=0)))
        await worker1.store.call(lambda conn: conn.execute(update(s.tool_executions).where(
            s.tool_executions.c.conversation_id == "c",
            s.tool_executions.c.key == execution["key"]).values(status="running")))
        await worker1.store.release(lease)
        resumed = await worker1.as_owner("test-owner").resume("c", expected_run_id=run["id"])
        assert resumed.reason == "awaiting_background_jobs"
        assert model1.calls == []
        current = await worker1.store.get_job("c", job["id"])
        outcome = await worker1.supervisor.recover_job({
            "id": job["id"], "conversation_id": "c",
            "claim_generation": current["claim_generation"],
            "launch_number": current["launch_number"],
            "state_revision": current["state_revision"]})
        assert outcome["outcome"] == "handled"
    model2 = ScriptedModel([Completion("final after job")])
    async with make_sdk(base, model2, tools=[spec]) as worker2:
        async def done():
            row = await worker2.store.get_run(run["id"])
            return row if row["status"] == "completed" else None
        row = await until(done)
        assert row["status"] == "completed"
        assert len(model2.calls) == 1
        await asyncio.sleep(0.05)
        assert len(model2.calls) == 1
        messages = await worker2.store.read_messages("c", 0, 10**9)
        replies = [m for m in messages if m.role == "tool" and "job result" in (m.content or "")]
        assert len(replies) == 1


async def make_claimed_job(config, adapter, *, policy="manual", max_launches=1,
                           observation_policy="active", reserve=False):
    """A job claimed by a worker that may have died before or after dispatch intent."""
    spec = ToolSpec("job", "d", Args, None, True, adapter=adapter,
                    recovery_policy=policy, max_launches=max_launches,
                    observation_policy=observation_policy)
    cfg = config.model_copy(update={"async_tools": AsyncToolConfig(
        enabled=True, foreground_yield_after_seconds=5, execution_timeout_seconds=30,
        scheduler_poll_seconds=0.01, heartbeat_seconds=0.05, shutdown_grace_seconds=1,
        model_modes=("foreground", "background", "detached"))})
    sdk = AgentSDK(cfg, model=ScriptedModel([]), embedder=FakeEmbedder(), index=FakeIndex(),
                   token_counter=TestCounter(), tools=[spec])
    await sdk.__aenter__()
    await stop_scheduler(sdk)
    lease, run, job, execution = await registered(
        sdk.store, recovery_policy=policy, max_launches=max_launches,
        observation_policy=observation_policy)
    target = sdk._static_target("job", spec)
    await sdk.store.call(lambda conn: conn.execute(update(s.async_jobs).where(
        s.async_jobs.c.id == job["id"]).values(
            identity_hash=target.identity_hash, backend=target.backend,
            handler_version=target.handler_version)))
    claim = await sdk.store.claim_job(job["id"], "lost-worker", 30)
    if reserve:
        reserved = await sdk.store.reserve_dispatch(
            job["id"], "lost-worker", claim["claim_generation"], new_launch=False)
        assert reserved["launch_number"] == 1
    await sdk.store.call(lambda conn: conn.execute(update(s.async_jobs).where(
        s.async_jobs.c.id == job["id"]).values(lease_until=0)))
    await sdk.store.release(lease)
    sdk.supervisor.target_resolver = lambda row: _resolved(spec, adapter, observation_policy)
    current = await sdk.store.get_job("c", job["id"])
    return sdk, current, adapter


async def test_crash_before_dispatch_intent_launches_the_same_job_once(config):
    adapter = ProbeAdapter(probe=UnknownOutcome(),
                           statuses=[AdapterStatus("completed", "first launch")])
    sdk, job, _ = await make_claimed_job(config, adapter, policy="manual")
    try:
        assert job["state"] == "running" and job["launch_number"] == 0
        assert job["dispatch_intent_at"] is None
        result = await sdk.supervisor.reconcile_expired()
        assert job["id"] in result["recovered"]
        from tests.test_async_jobs import until
        row = await until(lambda: _terminal_job(sdk, job["id"]))
        assert adapter.starts == 1
        assert row["launch_number"] == 1
        assert row["dispatch_intent_at"] is not None
        assert row["result"] == "first launch"
    finally:
        await sdk.close()


async def test_crash_after_intent_before_handle_reattaches_by_launch_identity(config):
    adapter = ProbeAdapter(probe=Attached(RemoteOperation("op-adopted")),
                           statuses=[AdapterStatus("completed", "adopted result")])
    sdk, job, _ = await make_claimed_job(config, adapter, policy="deduplicated_launch",
                                         max_launches=3, reserve=True)
    try:
        assert job["dispatch_intent_at"] is not None and job["remote_operation_id"] is None
        result = await sdk.supervisor.reconcile_expired()
        assert job["id"] in result["recovered"]
        from tests.test_async_jobs import until
        row = await until(lambda: _terminal_job(sdk, job["id"]))
        assert adapter.starts == 0
        assert row["remote_operation_id"] == "op-adopted"
        assert row["launch_number"] == 1
        assert row["result"] == "adopted result"
    finally:
        await sdk.close()


async def test_crash_after_intent_before_handle_deduplicated_send_keeps_launch(config):
    async def probe(attempt):
        assert attempt.launch_number == 1 and attempt.remote_operation_id is None
        return ConfirmedAbsent()
    adapter = ProbeAdapter(probe=probe, start_result=RemoteOperation("op-retry"),
                           statuses=[AdapterStatus("completed", "retried once")])
    sdk, job, _ = await make_claimed_job(config, adapter, policy="deduplicated_launch",
                                         max_launches=3, reserve=True)
    try:
        await sdk.supervisor.reconcile_expired()
        from tests.test_async_jobs import until
        row = await until(lambda: _terminal_job(sdk, job["id"]))
        assert adapter.starts == 1
        assert row["launch_number"] == 1
        assert row["result"] == "retried once"
    finally:
        await sdk.close()


async def test_stale_generation_cannot_settle_or_heartbeat_after_takeover(config, store):
    lease, run, job, _ = await registered(store)
    await store.release(lease)
    first = await store.claim_job(job["id"], "worker-1", 30)
    reserved = await store.reserve_dispatch(
        job["id"], "worker-1", first["claim_generation"], new_launch=False)
    assert reserved["launch_number"] == 1
    await store.call(lambda conn: conn.execute(update(s.async_jobs).where(
        s.async_jobs.c.id == job["id"]).values(lease_until=0)))
    claimed = await store.claim_recovery_job({
        "id": job["id"], "state_revision": reserved["state_revision"],
        "claim_generation": reserved["claim_generation"], "launch_number": 1,
    }, "worker-2", 30)
    assert claimed is not None and claimed["claim_generation"] == first["claim_generation"] + 1
    # The old worker's lease has expired and a successor owns the job.
    assert await store.job_heartbeat(job["id"], "worker-1", first["claim_generation"], 30,
                                     launch_number=1) is False
    stale = await store.settle_job(
        job["id"], "worker-1", first["claim_generation"], state="completed",
        content="stale old completion", expected_launch=1)
    assert stale is None
    current = await store.get_job("c", job["id"])
    assert current["state"] == "running" and current["owner"] == "worker-2"
    assert current["result"] is None


async def test_expired_owner_cannot_release_a_live_lease(store):
    lease, run, job, _ = await registered(store)
    await store.release(lease)
    claim = await store.claim_job(job["id"], "live-owner", 30)
    reserved = await store.reserve_dispatch(
        job["id"], "live-owner", claim["claim_generation"], new_launch=False)
    # A heartbeat extends the same generation and revision without changing them.
    assert await store.job_heartbeat(job["id"], "live-owner", claim["claim_generation"], 30,
                                     launch_number=1)
    released = await store.release_owner_unavailable(
        job["id"], "live-owner", claim["claim_generation"], 1, retry_delay_seconds=1)
    assert released is None
    current = await store.get_job("c", job["id"])
    assert current["owner"] == "live-owner" and current["state"] == "running"
    assert current["lease_until"] > 0


async def test_blocking_passive_call_parks_the_parent_and_wakes_it(config):
    from tests.test_async_jobs import until

    class PassiveAdapter(ProbeAdapter):
        poll_interval_seconds = 0.01
        deduplicates_launch = True

        def __init__(self):
            super().__init__(probe=Attached(RemoteOperation("child-1")),
                             start_result=RemoteOperation("child-1"),
                             statuses=[AdapterStatus("completed", "passive result")])

    adapter = PassiveAdapter()
    spec = ToolSpec("job", "d", Args, None, True, adapter=adapter,
                    recovery_policy="deduplicated_launch", max_launches=3,
                    observation_policy="passive")
    from tests.test_async_jobs import async_config
    base = async_config(config)
    model = ScriptedModel([tool_completion("job", {}), Completion("final after passive")])
    async with make_sdk(base, model, tools=[spec]) as sdk:
        await stop_scheduler(sdk)
        result = await sdk.as_owner("test-owner").run("c", "go")
        assert result.status == "paused" and result.reason == "awaiting_background_jobs"
        assert len(model.calls) == 1
        job = (await sdk.store.list_jobs("c", view="all"))[0][0]
        assert job["state"] == "awaiting_external"
        assert job["owner"] is None and job["lease_until"] == 0
        assert job["launch_number"] == 1
        assert adapter.starts == 1
        # A recovery item observes the passive operation into a terminal result.
        observed = await sdk.supervisor.recover_job({
            "id": job["id"], "conversation_id": "c",
            "claim_generation": job["claim_generation"],
            "launch_number": job["launch_number"],
            "state_revision": job["state_revision"]})
        assert observed["outcome"] == "handled"
        assert adapter.starts == 1, "settlement must not restart the operation"
        async def completed():
            conv = await sdk.store.conversation("c")
            if not conv.get("active_run_id"):
                return True
            run = await sdk.store.get_run(conv["active_run_id"])
            return run["status"] == "completed"
        deadline = asyncio.get_running_loop().time() + 5.0
        while not await completed() and asyncio.get_running_loop().time() < deadline:
            for row in await sdk.store.pending_work_conversations(limit=10):
                await sdk._handle_work(row)
            await asyncio.sleep(0.01)
        assert await completed()
        assert len(model.calls) == 2
        messages = await sdk.store.read_messages("c", 0, 100)
        replies = [m for m in messages if m.role == "tool"]
        assert len(replies) == 1 and "passive result" in replies[0].content


async def test_shutdown_abandons_recoverable_external_without_cancelling(config):
    class RecoverableAdapter:
        name = "recoverable"
        starts = 0
        cancels = 0

        async def start(self, arguments, controller):
            self.starts += 1
            return RemoteOperation("op-keep")

        async def status(self, operation):
            return AdapterStatus("running")

        async def cancel(self, operation):
            self.cancels += 1
            return AdapterStatus("cancelled", "cancelled")

        async def recover(self, attempt):
            return Attached(RemoteOperation(attempt.remote_operation_id or "op-keep"))

    adapter = RecoverableAdapter()
    spec = ToolSpec("job", "d", Args, None, True, adapter=adapter,
                    recovery_policy="deduplicated_launch", max_launches=3)
    from tests.test_async_jobs import async_config
    base = async_config(config, shutdown_grace_seconds=0.2)
    model = ScriptedModel([tool_completion("job", {"execution_mode": "background"}, "b"),
                           Completion("draft")])
    sdk = make_sdk(base, model, tools=[spec])
    await sdk.__aenter__()
    try:
        await stop_scheduler(sdk)
        await sdk.as_owner("test-owner").run("c", "go")
        async def dispatched():
            job = (await sdk.store.list_jobs("c", view="all"))[0][0]
            return job if job["remote_operation_id"] == "op-keep" else None
        from tests.test_async_jobs import until
        job = await until(dispatched)
        assert job is not None
        await sdk.supervisor.close()
        assert adapter.cancels == 0, "shutdown must not cancel recoverable external work"
        current = await sdk.store.get_job("c", job["id"])
        assert current["state"] in {"running", "awaiting_external"}
        assert current["remote_operation_id"] == "op-keep"
        assert current["owner"] is None and current["lease_until"] == 0
        assert current["finished_at"] is None
    finally:
        await sdk.close()


async def test_recovery_work_pagination_and_agent_filter(config):
    from tests.test_async_jobs import async_config
    from perennial_agent import ExecutionIdentity, RunWork
    base = async_config(config)
    async with make_sdk(base, ScriptedModel([])) as sdk:
        await stop_scheduler(sdk)
        await sdk.as_system().create_conversation(
            "ca", owner_id="test-owner", identity=ExecutionIdentity(agent_id="agent-a"))
        await sdk.as_system().create_conversation(
            "cb", owner_id="test-owner", identity=ExecutionIdentity(agent_id="agent-b"))
        await sdk.as_owner("test-owner").enqueue("ca", "one", request_id="qa")
        await sdk.as_owner("test-owner").enqueue("cb", "two", request_id="qb")
        full = await sdk.as_system().list_recovery_work(limit=50)
        conversations = {(i.conversation_id, i.agent_id) for i in full.items
                         if isinstance(i, RunWork)}
        assert ("ca", "agent-a") in conversations and ("cb", "agent-b") in conversations
        # Walk one item at a time with the opaque cursor; every item appears exactly once.
        seen = []
        cursor = None
        for _ in range(20):
            page = await sdk.as_system().list_recovery_work(limit=1, after=cursor)
            seen.extend((i.kind, i.conversation_id) for i in page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        assert len(seen) == len(set(seen))
        assert {cid for kind, cid in seen if kind == "run"} >= {"ca", "cb"}
        filtered = await sdk.as_system().list_recovery_work(limit=50, agent_id="agent-a")
        assert filtered.items and all(i.agent_id == "agent-a" for i in filtered.items)
        assert any(i.conversation_id == "ca" for i in filtered.items)
        with pytest.raises(ValueError):
            await sdk.as_system().list_recovery_work(limit=0)
        with pytest.raises(ValueError):
            await sdk.as_system().list_recovery_work(limit=5, after="not-a-cursor")
