"""Persistence guarantees of the orchestration layer: schema, fencing, races, isolation."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import inspect, text, update
from sqlalchemy.exc import IntegrityError

from perennial_agent import (
    Completion,
    ConfigurationError,
    ExecutionIdentity,
    LeaseLost,
    ToolDecision,
    ToolResult,
)
from perennial_agent import schema as s
from perennial_agent.migrations import HEAD
from perennial_agent.store import Store
from perennial_agent.types import EventSpec
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import (
    PendingExecutor,
    build_then_answer,
    callback_hooks,
    events_of,
    kinds,
    make_sdk,
)


async def test_fresh_schema_has_the_orchestration_tables_and_constraints(store):
    def inspect_schema(conn):
        inspector = inspect(conn)
        tables = set(inspector.get_table_names())
        assert {"tool_continuations", "tool_authorizations", "signals", "responses"} <= tables
        assert any(c["unique"] and c["column_names"] == ["uid"]
                   for c in inspector.get_indexes("events")) or any(
            c["column_names"] == ["uid"] for c in inspector.get_unique_constraints("events"))
        signal_uniques = {tuple(u["column_names"]) for u in inspector.get_unique_constraints("signals")}
        assert ("conversation_id", "event_id") in signal_uniques
        response_uniques = {tuple(u["column_names"])
                            for u in inspector.get_unique_constraints("responses")}
        assert ("conversation_id", "sequence") in response_uniques
        assert ("principal_id", "idempotency_key") in response_uniques
        assert {tuple(i["column_names"]) for i in inspector.get_indexes("responses")} >= {
            ("status", "background")}
        run_columns = {c["name"] for c in inspector.get_columns("runs")}
        assert {"correlation_id", "suspend_requested_at", "cancel_requested_at",
                "cancel_acknowledged_at", "started_at"} <= run_columns
    await store.call(inspect_schema, write=False)
    assert HEAD == 35


async def test_an_unsupported_older_schema_is_rejected_unchanged(config):
    first = Store(config.database)
    await first.migrate()
    await first.call(lambda conn: conn.execute(update(s.schema_revision).values(revision=9)))
    await first.close()
    second = Store(config.database)
    try:
        with pytest.raises(ConfigurationError, match="revision 9 cannot be upgraded.*Nothing was changed"):
            await second.migrate()
        with pytest.raises(ConfigurationError, match="revision|schema|Unsupported"):
            await second.check_schema()
    finally:
        await second.close()


async def test_database_enforces_idempotency_at_the_constraint_level(store):
    await store.create_conversation("c", "system", owner_id="test-owner")
    now = 1.0
    signal = dict(conversation_id="c", seq=1, event_id="e", event_type="t", schema_version="1",
                  source="s", occurred_at=now, payload={}, delivery={}, payload_digest="d",
                  received_at=now, status="pending")

    def insert_twice(conn):
        conn.execute(s.signals.insert().values(**signal))
        conn.execute(s.signals.insert().values(**{**signal, "seq": 2}))
    with pytest.raises(IntegrityError):
        await store.call(insert_twice)

    def duplicate_event_uid(conn):
        row = dict(conversation_id="c", id=1, kind="k", data={}, created_at=now, uid="evt_same")
        conn.execute(s.events.insert().values(**row))
        conn.execute(s.events.insert().values(**{**row, "id": 2}))
    with pytest.raises(IntegrityError):
        await store.call(duplicate_event_uid)


async def test_stale_lease_cannot_change_run_state_or_consume_signals(store):
    await store.create_conversation("c", "system", owner_id="test-owner")
    stale = await store.acquire("run:c", 30)
    assert stale is not None
    run = await store.start_run(stale, "c", "task", "r1")
    await store.release(stale)
    fresh = await store.acquire("run:c", 30)
    assert fresh is not None and fresh.fence > stale.fence
    with pytest.raises(LeaseLost):
        await store.set_run_status(stale, run["id"], "suspended",
                                   events=[EventSpec("agent.run.suspended", {})])
    with pytest.raises(LeaseLost):
        await store.control.acknowledge_cancel(stale, run["id"])
    with pytest.raises(LeaseLost):
        await store.control.enter_waiting_authorization(stale, run["id"], "k")
    with pytest.raises(LeaseLost):
        await store.signals.claim(stale, "c", run["id"], limit=5, per_signal_chars=100)
    assert (await store.get_run(run["id"]))["status"] == "running"
    await store.set_run_status(fresh, run["id"], "suspended")
    await store.release(fresh)


async def test_parallel_deliveries_of_one_result_apply_exactly_once(config):
    executor = PendingExecutor()
    async with make_sdk(config, build_then_answer("ok"), run_command=executor) as sdk:
        key = (await sdk.as_owner("test-owner").run("c", "go")).waiting_on[0]
        receipts = await asyncio.gather(*(
            sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="same",
                                   executor_ref="docker-gw") for _ in range(12)))
        assert sorted(r.status for r in receipts).count("accepted") == 1
        assert {r.status for r in receipts} <= {"accepted", "duplicate"}
        resumed = await asyncio.gather(sdk.as_owner("test-owner").resume("c"), sdk.as_owner("test-owner").resume("c"), return_exceptions=True)
        assert any(getattr(r, "status", None) == "completed" for r in resumed)
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert len(replies) == 1 and replies[0].content == "same"
        names = kinds(await events_of(sdk, "c"))
        assert names.count("tool.result_submitted") == 1


async def test_racing_conflicting_results_leave_exactly_one_winner(config):
    executor = PendingExecutor()
    async with make_sdk(config, build_then_answer("ok"), run_command=executor) as sdk:
        key = (await sdk.as_owner("test-owner").run("c", "go")).waiting_on[0]
        outcomes = await asyncio.gather(*(
            sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result=f"answer-{i}",
                                   executor_ref="docker-gw") for i in range(5)),
            return_exceptions=True)
        accepted = [o for o in outcomes if not isinstance(o, BaseException)
                    and o.status == "accepted"]
        assert len(accepted) == 1
        await sdk.as_owner("test-owner").resume("c")
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert reply.content.startswith("answer-")


class PerTaskModel:
    """Answers from the conversation it is shown, so concurrent runs cannot be confused."""

    async def complete(self, messages, *, tools=None, max_output_tokens=100, summarizing=False):
        from tests.helpers import SUMMARY
        if summarizing:
            return Completion(SUMMARY)
        user = next(m["content"] for m in messages if m["role"] == "user")
        if any(m["role"] == "tool" for m in messages):
            tool = next(m["content"] for m in messages if m["role"] == "tool")
            return Completion(f"finished [{user}] with [{tool}]")
        return tool_completion("run_command", {"command": "build"}, "b")


async def test_independent_conversations_keep_their_own_identity_and_pending_state(config):
    executor = PendingExecutor()
    seen = {}

    async def run_command(arguments, context):
        seen[context.conversation_id] = (context.sandbox_id, context.agent_id)
        return await executor(arguments, context)

    async with make_sdk(config, PerTaskModel(), run_command=run_command) as sdk:
        results = dict(zip(
            [f"c{i}" for i in range(5)],
            await asyncio.gather(*(sdk.as_owner("test-owner").run(
                f"c{i}", f"task {i}", identity=ExecutionIdentity(
                    agent_id=f"agent-{i}", sandbox_id=f"sbx-{i}")) for i in range(5))),
            strict=True))
        assert all(r.status == "waiting_tool" for r in results.values())
        assert seen == {f"c{i}": (f"sbx-{i}", f"agent-{i}") for i in range(5)}
        pending = await sdk.as_owner("test-owner").list_pending_tools()
        assert {p.conversation_id for p in pending} == set(results)
        assert len({p.execution_key for p in pending}) == 5
        # Completing one conversation touches no other.
        target = next(p for p in pending if p.conversation_id == "c3")
        await sdk.as_owner("test-owner").submit_tool_result("c3", execution_key=target.execution_key,
                                     result="c3 done", executor_ref="docker-gw")
        statuses = {cid: (await sdk.as_owner("test-owner").status(cid))["run_state"] for cid in results}
        assert statuses == {"c0": "waiting_tool", "c1": "waiting_tool", "c2": "waiting_tool",
                            "c3": "queued", "c4": "waiting_tool"}
        assert [r.conversation_id for r in await sdk.as_system().list_runnable()] == ["c3"]
        for cid in ("c0", "c1", "c2", "c4"):
            wrong = next(p for p in pending if p.conversation_id == cid)
            with pytest.raises(Exception, match="No pending tool execution"):
                await sdk.as_owner("test-owner").submit_tool_result("c3", execution_key=wrong.execution_key,
                                             result="x", executor_ref="docker-gw")
        # Finish them all concurrently; each answer belongs to its own task and result.
        for p in pending:
            if p.conversation_id != "c3":
                await sdk.as_owner("test-owner").submit_tool_result(p.conversation_id, execution_key=p.execution_key,
                                             result=f"{p.conversation_id} done",
                                             executor_ref="docker-gw")
        finals = await asyncio.gather(*(sdk.as_owner("test-owner").resume(f"c{i}") for i in range(5)))
        for i, final in enumerate(finals):
            assert final.content == f"finished [task {i}] with [c{i} done]"


async def test_state_survives_closing_and_reopening_the_database(config):
    async with make_sdk(config, ScriptedModel([tool_completion("run_command", {"command": "x"}, "x")]),
                        run_command=PendingExecutor(),
                        tool_hooks=callback_hooks(before=_defer)) as first:
        waiting = await first.as_owner("test-owner").run("c", "go", identity=ExecutionIdentity(agent_id="a-1"))
        assert waiting.status == "waiting_authorization"
        await first.as_owner("test-owner").submit_signal("c", _signal())
    async with make_sdk(config, ScriptedModel([]), run_command=PendingExecutor(),
                        tool_hooks=callback_hooks(before=_defer)) as reopened:
        work = await reopened.as_owner("test-owner").pending_work("c")
        assert work.run_state == "waiting_authorization" and work.pending_signals == 1
        assert work.pending_authorizations[0].authorization_request_id == waiting.waiting_on[0]
        assert (await reopened.as_owner("test-owner").status("c"))["identity"] == {"agent_id": "a-1"}
        assert (await reopened.as_owner("test-owner").read_events("c", 0)).events


async def _defer(request):
    return ToolDecision.defer("ask")


def _signal():
    from perennial_agent import ExternalSignal
    return ExternalSignal(event_id="e1", event_type="timer.triggered", source="clock")


async def test_identity_cannot_change_implicitly_but_can_explicitly(config):
    async with make_sdk(config, ScriptedModel([Completion("a"), Completion("b")])) as sdk:
        await sdk.as_owner("test-owner").run("c", "one", identity=ExecutionIdentity(sandbox_id="sbx-1"))
        with pytest.raises(ConfigurationError, match="identity"):
            await sdk.as_owner("test-owner").run("c", "two", identity=ExecutionIdentity(sandbox_id="sbx-2"))
        await sdk.as_owner("test-owner").reconfigure_identity("c", ExecutionIdentity(sandbox_id="sbx-2"))
        assert (await sdk.as_owner("test-owner").status("c"))["identity"] == {"sandbox_id": "sbx-2"}
        assert (await sdk.as_owner("test-owner").run("c", "two")).status == "completed"
        assert "conversation.identity_changed" in kinds(await events_of(sdk, "c"))


async def test_result_digest_audit_never_stores_content_in_events(config):
    executor = PendingExecutor()
    async with make_sdk(config, build_then_answer("ok"), run_command=executor) as sdk:
        key = (await sdk.as_owner("test-owner").run("c", "go")).waiting_on[0]
        await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result=ToolResult("TOP-SECRET-LOG"),
                                     executor_ref="docker-gw")
        assert "TOP-SECRET-LOG" not in str([e.data for e in await events_of(sdk, "c")])
        row = await sdk.store.control.get_continuation(key)
        assert row["result"] == "TOP-SECRET-LOG" and row["result_digest"]
        # Direct SQL sanity: the table holds one row per execution key.
        count = await sdk.store.call(lambda conn: conn.execute(
            text("select count(*) from tool_continuations")).scalar(), write=False)
        assert count == 1
