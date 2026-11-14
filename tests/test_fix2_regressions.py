"""Second-audit regressions: durable consumption, lifecycle races, and retention."""
from __future__ import annotations

import asyncio
import sys
from contextlib import suppress

import pytest
from pydantic import Field
from sqlalchemy import delete, select, update

from continuum_agent import (
    AsyncJobController,
    AsyncToolConfig,
    Completion,
    SkillSpec,
    ToolResult,
    ToolSpec,
)
from continuum_agent import schema as s
from continuum_agent.execution import ExecutionTarget, _Running
from continuum_agent.tools import Arguments
from examples.subprocess_adapter import SubprocessAdapter
from tests.helpers import ScriptedModel, tool_completion
from tests.test_async_jobs import async_config, required_jobs, sdk_for, until


class Args(Arguments):
    label: str = "x"


async def stop_scheduler(sdk):
    sdk._scheduler.cancel()
    with suppress(asyncio.CancelledError):
        await sdk._scheduler
    sdk._scheduler = None


async def settled(sdk, job_id, conversation="c"):
    async def check():
        job = await sdk.store.get_job(conversation, job_id)
        return job if job and job["state"] not in {"queued", "running"} else None
    return await until(check)


async def registered(store, conversation="c", content="payload", *, finish=True):
    await store.create_conversation(conversation, "system", owner_id="test-owner")
    lease = await store.acquire("run:" + conversation, 30)
    run = await store.start_run(lease, conversation, "task", "req")
    await store.record_completion(lease, conversation, run["id"], tool_completion("job", {}, "t"))
    execution = (await store.pending_tools(run["id"]))[0]
    job = await store.register_execution(lease, conversation, run_id=run["id"],
        execution_key=execution["key"], tool_name="job", arguments={},
        requested_mode="background", timeout_seconds=5)
    if finish:
        claim = await store.claim_job(job["id"], "owner", 30)
        job = await store.settle_job(job["id"], "owner", claim["claim_generation"],
                                     state="completed", content=content)
        await store.finish_tool(lease, execution["key"], ToolResult(content))
    return lease, run, job


async def test_full_result_survives_host_ack_archive_and_purge(config):
    body = "HEAD" + "x" * 4000 + "UNIQUE_TAIL"
    async def handler(a, c):
        return body
    model = ScriptedModel([tool_completion("job", {"execution_mode": "background"}),
                           Completion("draft")])
    async with sdk_for(async_config(config, default_delivery="manual"), model,
        tools=[ToolSpec("job", "d", Args, handler, True)]) as sdk:
        await stop_scheduler(sdk)
        run = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, run.run_id))[0]
        assert await settled(sdk, job_id)
        await sdk.as_owner("test-owner").acknowledge_job_result("c", job_id)
        assert (await sdk.as_owner("test-owner").cleanup_jobs("c", [job_id]))["archived"] == [job_id]
        await sdk.supervisor.publish_outbox()
        assert (await sdk.store.purge_archived_jobs(older_than_seconds=0))["count"] == 1
        historical = await sdk.as_owner("test-owner").get_job("c", job_id)
        assert historical["expired"]
        pointer = historical["history_message_id"]
        messages = await sdk.store.read_messages("c", pointer, pointer)
        assert messages[0].content == body
        await sdk.as_owner("test-owner").create_conversation("another")
        assert await sdk.as_owner("test-owner").get_job("another", job_id) is None


async def test_provider_failure_does_not_acknowledge_foreground_result(config):
    async def handler(a, c):
        return "unconsumed"
    model = ScriptedModel([tool_completion("job", {}), RuntimeError("provider failed")])
    async with sdk_for(async_config(config), model,
        tools=[ToolSpec("job", "d", Args, handler, True)]) as sdk:
        await stop_scheduler(sdk)
        with pytest.raises(RuntimeError, match="provider failed"):
            await sdk.as_owner("test-owner").run("c", "task")
        job = (await sdk.store.list_jobs("c", view="all"))[0][0]
        assert job["retrieved_at"] is None
        requests = await sdk.store.call(lambda conn: [dict(r) for r in conn.execute(
            select(s.model_requests)).mappings()], write=False)
        assert requests[-1]["coverage"]
        assert requests[-1]["response_message_id"] is None


