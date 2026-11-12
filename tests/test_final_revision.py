"""End-to-end regressions for the final lifecycle review."""
from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar

import pytest

from continuum_agent import (
    AdapterStatus,
    AgentSDK,
    Completion,
    DatabaseConfig,
    EndpointConfig,
    ExecutionIdentityError,
    LeaseLost,
    RemoteOperation,
    ToolSpec,
)
from continuum_agent.execution import ExecutionTarget
from continuum_agent.json_logging import safe_error_metadata
from continuum_agent.leases import run_leased
from continuum_agent.store import Store
from continuum_agent.types import Lease
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter, tool_completion
from tests.test_async_jobs import async_config, sdk_for, until
from tests.test_structure_hardening import Args, register_job, stop_scheduler


async def test_cancelled_store_close_does_not_cancel_native_work(tmp_path):
    store = Store(DatabaseConfig(url="sqlite:///" + str(tmp_path / "native.db"), workers=1))
    await store.migrate()
    started, release = threading.Event(), threading.Event()

    def native(conn):
        started.set()
        release.wait(5)
        return 7

    caller = asyncio.create_task(store.call(native))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        closing = asyncio.create_task(store.close())
        await asyncio.sleep(0.03)
        closing.cancel()
        await asyncio.gather(closing, return_exceptions=True)
        await asyncio.sleep(0)
        assert store.pending_native_operations == 1
        assert not caller.done()
        assert store._slots.locked()
    finally:
        release.set()
        assert await caller == 7
        await store.close()
    assert store.pending_native_operations == 0


async def test_store_close_is_bounded_when_all_database_workers_are_occupied(tmp_path):
    store = Store(DatabaseConfig(url="sqlite:///" + str(tmp_path / "blocked.db"), workers=1,
                                 statement_timeout_seconds=0.001))
    await store.migrate()
    started, release = threading.Event(), threading.Event()

    def native(conn):
        started.set()
        release.wait(5)

    caller = asyncio.create_task(store.call(native))
    try:
        assert await asyncio.to_thread(started.wait, 2)
        await asyncio.wait_for(store.close(), 1.8)
        assert store.pending_native_operations == 1
        assert not caller.done()
    finally:
        release.set()
        await caller
        await store.close()


async def test_blocking_tool_executor_cannot_starve_database_renewals(tmp_path):
    loop = asyncio.get_running_loop()
    await asyncio.to_thread(lambda: None)
    original = loop._default_executor
    busy_pool = ThreadPoolExecutor(max_workers=1)
    started, release = asyncio.Event(), threading.Event()
    store = Store(DatabaseConfig(url="sqlite:///" + str(tmp_path / "isolated.db"), workers=1))
    await store.migrate()

    def block():
        loop.call_soon_threadsafe(started.set)
        release.wait(5)

    loop.set_default_executor(busy_pool)
    blocked = loop.run_in_executor(None, block)
    try:
        await asyncio.wait_for(started.wait(), 0.5)
        lease = await asyncio.wait_for(store.acquire("run:c", 5), 0.5)
        assert await asyncio.wait_for(store.renew(lease), 0.5)
        request_context = ContextVar("request_context", default="missing")
        request_context.set("request-123")
        assert await store.call(lambda conn: request_context.get()) == "request-123"
        await asyncio.wait_for(store.close(), 0.5)
    finally:
        release.set()
        await blocked
        loop.set_default_executor(original)
        busy_pool.shutdown(wait=False)
        await store.close()


async def test_run_lease_revokes_when_renewal_never_returns():
    release = asyncio.Event()
    cancelled = asyncio.Event()

    class StalledStore:
        async def acquire(self, resource, ttl):
            return Lease(resource, "owner", 1, ttl)

        async def renew(self, lease):
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            return True

        async def release(self, lease):
            pass

    async def work(lease):
        try:
            await asyncio.sleep(10)
        finally:
            cancelled.set()

    try:
        with pytest.raises(LeaseLost):
            await asyncio.wait_for(run_leased(StalledStore(), "r", 0.08, work), 1)
        assert cancelled.is_set()
    finally:
        release.set()
        await asyncio.sleep(0)


