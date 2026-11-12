"""Blocking asynchronous tools: dispatch -> waiting_tool -> release -> external result -> resume."""
from __future__ import annotations

import asyncio

import pytest

from continuum_agent import (
    Completion,
    RecoveryRequired,
    ToolCompletionRejected,
    ToolHooks,
    ToolPending,
    ToolRejected,
    ToolResult,
    ToolResultConflict,
    UnknownExecution,
)
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import PendingExecutor, build_then_answer, events_of, kinds, make_sdk


async def test_worker_a_waits_worker_b_resumes_without_duplicate_dispatch(config):
    executor = PendingExecutor()
    model_a = build_then_answer()
    async with make_sdk(config, model_a, run_command=executor) as worker_a:
        first = await worker_a.as_owner("test-owner").run("c", "build the image", request_id="r1")
        assert first.status == "waiting_tool" and first.content == ""
        assert len(first.waiting_on) == 1
        key = first.waiting_on[0]
        status = await worker_a.as_owner("test-owner").status("c")
        # Released: nothing holds the conversation while the build runs elsewhere.
        assert status["run_state"] == "waiting_tool" and not status["runner_live"]
        pending = await worker_a.as_owner("test-owner").list_pending_tools("c")
        assert [p.execution_key for p in pending] == [key]
        record = pending[0]
        assert record.external_job_id == "job-1" and record.executor_ref == "docker-gw"
        assert record.metadata == {"image": "app:1"} and record.tool_name == "run_command"
        assert record.conversation_id == "c" and record.run_id == first.run_id
        assert record.tool_call_id == "build" and record.dispatched_at > 0
        # Resuming while the build runs is a cheap no-op: no model call, no redispatch.
        again = await worker_a.as_owner("test-owner").resume("c")
        assert again.status == "waiting_tool" and again.waiting_on == (key,)
        assert len(model_a.calls) == 1 and len(executor.calls) == 1
    # ---- Worker A is gone. The platform finishes the build and tells *anyone*.
    model_b = ScriptedModel([Completion("the image is built")])
    async with make_sdk(config, model_b, run_command=executor) as worker_b:
        receipt = await worker_b.as_owner("test-owner").submit_tool_result(
            "c", execution_key=key, result=ToolResult("sha256:abc built"),
            executor_ref="docker-gw", completed_by="build-service")
        assert receipt.status == "accepted" and receipt.run_state == "queued"
        assert (await worker_b.as_owner("test-owner").status("c"))["run_state"] == "queued"
        runnable = await worker_b.as_system().list_runnable()
        assert [(r.conversation_id, r.reason) for r in runnable] == [("c", "queued")]
        done = await worker_b.as_owner("test-owner").resume("c")
        assert done.status == "completed" and done.content == "the image is built"
        seen = model_b.calls[0]["messages"]
        assert any(m["role"] == "tool" and "sha256:abc built" in m["content"] for m in seen)
        assert len(executor.calls) == 1, "the command must not be dispatched a second time"
        # The tool reply is in the transcript exactly once.
        tool_messages = [m for m in await worker_b.store.read_messages("c") if m.role == "tool"]
        assert len(tool_messages) == 1
        assert await worker_b.as_owner("test-owner").list_pending_tools("c") == []
        assert (await worker_b.as_system().list_runnable()) == []
        names = kinds(await events_of(worker_b, "c"))
        for expected in ("tool.requested", "tool.dispatched", "tool.awaiting_completion",
                         "agent.run.waiting_tool", "tool.result_submitted", "agent.run.queued",
                         "agent.run.resumed", "tool.completed", "agent.run.completed"):
            assert expected in names, expected
        assert names.index("tool.awaiting_completion") < names.index("tool.result_submitted")