async def test_coverage_tracks_the_final_rendered_prefix(config):
    async def handler(a, c):
        return "X" * 1000
    tuned = async_config(config)
    tuned = tuned.model_copy(update={"agent": tuned.agent.model_copy(
        update={"max_tool_context_chars": 128})})
    model = ScriptedModel([tool_completion("job", {}), Completion("premature final")])
    async with sdk_for(tuned, model, tools=[ToolSpec("job", "d", Args, handler, True)]) as sdk:
        await stop_scheduler(sdk)
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.reason == "awaiting_result_read"
        job = (await sdk.store.list_jobs("c", view="all"))[0][0]
        assert job["retrieved_at"] is None
        deliveries = await sdk.store.recorded_deliveries("c", job["id"])
        assert max(d["end_char"] for d in deliveries if d["retrieved_at"]) == 128


async def test_ack_and_response_rollback_together(store, monkeypatch):
    lease, run, job = await registered(store)
    request = await store.prepare_model_request(lease, "c", run["id"], [
        {"job_id": job["id"], "revision": job["result_revision"], "start": 0, "end": 7}])
    before = await store.read_messages("c")
    def broken(*args, **kwargs):
        raise RuntimeError("injected acknowledgement failure")
    monkeypatch.setattr(store, "_acknowledge_range", broken)
    with pytest.raises(RuntimeError, match="acknowledgement failure"):
        await store.record_completion(lease, "c", run["id"], Completion("answer"), request_id=request)
    assert len(await store.read_messages("c")) == len(before)
    assert (await store.get_job("c", job["id"]))["retrieved_at"] is None
    await store.release(lease)


@pytest.mark.parametrize("policy", ["manual", "notifications"])
async def test_required_result_cannot_finalize_without_consumption(config, policy):
    async def handler(a, c):
        return "important decision-changing result"
    model = ScriptedModel([tool_completion("job", {"execution_mode": "background"}),
                           Completion("draft"), Completion("still did not read")])
    async with sdk_for(async_config(config, default_delivery=policy), model,
        tools=[ToolSpec("job", "d", Args, handler, True)]) as sdk:
        await stop_scheduler(sdk)
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        assert await settled(sdk, job_id)
        if result.reason == "awaiting_background_jobs":
            result = await sdk.as_owner("test-owner").resume("c")
        assert result.status == "paused"
        assert result.reason == "awaiting_result_read"


async def test_empty_result_is_consumed_and_can_be_cleaned(config):
    async def handler(a, c):
        return ""
    model = ScriptedModel([tool_completion("job", {"execution_mode": "background"}),
                           Completion("draft"), Completion("done")])
    async with sdk_for(async_config(config), model,
        tools=[ToolSpec("job", "d", Args, handler, True)]) as sdk:
        await stop_scheduler(sdk)
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        assert await settled(sdk, job_id)
        if result.status == "paused":
            result = await sdk.as_owner("test-owner").resume("c")
        assert result.status == "completed"
        assert (await sdk.as_owner("test-owner").get_job("c", job_id))["retrieved"]
        assert (await sdk.as_owner("test-owner").cleanup_jobs("c", [job_id]))["archived"] == [job_id]