async def test_restoring_original_registry_resumes_the_original_foreground_job(config):
    calls = []

    async def original(args, controller):
        calls.append("v1")
        return "verified result"

    async def replacement(args, controller):
        calls.append("v2")
        return "wrong version"

    config = async_config(config)
    v1 = ToolSpec("job", "d", Args, original, True, version="1")
    v2 = ToolSpec("job", "d", Args, replacement, True, version="2")
    async with sdk_for(config, ScriptedModel([]), tools=[v1]) as sdk:
        await stop_scheduler(sdk)
        await sdk.store.create_conversation("c", sdk._system_prompt(), owner_id="test-owner")
        lease = await sdk.store.acquire("run:c", 30)
        run = await sdk.store.start_run(lease, "c", "task", "req")
        await sdk.store.record_completion(lease, "c", run["id"], tool_completion("job", {}))
        tool = (await sdk.store.pending_tools(run["id"]))[0]
        await sdk.store.mark_tool_running(lease, tool["key"])
        target = sdk._static_target("job", v1)
        job = await sdk.store.register_execution(lease, "c", run_id=run["id"],
            execution_key=tool["key"], tool_name="job", arguments={"label": "x"},
            requested_mode="foreground", backend=target.backend, handler_version="1",
            identity_hash=target.identity_hash, timeout_seconds=3)
        await sdk.store.release(lease)
    async with sdk_for(config, ScriptedModel([]), tools=[v2]) as sdk:
        await stop_scheduler(sdk)
        with pytest.raises(ExecutionIdentityError):
            await sdk.as_owner("test-owner").resume("c")
        assert calls == []
        assert (await sdk.store.get_run(run["id"]))["status"] == "needs_recovery"
        assert len(await sdk.store.pending_tools(run["id"])) == 1
        assert (await sdk.store.get_job("c", job["id"]))["state"] == "queued"
    async with sdk_for(config, ScriptedModel([Completion("done")]), tools=[v1]) as sdk:
        await stop_scheduler(sdk)
        assert (await sdk.as_owner("test-owner").resume("c")).status == "completed"
        assert calls == ["v1"]


async def test_deadline_snapshot_does_not_restart_budget_after_dispatch_delay(config):
    called = []

    async def handler(args, controller):
        called.append(True)
        return "too late"

    async with sdk_for(async_config(config), ScriptedModel([])) as sdk:
        await stop_scheduler(sdk)
        lease, _, _, job = await register_job(sdk.store, timeout=0.03)
        claim = await sdk.store.claim_job(job["id"], sdk.supervisor.owner, 30)
        await sdk.store.release(lease)
        await asyncio.sleep(0.06)
        sdk.supervisor._resume_claimed(claim, ExecutionTarget("job", None, handler))

        async def expired():
            row = await sdk.store.get_job("c", job["id"])
            return row if row["state"] == "uncertain" else None

        assert await until(expired)
        assert called == []


async def test_late_remote_start_keeps_handle_and_stops_backend_without_polling(config):
    release = asyncio.Event()

    class Adapter:
        name = "late-start"

        def __init__(self):
            self.cancelled = asyncio.Event()
            self.polls = 0

        async def start(self, args, controller):
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                await release.wait()
            return RemoteOperation("remote-" + "é" * 300)

        async def status(self, operation):
            self.polls += 1
            return AdapterStatus("running")

        async def cancel(self, operation):
            self.cancelled.set()
            return AdapterStatus("cancelled")

    adapter = Adapter()
    tool = ToolSpec("job", "d", Args, None, True, execution_timeout_seconds=0.08, adapter=adapter)
    model = ScriptedModel([tool_completion("job", {"execution_mode": "background"}),
                           Completion("draft"), Completion("draft"), Completion("draft")])
    async with sdk_for(async_config(config), model, tools=[tool]) as sdk:
        await stop_scheduler(sdk)
        try:
            await sdk.as_owner("test-owner").run("c", "task")

            async def uncertain():
                row = (await sdk.store.list_jobs("c", view="all"))[0][0]
                return row if row["state"] == "uncertain" else None

            job = await until(uncertain)
            release.set()
            await asyncio.wait_for(adapter.cancelled.wait(), 1)
            current = await sdk.store.get_job("c", job["id"])
            assert current["remote_operation_id"] == "remote-" + "é" * 300
            assert current["state"] == "uncertain"
            assert adapter.polls == 0
        finally:
            release.set()