async def test_identical_resubmission_is_idempotent_and_applies_once(config):
    executor = PendingExecutor()
    async with make_sdk(config, build_then_answer("ok"), run_command=executor) as sdk:
        key = (await sdk.as_owner("test-owner").run("c", "go")).waiting_on[0]
        first = await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="done",
                                             executor_ref="docker-gw")
        second = await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="done",
                                              executor_ref="docker-gw")
        assert (first.status, second.status) == ("accepted", "duplicate")
        assert (await sdk.as_owner("test-owner").resume("c")).status == "completed"
        # Even after the result was applied, the same delivery stays a harmless duplicate.
        third = await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="done",
                                             executor_ref="docker-gw")
        assert third.status == "duplicate"
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert len(replies) == 1
        names = kinds(await events_of(sdk, "c"))
        assert names.count("tool.result_submitted") == 1 and "tool.result_conflict" not in names


async def test_conflicting_result_is_rejected_audited_and_changes_nothing(config):
    executor = PendingExecutor()
    async with make_sdk(config, build_then_answer("ok"), run_command=executor) as sdk:
        key = (await sdk.as_owner("test-owner").run("c", "go")).waiting_on[0]
        await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="first answer",
                                     executor_ref="docker-gw")
        with pytest.raises(ToolResultConflict):
            await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="second answer",
                                         executor_ref="docker-gw")
        with pytest.raises(ToolResultConflict):  # same text, different error flag
            await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key,
                                         result=ToolResult("first answer", True),
                                         executor_ref="docker-gw")
        conflicts = [e for e in await events_of(sdk, "c") if e.kind == "tool.result_conflict"]
        assert len(conflicts) == 2 and conflicts[0].data["execution_key"] == key
        # Digests only: the audit trail never copies result content.
        assert "second answer" not in str(conflicts[0].data)
        assert (await sdk.as_owner("test-owner").resume("c")).status == "completed"
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert reply.content == "first answer"


async def test_unknown_key_wrong_executor_and_denied_caller_are_refused(config):
    executor = PendingExecutor()
    denied = []

    async def authorize(request):
        denied.append(request)
        return request.completed_by == "trusted"

    hooks = ToolHooks(authorize_completion=authorize)
    async with make_sdk(config, build_then_answer(), run_command=executor,
                        tool_hooks=hooks) as sdk:
        key = (await sdk.as_owner("test-owner").run("c", "go")).waiting_on[0]
        with pytest.raises(UnknownExecution):
            await sdk.as_owner("test-owner").submit_tool_result("c", execution_key="0" * 64, result="x")
        await sdk.as_owner("test-owner").create_conversation("other")
        with pytest.raises(UnknownExecution):  # right key, wrong conversation
            await sdk.as_owner("test-owner").submit_tool_result("other", execution_key=key, result="x")
        with pytest.raises(ToolCompletionRejected):
            await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="x",
                                         completed_by="intruder", executor_ref="docker-gw")
        with pytest.raises(ToolCompletionRejected):  # authorized caller, wrong capability
            await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="x",
                                         completed_by="trusted", executor_ref="not-the-ref")
        with pytest.raises(ToolCompletionRejected):  # job id must match when stated
            await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="x",
                                         completed_by="trusted", executor_ref="docker-gw",
                                         external_job_id="job-999")
        assert (await sdk.as_owner("test-owner").status("c"))["run_state"] == "waiting_tool"
        rejected = [e for e in await events_of(sdk, "c") if e.kind == "tool.result_rejected"]
        assert {e.data["reason"] for e in rejected} == {
            "completion_not_authorized", "executor_ref_mismatch", "job_id_mismatch"}
        ok = await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="fine",
                                          completed_by="trusted", executor_ref="docker-gw",
                                          external_job_id="job-1")
        assert ok.status == "accepted"


async def test_result_that_arrives_before_the_runner_parks_is_applied_in_place(config):
    """The executor can answer between returning ``pending`` and the run being released."""
    executor = PendingExecutor()
    model = build_then_answer("applied immediately")
    holder = {}

    async def on_event(event):
        if event.kind == "tool.awaiting_completion" and "sdk" in holder:
            await holder["sdk"].as_owner("test-owner").submit_tool_result(
                "c", execution_key=event.data["execution_key"], result="instant",
                executor_ref="docker-gw")

    async with make_sdk(config, model, run_command=executor, on_event=on_event) as sdk:
        holder["sdk"] = sdk
        result = await sdk.as_owner("test-owner").run("c", "go")
        assert result.status == "completed" and result.content == "applied immediately"
        assert len(executor.calls) == 1
        names = kinds(await events_of(sdk, "c"))
        assert "agent.run.waiting_tool" not in names, "the runner never needed to be released"