async def test_settlement_failure_releases_waiter_and_heartbeat(config, monkeypatch):
    async def handler(a, c):
        return "done"
    async with sdk_for(async_config(config), ScriptedModel([])) as sdk:
        await stop_scheduler(sdk)
        async def broken(*a, **kw):
            raise RuntimeError("SQL write unavailable")
        monkeypatch.setattr(sdk.supervisor, "_settle", broken)
        running = _Running("probe", controller=AsyncJobController("probe", "key", 1))
        with pytest.raises(RuntimeError, match="SQL write unavailable"):
            await sdk.supervisor._supervise({"id": "probe", "conversation_id": "c",
                "claim_generation": 1, "deadline_at": None}, {},
                ExecutionTarget("job", None, handler), running)
        assert running.done.is_set()
        assert running.outcome.is_error
        assert running.heartbeat.done()


async def test_sdk_cancels_the_actual_reference_adapter(config):
    # The terminate grace must stay inside the supervisor's cancel-confirmation window
    # (default 5s) but be generous enough that a loaded machine cannot time it out: this
    # test asserts how an adapter *classifies* a confirmed termination, not how fast it
    # happens.
    adapter = SubprocessAdapter([sys.executable, "-c", "import time; time.sleep(30)"],
                                 terminate_grace_seconds=2.0)
    model = ScriptedModel([tool_completion("job", {"execution_mode": "background"}),
                           Completion("draft")])
    async with sdk_for(async_config(config, default_delivery="manual"), model,
        tools=[ToolSpec("job", "d", Args, None, True, adapter=adapter)]) as sdk:
        await stop_scheduler(sdk)
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        await sdk.as_owner("test-owner").cancel_job("c", job_id)
        job = await settled(sdk, job_id)
        assert job["state"] == "cancelled"
        assert job["cancel_confirmed_at"]
        assert not adapter._running


async def test_retention_cursor_advances_across_multiple_pages(store):
    for conversation in ["a", "b", "c"]:
        lease, run, job = await registered(store, conversation)
        await store.materialize_job_archive(lease, conversation, job["id"])
        await store.acknowledge_retrieval(conversation, job["id"], start_char=0,
                                         end_char=7, model_message_id=None)
        await store.release(lease)
    cursor = None
    found = []
    while True:
        names, cursor = await store.conversations_with_eligible_jobs(
            older_than_seconds=0, cursor=cursor, limit=1)
        found.extend(names)
        if cursor is None:
            break
    assert sorted(found) == ["a", "b", "c"]


async def test_concurrent_admission_reserves_capacity(config):
    release = asyncio.Event()
    async def handler(a, c):
        await release.wait()
        return "done"
    class Model:
        def __init__(self):
            self.seen = set()
        async def complete(self, messages, **kwargs):
            task = next(m["content"] for m in messages if m["role"] == "user")
            if task not in self.seen:
                self.seen.add(task)
                return tool_completion("job", {"execution_mode": "background"})
            return Completion("draft")
    tuned = async_config(config, max_running_jobs_per_conversation=1)
    async with sdk_for(tuned, Model(), tools=[ToolSpec("job", "d", Args, handler, True)]) as sdk:
        await stop_scheduler(sdk)
        original = sdk.supervisor.admission_error
        both = asyncio.Event()
        arrivals = 0
        async def barrier(*args, **kwargs):
            nonlocal arrivals
            result = await original(*args, **kwargs)
            arrivals += 1
            if arrivals == 2:
                both.set()
            await both.wait()
            return result
        sdk.supervisor.admission_error = barrier
        await asyncio.gather(sdk.as_owner("test-owner").run("a", "A"), sdk.as_owner("test-owner").run("b", "B"))
        # There is no database-wide cap: one conversation's running job never refuses
        # another conversation's legitimate call.
        assert (await sdk.store.running_job_counts("a"))["conversation_running"] == 1
        assert (await sdk.store.running_job_counts("b"))["conversation_running"] == 1
        release.set()