async def test_cancel_budget_includes_wait_for_busy_adapter_lock(config):
    release, entered = asyncio.Event(), asyncio.Event()

    class Adapter:
        name = "busy"

        async def start(self, args, controller):
            return RemoteOperation("operation")

        async def status(self, operation):
            entered.set()
            await release.wait()
            return AdapterStatus("running")

        async def cancel(self, operation):
            return AdapterStatus("cancelled")

    tuned = async_config(config)
    tuned = tuned.model_copy(update={"async_tools": tuned.async_tools.model_copy(
        update={"cancel_confirm_seconds": 0.03})})
    model = ScriptedModel([tool_completion("job", {"execution_mode": "background"}),
                           Completion("draft"), Completion("draft"), Completion("draft")])
    async with sdk_for(tuned, model, tools=[ToolSpec("job", "d", Args, None, True, adapter=Adapter())]) as sdk:
        await stop_scheduler(sdk)
        try:
            await sdk.as_owner("test-owner").run("c", "task")
            await asyncio.wait_for(entered.wait(), 1)
            job = (await sdk.store.list_jobs("c", view="all"))[0][0]
            await asyncio.wait_for(sdk.as_owner("test-owner").cancel_job("c", job["id"]), 0.3)
        finally:
            release.set()


async def test_late_remote_handle_cannot_replace_existing_identity(store):
    lease, _, _, job = await register_job(store)
    claim = await store.claim_job(job["id"], "owner", 30)
    generation = claim["claim_generation"]
    await store.settle_job(job["id"], "owner", generation, state="uncertain",
                           content="timeout", side_effects_certain=False)
    await store.set_remote_operation(job["id"], "owner", generation, "original")
    await store.set_remote_operation(job["id"], "owner", generation, "replacement")
    await store.set_remote_operation(job["id"], "owner", generation + 1, "other generation")
    assert (await store.get_job("c", job["id"]))["remote_operation_id"] == "original"
    await store.release(lease)


async def test_expired_originating_claim_can_append_handle_without_renewing_authority(store):
    lease, _, _, job = await register_job(store)
    claim = await store.claim_job(job["id"], "owner", 0.02)
    await asyncio.sleep(0.04)
    await store.set_remote_operation(job["id"], "owner", claim["claim_generation"], "late handle")
    current = await store.get_job("c", job["id"])
    assert current["remote_operation_id"] == "late handle"
    assert current["lease_until"] == claim["lease_until"]
    assert current["state"] == "running"
    assert not await store.job_heartbeat(job["id"], "owner", claim["claim_generation"], 30)
    await store.release(lease)


def test_error_codes_and_sqlstate_cannot_be_arbitrary_application_payloads():
    class BadError(Exception):
        code = "PRIVATE_TRANSCRIPT_MARKER"
        sqlstate = "PRIVATE_TRANSCRIPT_MARKER"
        status_code = True

    metadata = safe_error_metadata(BadError("sensitive"))
    assert "PRIVATE_TRANSCRIPT_MARKER" not in str(metadata)
    assert "status_code" not in metadata


def test_postgres_statement_timeout_cannot_round_down_to_disabled():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        DatabaseConfig(statement_timeout_seconds=0.0001)