async def test_deadline_makes_the_wait_uncertain_and_resolve_tool_recovers(config):
    executor = PendingExecutor(deadline_seconds=0.05)
    model = ScriptedModel([tool_completion("run_command", {"command": "slow"}, "slow"),
                           Completion("recovered after reconciliation")])
    async with make_sdk(config, model, run_command=executor) as sdk:
        key = (await sdk.as_owner("test-owner").run("c", "go")).waiting_on[0]
        expired = 0
        for _ in range(300):  # wait out the deadline without assuming how fast the host is
            expired = await sdk.as_system().reconcile_pending_tools()
            if expired:
                break
            await asyncio.sleep(0.02)
        assert expired == 1
        assert await sdk.as_system().reconcile_pending_tools() == 0, "an expired wait is reported once"
        status = await sdk.as_owner("test-owner").status("c")
        assert status["run_state"] == "needs_recovery"
        names = kinds(await events_of(sdk, "c"))
        assert "tool.requires_recovery" in names and "agent.run.needs_recovery" in names
        # Not a failure and never a redispatch: the existing recovery contract applies.
        with pytest.raises(RecoveryRequired):
            await sdk.as_owner("test-owner").resume("c")
        late = await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="it did finish",
                                            executor_ref="docker-gw")
        assert late.status == "late_ignored" and "resolve_tool" in (late.detail or "")
        await sdk.as_owner("test-owner").resolve_tool("c", key, ToolResult("it did finish"))
        assert (await sdk.as_owner("test-owner").resume("c")).content == "recovered after reconciliation"
        assert len(executor.calls) == 1


async def test_pending_tool_cannot_be_resolved_through_the_uncertain_path(config):
    """resolve_tool keeps its meaning: it is for uncertain outcomes, not healthy waits."""
    executor = PendingExecutor()
    async with make_sdk(config, build_then_answer(), run_command=executor) as sdk:
        key = (await sdk.as_owner("test-owner").run("c", "go")).waiting_on[0]
        with pytest.raises(Exception, match="Cannot resolve an execution in state 'pending'"):
            await sdk.as_owner("test-owner").resolve_tool("c", key, ToolResult("shortcut"))
        assert (await sdk.as_owner("test-owner").status("c"))["run_state"] == "waiting_tool"


async def test_rejected_dispatch_is_a_certain_failure_the_model_sees(config):
    categories = []

    async def run_command(arguments, context):
        return ToolRejected("image registry is not configured", code="NoRegistry")

    async def on_error(error):
        categories.append((error.category, error.side_effects_possible, error.error_type))

    model = ScriptedModel([tool_completion("run_command", {"command": "push"}, "push"),
                           Completion("could not push")])
    async with make_sdk(config, model, run_command=run_command,
                        tool_hooks=ToolHooks(on_tool_error=on_error)) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "push it")
        assert result.status == "completed"
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert "image registry is not configured" in reply.content
        assert categories == [("dispatch_failed", False, "ToolRejected")]


async def test_parallel_calls_are_ordered_behind_a_waiting_call(config):
    executor = PendingExecutor()
    two_calls = Completion("", "", [
        {"id": "first", "type": "function",
         "function": {"name": "run_command", "arguments": '{"command":"a"}'}},
        {"id": "second", "type": "function",
         "function": {"name": "run_command", "arguments": '{"command":"b"}'}}],
        "tool_calls")
    model = ScriptedModel([two_calls, Completion("both done")])
    async with make_sdk(config, model, run_command=executor) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "go")
        assert result.status == "waiting_tool"
        assert len(executor.calls) == 1, "the second call must not start before the first"
        await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=result.waiting_on[0], result="a done",
                                     executor_ref="docker-gw")
        second = await sdk.as_owner("test-owner").resume("c")
        assert second.status == "waiting_tool" and len(executor.calls) == 2
        await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=second.waiting_on[0], result="b done",
                                     executor_ref="docker-gw")
        done = await sdk.as_owner("test-owner").resume("c")
        assert done.status == "completed"
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert [m.tool_call_id for m in replies] == ["first", "second"]