async def test_post_effect_value_error_remains_uncertain(config):
    effects = []
    async def handler(a, c):
        effects.append("receipt")
        raise ValueError("response decoding failed after commit")
    model = ScriptedModel([tool_completion("job", {}), Completion("draft")])
    async with sdk_for(async_config(config), model,
        tools=[ToolSpec("job", "d", Args, handler, True)]) as sdk:
        await stop_scheduler(sdk)
        result = await sdk.as_owner("test-owner").run("c", "task")
        job = (await sdk.store.list_jobs("c", view="all"))[0][0]
        assert effects == ["receipt"]
        assert job["state"] == "uncertain"
        assert not job["side_effects_certain"]
        assert result.reason == "awaiting_reconciliation"


def test_invalid_alias_and_infinite_limits_are_rejected():
    class Aliased(Arguments):
        business: str = Field(alias="execution_mode")
    with pytest.raises(ValueError, match="reserved"):
        ToolSpec("job", "d", Aliased, lambda a, c: "ok")
    with pytest.raises(ValueError):
        AsyncToolConfig(execution_timeout_seconds=float("inf"))
    with pytest.raises(ValueError):
        SkillSpec("skill", execution_timeout_seconds=float("inf"))


async def test_raw_json_schema_and_async_callable_objects(config):
    class Handler:
        async def __call__(self, a, c):
            return a["label"]
    spec = ToolSpec("job", "d", {"type": "object", "properties": {
        "label": {"type": "string"}}, "required": ["label"],
        "additionalProperties": False}, Handler(), True)
    model = ScriptedModel([tool_completion("job", {"label": "works"}), Completion("done")])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        await stop_scheduler(sdk)
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.status == "completed", (result.status, result.reason)
        assert any(m.role == "tool" and m.content == "works"
                   for m in await sdk.store.read_messages("c"))


async def test_outbox_logical_event_is_persisted_once(store):
    lease, run, job = await registered(store)
    row = (await store.claim_outbox("publisher"))[0]
    event = await store.publish_outbox_event(row)
    assert event.run_id == run["id"]
    assert event.data["logical_event_id"] == row["id"]
    assert await store.publish_outbox_event(row) is None
    events = await store.list_events("c")
    assert len([e for e in events if e.data.get("logical_event_id") == row["id"]]) == 1
    await store.release(lease)


async def test_legacy_schema_is_rejected_without_rewriting_jobs(store):
    from continuum_agent import ConfigurationError

    lease, _, job = await registered(store)
    await store.release(lease)

    def legacy_stamp(conn):
        conn.execute(delete(s.schema_revision))
        conn.execute(s.schema_revision.insert().values(id=1, revision=3))

    await store.call(legacy_stamp)
    with pytest.raises(ConfigurationError, match="revision|schema|Unsupported"):
        await store.migrate()
    current = await store.get_job("c", job["id"])
    assert current["state"] == "completed"
    assert current["result"] == "payload"
    assert current["archive_revision"] == 0


async def test_expired_owner_cannot_renew_settle_or_report_progress(store):
    lease, _, job = await registered(store, finish=False)
    claim = await store.claim_job(job["id"], "owner", 30)
    generation = claim["claim_generation"]
    await store.call(lambda conn: conn.execute(update(s.async_jobs).where(
        s.async_jobs.c.id == job["id"]).values(lease_until=0)))
    assert not await store.job_heartbeat(job["id"], "owner", generation, 30)
    assert await store.report_job_progress(job["id"], "owner", generation,
                                           message="stale", fraction=1) == -1
    assert await store.settle_job(job["id"], "owner", generation,
                                  state="completed", content="stale") is None
    await store.release(lease)


async def test_recovery_leaves_unregistered_work_unstarted(config):
    async with sdk_for(async_config(config), ScriptedModel([])) as sdk:
        await stop_scheduler(sdk)
        lease, _, job = await registered(sdk.store, finish=False)
        await sdk.store.release(lease)
        result = await sdk.supervisor.reconcile_expired()
        assert not result["recovered"]
        current = await sdk.store.get_job("c", job["id"])
        assert current["state"] == "queued"
        assert current["owner"] is None
        assert current["attempts"] == 0