async def test_handler_timeout_is_not_misreported_as_execution_deadline(config):
    async def handler(args, controller):
        raise TimeoutError("application timeout")

    model = ScriptedModel([tool_completion("job", {"execution_mode": "background"}),
                           Completion("draft"), Completion("draft"), Completion("draft")])
    async with sdk_for(async_config(config), model,
        tools=[ToolSpec("job", "d", Args, handler, True)]) as sdk:
        await stop_scheduler(sdk)
        await sdk.as_owner("test-owner").run("c", "task")

        async def failed():
            row = (await sdk.store.list_jobs("c", view="all"))[0][0]
            return row if row["state"] == "uncertain" else None

        row = await until(failed)
        assert row["error_type"] == "TimeoutError"


async def test_timeout_reply_matches_authoritative_settled_outcome(config, monkeypatch):
    async def handler(args, controller):
        await asyncio.sleep(10)

    tool = ToolSpec("job", "d", Args, handler, False, execution_timeout_seconds=0.05)
    model = ScriptedModel([tool_completion("job", {}), Completion("done")])
    async with sdk_for(async_config(config), model, tools=[tool]) as sdk:
        await stop_scheduler(sdk)
        original = sdk.store.settle_job

        async def completion_wins(job_id, owner, generation, **kwargs):
            if kwargs.get("error_type") == "ExecutionTimeout":
                return await original(job_id, owner, generation, state="completed",
                                      content="backend already completed", side_effects_certain=True)
            return await original(job_id, owner, generation, **kwargs)

        monkeypatch.setattr(sdk.store, "settle_job", completion_wins)
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.status == "completed"
        replies = [m.content for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert replies == ["backend already completed"]


@pytest.mark.parametrize("stream", [False, True])
async def test_real_http_provider_recovers_from_context_overflow(config, stream):
    """Exercise real loopback HTTP, JSON error normalization, and SDK recovery together."""
    counter = TestCounter()
    requests, errors, clients = [], [], set()

    async def serve(reader, writer):
        try:
            header = (await reader.readuntil(b"\r\n\r\n")).decode("ascii")
            length = int(next(line.split(":", 1)[1] for line in header.split("\r\n")
                              if line.lower().startswith("content-length:")))
            payload = json.loads(await reader.readexactly(length))
            size = counter.count(payload["messages"], payload.get("tools")) + payload["max_completion_tokens"]
            requests.append(size)
            if size > 4096:
                status = "400 Bad Request"
                body = {"error": {"code": "invalid_request_error", "type": "context_length_exceeded",
                                  "limit": 4096}}
            else:
                status = "200 OK"
                body = {"choices": [{"message": {"role": "assistant", "content": "verified"},
                                     "finish_reason": "stop"}],
                        "usage": {"completion_tokens": 1}}
            content_type = "application/json"
            if status == "200 OK" and payload["stream"]:
                body["choices"][0]["delta"] = body["choices"][0].pop("message")
                encoded = ("data: " + json.dumps(body) + "\n\ndata: [DONE]\n\n").encode()
                content_type = "text/event-stream"
            else:
                encoded = json.dumps(body).encode()
            writer.write((f"HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\n"
                          f"Content-Length: {len(encoded)}\r\nConnection: close\r\n\r\n").encode() + encoded)
            await writer.drain()
        except Exception as error:
            errors.append(type(error).__name__)
        finally:
            writer.close()
            await writer.wait_closed()

    def connected(reader, writer):
        task = asyncio.create_task(serve(reader, writer))
        clients.add(task)
        task.add_done_callback(clients.discard)

    server = await asyncio.start_server(connected, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        tuned = config.model_copy(update={
            "model": EndpointConfig(base_url=f"http://127.0.0.1:{port}/v1", retries=0, stream=stream),
            "agent": config.agent.model_copy(update={"context_window": 50000, "max_output_tokens": 6000}),
        })
        try:
            async with AgentSDK(tuned, embedder=FakeEmbedder(), index=FakeIndex(),
                                token_counter=counter) as sdk:
                result = await sdk.as_owner("test-owner").run("c", "task")
                assert result.status == "completed" and result.content == "verified"
        finally:
            if clients:
                await asyncio.gather(*clients)
    assert errors == []
    assert len(requests) == 2
    assert requests[0] > 4096 >= requests[1]