async def test_late_result_after_cancellation_never_revives_the_run(config):
    executor = PendingExecutor()
    model = ScriptedModel([tool_completion("run_command", {"command": "x"}, "x"),
                           Completion("fresh run answer")])
    async with make_sdk(config, model, run_command=executor) as sdk:
        first = await sdk.as_owner("test-owner").run("c", "go", request_id="one")
        key = first.waiting_on[0]
        cancelled = await sdk.as_owner("test-owner").cancel("c", reason="user abandoned it")
        assert cancelled.state == "cancelled"
        receipt = await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="too late",
                                               executor_ref="docker-gw")
        assert receipt.status == "late_ignored"
        status = await sdk.as_owner("test-owner").status("c")
        assert status["run_state"] is None and status["active_run_id"] is None
        names = kinds(await events_of(sdk, "c"))
        assert "tool.result_late" in names and "agent.run.cancelled" in names
        # The transcript stays valid for a new run: the dangling call was answered.
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert len(replies) == 1 and "cancelled" in replies[0].content.lower()
        assert "rolled" not in replies[0].content or "not undo" in replies[0].content
        again = await sdk.as_owner("test-owner").run("c", "start over", request_id="two")
        assert again.status == "completed" and again.content == "fresh run answer"


async def test_pending_result_object_validation():
    with pytest.raises(ValueError):
        ToolPending("")
    with pytest.raises(ValueError):
        ToolPending("job", deadline_seconds=0)
    with pytest.raises(ValueError):
        ToolPending("job", metadata={"blob": "x" * 5000})
    with pytest.raises(TypeError):
        ToolPending("job", metadata=[1])  # type: ignore[arg-type]


async def test_the_completion_capability_never_appears_in_events(config):
    executor = PendingExecutor(executor_ref="super-secret-capability")
    async with make_sdk(config, build_then_answer(), run_command=executor) as sdk:
        key = (await sdk.as_owner("test-owner").run("c", "go")).waiting_on[0]
        assert "super-secret-capability" not in str([e.data for e in await events_of(sdk, "c")])
        record = (await sdk.as_owner("test-owner").list_pending_tools("c"))[0]
        assert record.executor_ref == "super-secret-capability", "the host API still has it"
        with pytest.raises(ToolCompletionRejected):
            await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="x",
                                         executor_ref="guessed-from-the-event-log")


async def test_an_idempotent_executor_may_be_redispatched_after_its_wait_expires(config):
    executor = PendingExecutor(deadline_seconds=3600)
    model = ScriptedModel([tool_completion("run_command", {"command": "slow"}, "slow"),
                           Completion("second dispatch answered")])
    async with make_sdk(config, model, run_command=executor,
                        idempotent_executors=frozenset({"run_command"})) as sdk:
        first = await sdk.as_owner("test-owner").run("c", "go")
        from sqlalchemy import update

        from continuum_agent import schema as s
        await sdk.store.call(lambda conn: conn.execute(update(s.tool_continuations).where(
            s.tool_continuations.c.conversation_id == "c").values(
                deadline_at=sdk.store._now(conn) - 1)))
        await sdk.as_system().reconcile_pending_tools()
        assert (await sdk.store.control.get_continuation(first.waiting_on[0]))["state"] == "expired"
        # The executor declared replay by key safe, so the SDK may dispatch the same key
        # again; the closed wait is replaced and the run waits on the new job.
        executor.deadline_seconds = None
        again = await sdk.as_owner("test-owner").resume("c")
        assert again.status == "waiting_tool" and again.waiting_on == first.waiting_on
        assert len(executor.calls) == 2
        assert executor.calls[0][1].idempotency_key == executor.calls[1][1].idempotency_key
        pending = (await sdk.as_owner("test-owner").list_pending_tools("c"))[0]
        assert pending.external_job_id == "job-2" and pending.state == "waiting"
        await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=again.waiting_on[0], result="ok",
                                     executor_ref="docker-gw")
        assert (await sdk.as_owner("test-owner").resume("c")).content == "second dispatch answered"