async def test_remote_recovery_reconnects_without_starting_again(config):
    from continuum_agent import AdapterStatus
    class Adapter:
        name = "reconnectable"
        async def start(self, arguments, controller):
            raise AssertionError("reconnect must not repeat the external action")
        async def reconnect(self, operation):
            assert operation.operation_id == "persisted-id"
            return operation
        async def status(self, operation):
            return AdapterStatus("completed", "reattached result")
    async with sdk_for(async_config(config), ScriptedModel([])) as sdk:
        await stop_scheduler(sdk)
        lease, _, job = await registered(sdk.store, finish=False)
        claim = await sdk.store.claim_job(job["id"], "lost-owner", 30)
        await sdk.store.set_remote_operation(job["id"], "lost-owner",
                                              claim["claim_generation"], "persisted-id")
        await sdk.store.call(lambda conn: conn.execute(update(s.async_jobs).where(
            s.async_jobs.c.id == job["id"]).values(lease_until=0)))
        await sdk.store.release(lease)
        async def resolver(row):
            return ExecutionTarget("job", None, None, adapter=Adapter())
        sdk.supervisor.target_resolver = resolver
        result = await sdk.supervisor.reconcile_expired()
        assert job["id"] in result["recovered"]
        current = await settled(sdk, job["id"])
        assert current["result"] == "reattached result"
        assert current["claim_generation"] == claim["claim_generation"] + 1


async def test_shutdown_budget_includes_a_hung_backend_cancel(config):
    from continuum_agent import AdapterStatus, RemoteOperation
    release = asyncio.Event()
    class Adapter:
        name = "hung-cancel"
        async def start(self, arguments, controller):
            return RemoteOperation("op")
        async def status(self, operation):
            return AdapterStatus("running")
        async def cancel(self, operation):
            await release.wait()
            return AdapterStatus("uncertain")
    model = ScriptedModel([tool_completion("job", {"execution_mode": "background"}), Completion("draft")])
    async with sdk_for(async_config(config, shutdown_grace_seconds=0.05,
        default_delivery="manual"), model,
        tools=[ToolSpec("job", "d", Args, None, True, adapter=Adapter())]) as sdk:
        await stop_scheduler(sdk)
        await sdk.as_owner("test-owner").run("c", "task")
        try:
            await asyncio.wait_for(sdk.supervisor.close(), 0.5)
            assert not sdk.supervisor.local_jobs()
        finally:
            release.set()


async def test_cli_status_and_scoped_recovery_include_queued_work(config, store):
    from continuum_agent.manage import jobs_command
    lease, _, job = await registered(store, finish=False)
    await store.release(lease)
    status = await jobs_command(config, ["status"])
    assert "c" in status["conversations"]
    result = await jobs_command(config, ["reconcile", "--conversation", "c"])
    assert result["recoverable"] == [job["id"]]
    assert result["recovered"] == []
    assert (await store.get_job("c", job["id"]))["state"] == "queued"


async def test_completed_cancellation_race_can_be_archived(store):
    lease, _, job = await registered(store, finish=False)
    claim = await store.claim_job(job["id"], "owner", 30)
    await store.request_job_cancel(job["id"], "request")
    await store.settle_job(job["id"], "owner", claim["claim_generation"],
                           state="completed", content="completion won")
    execution = (await store.pending_tools(job["run_id"]))[0]
    await store.finish_tool(lease, execution["key"], ToolResult("completion won"))
    await store.materialize_job_archive(lease, "c", job["id"])
    await store.acknowledge_retrieval("c", job["id"], start_char=0, end_char=14, model_message_id=None)
    current = await store.get_job("c", job["id"])
    assert current["cancel_confirmed_at"] is None
    assert current["cancel_reason"] == "completion_won"
    assert (await store.archive_jobs("c", [job["id"]]))["archived"]
    await store.release(lease)


