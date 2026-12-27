"""Regression tests for the structure/resilience audit (S01-S09).

Each test pins a failure mode that was reproduced during the audit. They use temporary
SQLite databases, scripted models, and fake adapters only: no network, no real model,
no production credentials. Where a test simulates a shortened lease or a failing
heartbeat it does so on the test instance, not the host clock or a live service.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time as real_time

import pytest
from pydantic import Field
from sqlalchemy import delete

from perennial_agent import (
    AgentConfig,
    AsyncToolConfig,
    Completion,
    DatabaseConfig,
    EmbeddingConfig,
    MemoryConfig,
    SDKConfig,
    ToolSpec,
)
from perennial_agent import schema as schema_module
from perennial_agent.errors import ExecutionIdentityError, LeaseLost, ProtocolError
from perennial_agent.events import EventBus
from perennial_agent.execution import ExecutionSupervisor, ExecutionTarget
from perennial_agent.json_logging import JsonEventFormatter, safe_error_metadata
from perennial_agent.leases import run_leased
from perennial_agent.store import MAX_REMOTE_OPERATION_ID, Store
from perennial_agent.tools import Arguments
from perennial_agent.types import Event, Lease
from tests.helpers import ScriptedModel, tool_completion
from tests.test_async_jobs import async_config, sdk_for, until

MARKER = "PRIVATE_TRANSCRIPT_MARKER"


class Args(Arguments):
    label: str = Field(default="x", min_length=1)


async def stop_scheduler(sdk) -> None:
    sdk._scheduler.cancel()
    await asyncio.gather(sdk._scheduler, return_exceptions=True)
    sdk._scheduler = None


def make_config(tmp_path, name: str = "agent.db") -> SDKConfig:
    return SDKConfig(
        database=DatabaseConfig(url="sqlite:///" + str(tmp_path / name), auto_migrate=True),
        embedding=EmbeddingConfig(dimensions=4),
        memory=MemoryConfig(embedding_workers=0, chunk_chars=400, overlap_chars=40,
                            retry_base_seconds=0),
        agent=AgentConfig(context_window=32768, max_output_tokens=1000,
                          summary_output_tokens=2000, safety_tokens=100),
    )


async def register_job(store, *, backend: str = "tool", version: str = "1",
                       identity_hash: str | None = None, timeout: float = 5.0,  # noqa: ASYNC109 -- test fixture value, not a wait
                       limits=None, execution_key: str | None = None):
    """A queued job plus the journal entry that authorizes it."""
    await store.create_conversation("c", "system", owner_id="test-owner")
    lease = await store.acquire("run:c", 30)
    run = await store.start_run(lease, "c", "task", "req")
    await store.record_completion(lease, "c", run["id"], tool_completion("job", {}, "t"))
    execution = (await store.pending_tools(run["id"]))[0]
    job = await store.register_execution(
        lease, "c", run_id=run["id"],
        execution_key=execution_key or execution["key"], tool_name="job", arguments={},
        requested_mode="background", backend=backend, handler_version=version,
        identity_hash=identity_hash, timeout_seconds=timeout, limits=limits,
    )
    return lease, run, execution, job


# -- S01: execution identity is enforced on every entry point ------------------ #
async def test_register_refuses_a_changed_handler_version(store):
    v1 = ExecutionTarget("job", None, None, backend="tool", handler_version="1")
    lease, _, _, job = await register_job(store, identity_hash=v1.identity_hash)
    with pytest.raises(ExecutionIdentityError):
        await store.register_execution(
            lease, "c", run_id=job["run_id"], execution_key=job["execution_key"],
            tool_name="job", arguments={}, requested_mode="foreground",
            backend="tool", handler_version="2",
            identity_hash=ExecutionTarget("job", None, None, backend="tool",
                                          handler_version="2").identity_hash,
        )
    current = await store.get_job("c", job["id"])
    assert current["state"] == "queued"
    assert current["handler_version"] == "1"


@pytest.mark.parametrize("mode", ["foreground", "background"])
async def test_dispatch_does_not_run_a_replacement_handler(config, mode):
    called: list[str] = []

    async def version_two(arguments, controller):
        called.append("v2")
        return "v2 ran"

    spec = ToolSpec(name="job", description="d", arguments=Args, handler=version_two,
                    background_supported=True, version="2")
    model = ScriptedModel([])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        await stop_scheduler(sdk)
        v1 = ExecutionTarget("job", None, None, backend="tool", handler_version="1")
        lease, run, execution, job = await register_job(sdk.store,
                                                        identity_hash=v1.identity_hash)
        with pytest.raises(ExecutionIdentityError):
            await sdk.supervisor.dispatch(
                lease, conversation_id="c", run_id=run["id"],
                execution_key=execution["key"], arguments={}, mode=mode,
                target=ExecutionTarget("job", None, version_two, backend="tool",
                                       handler_version="2"),
            )
        assert called == [], "a changed handler must never execute"
        current = await sdk.store.get_job("c", job["id"])
        assert current["state"] == "queued"
        assert current["handler_version"] == "1"


async def test_recovery_refuses_a_changed_identity(config):
    async def version_two(arguments, controller):  # pragma: no cover - must not run
        raise AssertionError("replacement handler must not run")

    spec = ToolSpec(name="job", description="d", arguments=Args, handler=version_two,
                    background_supported=True, version="2")
    async with sdk_for(async_config(config), ScriptedModel([]), tools=[spec]) as sdk:
        await stop_scheduler(sdk)
        v1 = ExecutionTarget("job", None, None, backend="tool", handler_version="1")
        lease, _, _, job = await register_job(sdk.store, identity_hash=v1.identity_hash)
        row = await sdk.store.get_job("c", job["id"])
        with pytest.raises(ExecutionIdentityError):
            await sdk._recovery_target(row)
        await sdk.store.release(lease)
        refused = await sdk.supervisor.reconcile_expired()
        assert job["id"] in refused["refused"]
        current = await sdk.store.get_job("c", job["id"])
        assert current["state"] == "queued"
        assert current["error_type"] == "ExecutionIdentityMismatch"


# -- S02: one authoritative clock for deadlines ------------------------------- #
async def test_claim_reports_database_remaining_budget(store):
    _, _, _, job = await register_job(store, timeout=30)
    claim = await store.claim_job(job["id"], "owner", 30)
    assert claim is not None
    remaining = claim["deadline_remaining"]
    assert remaining is not None and 0 < remaining <= 30
    # `db_now` and `deadline_at` are the same clock domain.
    assert claim["deadline_at"] - claim["db_now"] == pytest.approx(remaining, abs=0.01)


async def test_reconnect_keeps_the_original_remaining_budget(store):
    _, _, _, job = await register_job(store, timeout=30)
    claim = await store.claim_job(job["id"], "owner", 30)
    await store.set_remote_operation(job["id"], "owner", claim["claim_generation"], "op")
    # Expire the claim and move the original deadline into the past.
    await store.call(lambda conn: conn.execute(schema_module.async_jobs.update().where(
        schema_module.async_jobs.c.id == job["id"]).values(lease_until=0, deadline_at=0)))
    examined = await store.get_job("c", job["id"])
    reclaimed = await store.claim_recovery_job(examined, "owner2", 30)
    assert reclaimed is not None
    assert reclaimed["deadline_remaining"] == 0


async def test_host_wall_clock_jump_does_not_extend_the_budget(config, monkeypatch):
    started = asyncio.Event()

    async def slow(arguments, controller):
        started.set()
        await asyncio.sleep(0.6)
        return "too late"

    spec = ToolSpec(name="slow", description="d", arguments=Args, handler=slow,
                    background_supported=True, execution_timeout_seconds=0.15)
    model = ScriptedModel([
        tool_completion("slow", {"execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        await stop_scheduler(sdk)
        # The application wall clock jumps forward; the monotonic deadline must not.
        class SkewedClock:
            monotonic = staticmethod(real_time.monotonic)
            time = staticmethod(lambda: real_time.time() + 3600)
        monkeypatch.setattr("perennial_agent.execution.time", SkewedClock)
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        job = await until(_state_is(sdk, job_id, "uncertain"))
        assert job, "a host clock jump must not extend the execution budget"


async def required_jobs(sdk, run_id):
    state = await sdk.store.run_async_state(run_id)
    return list((state or {}).get("required_jobs") or [])


def _state_is(sdk, job_id, expected):
    async def check():
        job = await sdk.as_owner("test-owner").get_job("c", job_id)
        return job if job and job["state"] == expected else None
    return check


# -- S03: cancellation is bounded at every boundary --------------------------- #
class ResistantHandler:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def __call__(self, arguments, controller):
        self.started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            self.cancelled.set()
            await asyncio.sleep(0.2)
        return "resistant"


async def test_cancellation_resistant_handler_cannot_hold_the_job_running(config):
    handler = ResistantHandler()
    spec = ToolSpec(name="stuck", description="d", arguments=Args, handler=handler,
                    background_supported=True, execution_timeout_seconds=0.15)
    model = ScriptedModel([
        tool_completion("stuck", {"execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        await stop_scheduler(sdk)
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        settled = await until(_state_is(sdk, job_id, "uncertain"), timeout=5)
        assert settled, "supervision must bound its own wait, not the handler's"
        assert handler.cancelled.is_set()


class _FakeLeaseStore:
    async def acquire(self, resource, ttl):
        return Lease(resource, "owner", 1, ttl)

    async def renew(self, lease):
        await asyncio.sleep(0.01)
        return False

    async def release(self, lease):
        return None


async def test_lease_loss_is_reported_even_if_work_resists_cancellation():
    async def operation(lease):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)
        return "resistant"

    with pytest.raises(LeaseLost):
        await asyncio.wait_for(
            run_leased(_FakeLeaseStore(), "run:c", 0.05, operation), timeout=3)


async def test_observer_cannot_hold_a_committed_event_indefinitely(store):
    await store.create_conversation("c", "system", owner_id="test-owner")

    async def callback(event):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)

    bus = EventBus(store, callback, callback_timeout=0.05)
    event = Event("c", 0, "probe", 0.0)
    await asyncio.wait_for(bus.notify(event), timeout=2)


# -- S04: heartbeat failure revokes local authority --------------------------- #
async def test_repeated_heartbeat_failure_stops_local_work(config):
    handler = ResistantHandler()
    spec = ToolSpec(name="stuck", description="d", arguments=Args, handler=handler,
                    background_supported=True)
    model = ScriptedModel([
        tool_completion("stuck", {"execution_mode": "background"}, "c1"),
        Completion("note"), Completion("final"),
    ])
    async with sdk_for(async_config(config), model, tools=[spec]) as sdk:
        await stop_scheduler(sdk)
        # Shortened for the test, but long enough for the handler to start on a loaded machine.
        sdk.supervisor._lease_ttl = lambda: 1.0
        revoked: list[str] = []
        original_revoke = sdk.supervisor._revoke_authority

        async def record_revoke(running, reason):
            revoked.append(reason)
            await original_revoke(running, reason)

        sdk.supervisor._revoke_authority = record_revoke  # type: ignore[method-assign]

        async def failing_heartbeat(*args, **kwargs):
            raise RuntimeError("synthetic heartbeat write failure")

        sdk.store.job_heartbeat = failing_heartbeat
        result = await sdk.as_owner("test-owner").run("c", "task")
        job_id = (await required_jobs(sdk, result.run_id))[0]
        assert await until(lambda: _true(handler.cancelled.is_set()), timeout=5), \
            "local work must observe revocation when renewal cannot be confirmed"
        # Revocation may already have completed before this call returns, so the reason
        # is observed rather than the supervisor's short-lived in-memory handle. Which of
        # the renewal-failure reasons fires depends on where the shortened window elapses.
        assert revoked, "local authority must be revoked when renewal cannot be confirmed"
        assert revoked[0] in {"heartbeat_write_failed", "heartbeat_lease_expired",
                              "late_renewal"}
        assert await until(lambda: _true(job_id not in sdk.supervisor._running), timeout=5)


async def _true(value):
    return value


# -- S05: native completion owns slot accounting ------------------------------- #
async def test_repeated_cancellation_does_not_forget_native_work(tmp_path):
    store = Store(DatabaseConfig(url="sqlite:///" + str(tmp_path / "db.sqlite"),
                                 workers=1, auto_migrate=True))
    await store.migrate()
    started = threading.Event()
    release = threading.Event()

    def blocking(conn):
        started.set()
        release.wait(10)
        return 1

    task = asyncio.create_task(store.call(blocking))
    assert await asyncio.to_thread(started.wait, 5), "native call did not start"
    try:
        task.cancel()
        # A regression here would wait for native completion inside the cancellation
        # handler, so fail fast instead of hanging the test.
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), timeout=2)
        task.cancel()  # a second cancellation must not free the slot early
        await asyncio.sleep(0)
        assert store.pending_native_operations == 1
    finally:
        release.set()
    assert await until(lambda: _zero(store.pending_native_operations), timeout=5)
    assert await store.call(lambda conn: 1) == 1
    await store.close()


async def _zero(value):
    return value == 0


# -- S06: opaque remote handles round-trip exactly ----------------------------- #
async def test_long_remote_operation_id_is_persisted_exactly(store):
    _, _, _, job = await register_job(store)
    claim = await store.claim_job(job["id"], "owner", 30)
    handle = "op-" + "x" * 300 + "-tail-\u00e9"
    await store.set_remote_operation(job["id"], "owner", claim["claim_generation"], handle)
    current = await store.get_job("c", job["id"])
    assert current["remote_operation_id"] == handle


async def test_unsupported_remote_handle_fails_explicitly(store):
    _, _, _, job = await register_job(store)
    claim = await store.claim_job(job["id"], "owner", 30)
    with pytest.raises(ProtocolError):
        await store.set_remote_operation(job["id"], "owner", claim["claim_generation"],
                                         "y" * (MAX_REMOTE_OPERATION_ID + 1))
    current = await store.get_job("c", job["id"])
    assert current["remote_operation_id"] is None


# -- S07: exception payloads never enter metadata logs/events ------------------ #
class LeakyError(Exception):
    code = "StatementError"


async def test_exception_text_never_reaches_logs_or_events(store):
    await store.create_conversation("c", "system", owner_id="test-owner")
    bus = EventBus(store)
    supervisor = ExecutionSupervisor(store, bus, AsyncToolConfig(
        enabled=True, heartbeat_seconds=0.05, execution_timeout_seconds=5,
        foreground_yield_after_seconds=0.05), AgentConfig())
    exc = LeakyError(f"INSERT failed with parameter {MARKER}")
    metadata = safe_error_metadata(exc, operation="insert")
    assert MARKER not in repr(metadata)
    assert metadata["error_type"] == "LeakyError"
    assert "error_code" not in metadata

    record = logging.LogRecord("perennial_agent", logging.INFO, __file__, 1,
                               "probe", (), None)
    for key, value in metadata.items():
        setattr(record, key, value)
    rendered = JsonEventFormatter().format(record)
    assert MARKER not in rendered

    await supervisor._emit_failure("c", "job-1", exc)
    events = await store.list_events("c", 0)
    emitted = [event for event in events if event.kind == "job_exception"]
    assert emitted, "the failure is still observable"
    assert MARKER not in repr(emitted[0].data)
    assert "message" not in emitted[0].data


def make_config_for_async():
    return AsyncToolConfig(enabled=True, heartbeat_seconds=0.05,
                           execution_timeout_seconds=5)


# -- S08: archived rows count toward the physical bound ----------------------- #
async def test_archived_rows_count_toward_the_retained_bound(store):
    limits = AsyncToolConfig(enabled=True, max_retained_jobs_per_conversation=1,
                             heartbeat_seconds=0.05, execution_timeout_seconds=5,
                             foreground_yield_after_seconds=0.05)
    lease, _, _, first = await register_job(store, execution_key="k1")
    await store.release(lease)
    await store.call(lambda conn: conn.execute(schema_module.async_jobs.update().where(
        schema_module.async_jobs.c.id == first["id"]).values(archived_at=1)))
    assert await store.retained_job_count("c") == 1
    new_lease = await store.acquire("run:c", 30)
    assert new_lease is not None
    with pytest.raises(ValueError):
        await store.register_execution(
            new_lease, "c", run_id=first["run_id"],
            execution_key="k2", tool_name="job", arguments={},
            requested_mode="background", limits=limits)
    breakdown = await store.retained_job_breakdown("c")
    assert breakdown == {"active": 0, "archived": 1, "retained": 1}


async def test_stale_schema_version_is_rejected_without_mutation(tmp_path):
    from perennial_agent import ConfigurationError

    store = Store(DatabaseConfig(url="sqlite:///" + str(tmp_path / "stale.db"),
                                 auto_migrate=False))
    await store.migrate()

    def downgrade(conn):
        conn.execute(delete(schema_module.schema_revision))
        conn.execute(schema_module.schema_revision.insert().values(id=1, revision=7))

    await store.call(downgrade)
    with pytest.raises(ConfigurationError, match="revision|schema|Unsupported"):
        await store.migrate()
    with pytest.raises(ConfigurationError, match="revision|schema|Unsupported"):
        await store.check_schema()
    # The rejection must not have rewritten the stamp or added columns.
    version = await store.call(
        lambda conn: conn.scalar(schema_module.schema_revision.select().with_only_columns(
            schema_module.schema_revision.c.revision)), write=False)
    assert version == 7
    await store.close()


# -- S09: adapter ownership is explicit --------------------------------------- #
class ClosingAdapter:
    name = "closing"

    def __init__(self) -> None:
        self.close_calls = 0

    async def start(self, arguments, controller):
        from perennial_agent import RemoteOperation
        return RemoteOperation("op")

    async def status(self, operation):
        from perennial_agent import AdapterStatus
        return AdapterStatus("completed", "ok")

    async def close(self) -> None:
        self.close_calls += 1


async def test_caller_owned_adapter_survives_sdk_close(tmp_path):
    adapter = ClosingAdapter()
    spec = ToolSpec(name="job", description="d", arguments=Args, handler=None,
                    background_supported=True, adapter=adapter)
    async with sdk_for(async_config(make_config(tmp_path, "one.db")), ScriptedModel([]),
                       tools=[spec]) as sdk:
        await stop_scheduler(sdk)
    assert adapter.close_calls == 0, "a caller-owned adapter must not be closed"


async def test_explicitly_owned_adapter_is_closed_exactly_once(tmp_path):
    adapter = ClosingAdapter()
    first = ToolSpec(name="one", description="d", arguments=Args, handler=None,
                     background_supported=True, adapter=adapter, own_adapter=True)
    second = ToolSpec(name="two", description="d", arguments=Args, handler=None,
                      background_supported=True, adapter=adapter, own_adapter=True)
    async with sdk_for(async_config(make_config(tmp_path, "two.db")), ScriptedModel([]),
                       tools=[first, second]) as sdk:
        await stop_scheduler(sdk)
    assert adapter.close_calls == 1