async def test_progress_persistence_is_coalesced(config, monkeypatch):
    async def handler(a, controller):
        for i in range(50):
            await controller.report_progress(fraction=i / 100)
        return "done"
    model = ScriptedModel([tool_completion("job", {}), Completion("done")])
    async with sdk_for(async_config(config), model,
        tools=[ToolSpec("job", "d", Args, handler, True)]) as sdk:
        await stop_scheduler(sdk)
        original = sdk.store.report_job_progress
        writes = 0
        async def record(*args, **kwargs):
            nonlocal writes
            writes += 1
            return await original(*args, **kwargs)
        monkeypatch.setattr(sdk.store, "report_job_progress", record)
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.status == "completed", (result.status, result.reason)
        # Coalescing means far fewer writes than reports. The exact count depends on how
        # long the loop takes against the 100 ms throttle, so a tight bound like 3 flakes
        # on a loaded machine; "one write per throttle window at most" is the invariant.
        assert writes <= 10, f"{writes} progress writes for 50 reports"
        job = (await sdk.store.list_jobs("c", view="all"))[0][0]
        assert job["progress"]["fraction"] == 0.49
        assert not sdk.supervisor._progress_buckets


async def test_older_work_claim_cannot_defer_newer_completion(store):
    lease, _, job = await registered(store)
    work = await store.pending_work("c")
    claim = await store.claim_work("c", generation_window=30, revision=work["pending_revision"])
    await store.call(lambda conn: store._bump_work(conn, "c", run_id=job["run_id"], now=store._now(conn)))
    await store.defer_work("c", retry_in=100, generation=claim["generation"], revision=claim["revision"])
    assert (await store.pending_work("c"))["retry_at"] == 0
    await store.ack_work("c", claim["revision"], claim["generation"])
    assert (await store.pending_work("c"))["pending_revision"] > claim["revision"]
    await store.release(lease)


async def test_completed_run_retires_its_wakeup(config):
    async def handler(a, c):
        return "done"
    model = ScriptedModel([tool_completion("job", {}), Completion("done")])
    async with sdk_for(async_config(config), model,
        tools=[ToolSpec("job", "d", Args, handler, True)]) as sdk:
        await stop_scheduler(sdk)
        assert (await sdk.as_owner("test-owner").run("c", "task")).status == "completed"
        # A scheduler iteration may have deferred this wakeup just before it was
        # cancelled. Re-arm it so the assertion is about retirement, not about an
        # intentional retry interval that has not elapsed yet.
        await sdk.store.rearm_work("c")
        pending = await sdk.store.pending_work("c")
        await sdk._handle_work(pending)
        current = await sdk.store.pending_work("c")
        assert current["pending_revision"] == current["handled_revision"]


async def test_automatic_resume_is_bound_to_the_expected_run(config):
    async with sdk_for(async_config(config), ScriptedModel([])) as sdk:
        await stop_scheduler(sdk)
        await sdk.store.create_conversation("c", sdk._system_prompt(), owner_id="test-owner")
        lease = await sdk.store.acquire("run:c", 30)
        run = await sdk.store.start_run(lease, "c", "task", "request")
        await sdk.store.set_run_waiting(lease, run["id"], reason="awaiting_background_jobs", required_jobs=[])
        await sdk.store.set_run_status(lease, run["id"], "paused", reason="awaiting_background_jobs")
        await sdk.store.release(lease)
        result = await sdk._with_runner("c", None, None, automatic=True, expected_run_id="older-run")
        assert result.reason == "different_run"
        assert (await sdk.store.get_run(run["id"]))["status"] == "paused"


async def test_reference_adapter_terminal_status_is_repeatable():
    adapter = SubprocessAdapter([sys.executable, "-c", "print('done')"])
    try:
        operation = await adapter.start({}, AsyncJobController("job", "key", 1))
        async def terminal():
            status = await adapter.status(operation)
            return status if status.state != "running" else None
        first = await until(terminal)
        assert first.state == "completed"
        assert await adapter.status(operation) == first
        assert await adapter.cancel(operation) == first
    finally:
        await adapter.close()
