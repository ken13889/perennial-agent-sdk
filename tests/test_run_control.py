"""Cooperative suspension, cancellation, queued runs, and the run state machine."""
from __future__ import annotations

import asyncio

import pytest

from perennial_agent import (
    RUN_STATES,
    RUN_TRANSITIONS,
    TERMINAL_RUN_STATES,
    Completion,
    JobCancelled,
    LifecycleHookRejected,
    LifecycleHooks,
    ProviderError,
    RunStateError,
    ToolResult,
)
from perennial_agent.lifecycle import check_transition
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import (
    PendingExecutor,
    build_then_answer,
    callback_hooks,
    events_of,
    kinds,
    make_sdk,
)


async def test_enqueue_is_durable_runnable_and_started_by_any_worker(config):
    async with make_sdk(config, ScriptedModel([])) as accepting:
        queued = await accepting.as_owner("test-owner").enqueue("c", "do the thing", request_id="r1",
                                         correlation_id="corr-q")
        assert queued.status == "queued" and queued.content == ""
        assert (await accepting.as_owner("test-owner").enqueue("c", "do the thing", request_id="r1")).run_id == queued.run_id
        runnable = await accepting.as_system().list_runnable()
        assert [(r.conversation_id, r.run_id, r.reason) for r in runnable] == [
            ("c", queued.run_id, "queued")]
        work = await accepting.as_owner("test-owner").pending_work("c")
        assert work.runnable and work.run_state == "queued" and work.has_pending_work
    async with make_sdk(config, ScriptedModel([Completion("finished")])) as worker:
        result = await worker.as_owner("test-owner").resume("c")
        assert result.status == "completed" and result.content == "finished"
        events = await events_of(worker, "c")
        names = kinds(events)
        assert names.index("agent.run.queued") < names.index("agent.run.started")
        assert "agent.run.resumed" not in names
        assert {e.correlation_id for e in events if e.run_id} == {"corr-q"}
        assert await worker.as_system().list_runnable() == []


async def test_suspend_waits_for_the_model_response_then_resume_continues(config):
    holder = {}
    executed = []

    async def run_command(arguments, context):
        executed.append(arguments)
        return "ran"

    async def answer(messages):
        receipt = await holder["sdk"].as_owner("test-owner").suspend("c", reason="drain node")
        holder["receipt"] = receipt
        return tool_completion("run_command", {"command": "ls"}, "l1")

    model = ScriptedModel([answer, Completion("all done")])
    async with make_sdk(config, model, run_command=run_command) as sdk:
        holder["sdk"] = sdk
        result = await sdk.as_owner("test-owner").run("c", "go")
        # The in-flight response was not discarded; the tool it requested was not started.
        assert holder["receipt"].state == "requested"
        assert result.status == "suspended" and result.reason == "drain node"
        assert executed == [] and len(model.calls) == 1
        messages = await sdk.store.read_messages("c")
        assert messages[-1].role == "assistant" and messages[-1].tool_calls
        status = await sdk.as_owner("test-owner").status("c")
        assert status["run_state"] == "suspended" and not status["runner_live"]
        assert await sdk.as_system().list_runnable() == []
        again = await sdk.as_owner("test-owner").suspend("c")
        assert again.state == "suspended"
        done = await sdk.as_owner("test-owner").resume("c")
        assert done.status == "completed" and done.content == "all done"
        assert executed == [{"command": "ls", "cwd": None, "timeout_seconds": 120}]
        assert len(model.calls) == 2, "the committed model response was not regenerated"
        names = kinds(await events_of(sdk, "c"))
        for expected in ("agent.run.suspend_requested", "agent.run.suspended",
                         "agent.run.resumed", "agent.run.completed"):
            assert expected in names, expected
        control = await sdk.store.control.run_control(done.run_id)
        assert control["suspend_requested_at"] is None, "resume consumes the request"


async def test_suspend_during_a_tool_lets_it_finish_first(config):
    holder = {}

    async def run_command(arguments, context):
        await holder["sdk"].as_owner("test-owner").suspend("c")
        return "side effect committed"

    model = ScriptedModel([tool_completion("run_command", {"command": "x"}, "x"),
                           Completion("after resume")])
    async with make_sdk(config, model, run_command=run_command) as sdk:
        holder["sdk"] = sdk
        result = await sdk.as_owner("test-owner").run("c", "go")
        assert result.status == "suspended"
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert reply.content == "side effect committed", "an in-flight tool is never discarded"
        assert len(model.calls) == 1
        assert (await sdk.as_owner("test-owner").resume("c")).content == "after resume"


async def test_suspend_a_waiting_run_keeps_the_wait_and_resume_returns_to_it(config):
    executor = PendingExecutor()
    model = build_then_answer("finished after wait")
    async with make_sdk(config, model, run_command=executor) as sdk:
        waiting = await sdk.as_owner("test-owner").run("c", "go")
        key = waiting.waiting_on[0]
        assert (await sdk.as_owner("test-owner").suspend("c", reason="maintenance")).state == "suspended"
        # The external result still lands while suspended; it must not resume the run.
        receipt = await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="built",
                                               executor_ref="docker-gw")
        assert receipt.status == "accepted" and receipt.run_state == "suspended"
        assert await sdk.as_system().list_runnable() == []
        done = await sdk.as_owner("test-owner").resume("c")
        assert done.status == "completed" and done.content == "finished after wait"
        assert len(executor.calls) == 1


async def test_resuming_a_suspended_run_whose_tool_is_still_pending_waits_again(config):
    executor = PendingExecutor()
    async with make_sdk(config, build_then_answer(), run_command=executor) as sdk:
        key = (await sdk.as_owner("test-owner").run("c", "go")).waiting_on[0]
        await sdk.as_owner("test-owner").suspend("c")
        back = await sdk.as_owner("test-owner").resume("c")
        assert back.status == "waiting_tool" and back.waiting_on == (key,)
        assert len(executor.calls) == 1 and len(sdk.model.calls) == 1  # type: ignore[attr-defined]


async def test_crash_during_suspension_leaves_a_resumable_run(config):
    """The suspension commit fails; nothing is lost and the next resume continues."""
    holder = {}
    executed = []

    async def run_command(arguments, context):
        executed.append(arguments)
        return "ran"

    async def answer(messages):
        await holder["sdk"].as_owner("test-owner").suspend("c")
        return tool_completion("run_command", {"command": "ls"}, "l1")

    model = ScriptedModel([answer, Completion("completed anyway")])
    async with make_sdk(config, model, run_command=run_command) as sdk:
        holder["sdk"] = sdk
        original = sdk.store.set_run_status

        async def failing(lease, run_id, status, **kwargs):
            if status == "suspended":
                raise ConnectionError("database went away mid-suspend")
            return await original(lease, run_id, status, **kwargs)
        sdk.store.set_run_status = failing  # type: ignore[method-assign]
        with pytest.raises(ConnectionError):
            await sdk.as_owner("test-owner").run("c", "go")
        sdk.store.set_run_status = original  # type: ignore[method-assign]
        assert (await sdk.as_owner("test-owner").status("c"))["run_state"] == "failed"
        assert executed == [], "no tool ran, none was lost"
        result = await sdk.as_owner("test-owner").resume("c")
        assert result.status == "completed" and len(executed) == 1
        assert len(model.calls) == 2


async def test_crash_during_resume_does_not_repeat_committed_work(config):
    executed = []

    async def run_command(arguments, context):
        executed.append(arguments)
        return "ran once"

    model = ScriptedModel([tool_completion("run_command", {"command": "ls"}, "l1"),
                           ProviderError("model endpoint down"), Completion("recovered")])
    async with make_sdk(config, model, run_command=run_command) as sdk:
        with pytest.raises(ProviderError):
            await sdk.as_owner("test-owner").run("c", "go")
        assert (await sdk.as_owner("test-owner").status("c"))["run_state"] == "failed"
        done = await sdk.as_owner("test-owner").resume("c")
        assert done.status == "completed" and len(executed) == 1
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert len(replies) == 1
        names = kinds(await events_of(sdk, "c"))
        assert "agent.run.failed" in names and "model.generation.failed" in names


async def test_cancel_with_no_run_and_after_completion(config):
    async with make_sdk(config, ScriptedModel([Completion("done")])) as sdk:
        await sdk.as_owner("test-owner").create_conversation("c")
        assert (await sdk.as_owner("test-owner").cancel("c")).state == "no_active_run"
        assert (await sdk.as_owner("test-owner").suspend("c")).state == "no_active_run"
        await sdk.as_owner("test-owner").run("c", "go")
        assert (await sdk.as_owner("test-owner").cancel("c")).state == "no_active_run"


async def test_cancel_a_live_run_requests_acknowledges_then_terminates(config):
    started = asyncio.Event()
    holder = {}

    async def run_command(arguments, context, controller):
        started.set()
        for _ in range(500):
            controller.raise_if_cancelled()
            await asyncio.sleep(0.01)
        return "should have been cancelled"

    model = ScriptedModel([tool_completion("run_command", {"command": "long"}, "l")])
    async with make_sdk(config, model, run_command=run_command) as sdk:
        holder["sdk"] = sdk
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "go"))
        await started.wait()
        receipt = await sdk.as_owner("test-owner").cancel("c", reason="user pressed stop")
        assert receipt.state in {"requested", "acknowledged"}
        result = await asyncio.wait_for(task, 10)
        assert result.status == "cancelled" and result.reason == "user pressed stop"
        status = await sdk.as_owner("test-owner").status("c")
        assert status["run_state"] is None and status["active_run_id"] is None
        events = await events_of(sdk, "c")
        names = kinds(events)
        order = [names.index(n) for n in ("agent.run.cancel_requested",
                                          "agent.run.cancel_acknowledged", "agent.run.cancelled")]
        assert order == sorted(order)
        note = next(e for e in events if e.kind == "agent.run.cancelled").data["note"]
        assert "not rolled back" in note
        assert len(model.calls) == 1, "no further work is scheduled after cancellation"
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert len(replies) == 1


async def test_cancel_an_unattended_run_finishes_all_three_stages(config):
    holder = {}

    async def answer(messages):
        await holder["sdk"].as_owner("test-owner").suspend("c")
        return tool_completion("run_command", {"command": "x"}, "x")
    model = ScriptedModel([answer])
    async with make_sdk(config, model, run_command=lambda a, c: "unused") as sdk:
        holder["sdk"] = sdk
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "suspended"
        cancelled = await sdk.as_owner("test-owner").cancel("c", reason="obsolete")
        assert cancelled.state == "cancelled"
        assert (await sdk.as_owner("test-owner").cancel("c")).state == "no_active_run"
        replies = [m for m in await sdk.store.read_messages("c") if m.role == "tool"]
        assert len(replies) == 1, "the unanswered tool call was closed, keeping history valid"


async def test_cancel_request_survives_a_dead_runner_and_resume_finishes_it(config):
    async def hang(arguments, context):
        await asyncio.Event().wait()
    model = ScriptedModel([tool_completion("run_command", {"command": "x"}, "x")])
    started = asyncio.Event()

    async def run_command(arguments, context):
        started.set()
        await hang(arguments, context)

    async with make_sdk(config, model, run_command=run_command) as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "go"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        run_id = (await sdk.as_owner("test-owner").status("c"))["active_run_id"]
        # A cancel request was recorded, but the process that would act on it died.
        await sdk.store.control.request_control(run_id, "cancel", "operator")
        work = await sdk.as_owner("test-owner").pending_work("c")
        assert work.cancel_requested and work.runnable and work.reason == "cancel_pending"
        result = await sdk.as_owner("test-owner").resume("c")
        assert result.status == "cancelled"
        assert (await sdk.as_owner("test-owner").status("c"))["run_state"] is None


async def test_cancel_a_waiting_authorization_run(config):
    from perennial_agent import ToolDecision

    async def defer(request):
        return ToolDecision.defer("approval needed")
    model = ScriptedModel([tool_completion("run_command", {"command": "x"}, "x")])
    async with make_sdk(config, model, run_command=lambda a, c: "unused",
                        tool_hooks=callback_hooks(before=defer)) as sdk:
        waiting = await sdk.as_owner("test-owner").run("c", "go")
        assert waiting.status == "waiting_authorization"
        assert (await sdk.as_owner("test-owner").cancel("c")).state == "cancelled"
        from perennial_agent import AuthorizationReceipt  # noqa: F401
        late = await sdk.as_owner("test-owner").resolve_authorization("c", waiting.waiting_on[0], "allow")
        assert late.status == "late_ignored"
        assert (await sdk.as_owner("test-owner").status("c"))["run_state"] is None


async def test_lifecycle_hooks_gate_and_observe(config):
    seen = []

    def hook(name):
        async def inner(ctx):
            seen.append((name, ctx.state, ctx.result.status if ctx.result else None))
        return inner

    refuse = {"on": False}

    async def before_run(ctx):
        seen.append(("before_run", ctx.state, None))
        if refuse["on"]:
            raise RuntimeError("quota exhausted")

    hooks = LifecycleHooks(before_run=before_run, after_run=hook("after_run"),
                           before_resume=hook("before_resume"), after_resume=hook("after_resume"),
                           before_suspend=hook("before_suspend"),
                           after_suspend=hook("after_suspend"))
    executor = PendingExecutor()
    async with make_sdk(config, build_then_answer(), run_command=executor,
                        lifecycle_hooks=hooks) as sdk:
        first = await sdk.as_owner("test-owner").run("c", "go")
        assert first.status == "waiting_tool"
        await sdk.as_owner("test-owner").suspend("c")
        await sdk.as_owner("test-owner").resume("c")
        names = [n for n, *_ in seen]
        assert names[0] == "before_run" and "after_run" in names
        assert {"before_suspend", "after_suspend", "before_resume", "after_resume"} <= set(names)
        refuse["on"] = True
        with pytest.raises(LifecycleHookRejected):
            await sdk.as_owner("test-owner").run("other", "refused", request_id="x")
        # A refused run left no trace: not even the conversation exists.
        with pytest.raises(KeyError):
            await sdk.as_owner("test-owner").status("other")


async def test_state_machine_is_total_and_terminal_states_are_final():
    assert set(RUN_TRANSITIONS) == set(RUN_STATES)
    for terminal in TERMINAL_RUN_STATES:
        assert RUN_TRANSITIONS[terminal] == frozenset()
        for target in RUN_STATES:
            if target != terminal:
                with pytest.raises(RunStateError):
                    check_transition(terminal, target)
    for state in RUN_STATES:
        check_transition(state, state)
        if state not in TERMINAL_RUN_STATES:
            assert "cancelled" in RUN_TRANSITIONS[state], f"{state} must be cancellable"
    with pytest.raises(RunStateError):
        check_transition("waiting_tool", "completed")
    with pytest.raises(RunStateError):
        check_transition("suspended", "completed")


async def test_every_recorded_transition_obeys_the_state_machine(config):
    """Replay the event log of a busy conversation and check each run-state change."""
    executor = PendingExecutor()
    holder = {}

    async def answer(messages):
        await holder["sdk"].as_owner("test-owner").suspend("c")
        return tool_completion("run_command", {"command": "a"}, "a")
    model = ScriptedModel([answer, Completion("end")])
    async with make_sdk(config, model, run_command=executor) as sdk:
        holder["sdk"] = sdk
        await sdk.as_owner("test-owner").run("c", "go")
        await sdk.as_owner("test-owner").resume("c")
        run = await sdk.as_owner("test-owner").pending_work("c")
        await sdk.as_owner("test-owner").submit_tool_result("c", execution_key=run.waiting_tools[0].execution_key,
                                     result="x", executor_ref="docker-gw")
        await sdk.as_owner("test-owner").resume("c")
        state_of = {"agent.run.queued": "queued", "agent.run.started": "running",
                    "agent.run.resumed": "running", "agent.run.suspended": "suspended",
                    "agent.run.waiting_tool": "waiting_tool", "agent.run.completed": "completed",
                    "agent.run.waiting_authorization": "waiting_authorization",
                    "agent.run.paused": "paused", "agent.run.failed": "failed",
                    "agent.run.needs_recovery": "needs_recovery",
                    "agent.run.cancelled": "cancelled"}
        current = None
        for event in await events_of(sdk, "c"):
            target = state_of.get(event.kind)
            if target is None:
                continue
            if current is not None:
                check_transition(current, target)
            current = target
        assert current == "completed"


def test_tool_cancelled_exception_is_exported():
    assert issubclass(JobCancelled, Exception) and ToolResult("x").usage == {}


async def test_a_decision_arriving_while_suspended_does_not_wake_the_run(config):
    from perennial_agent import ToolDecision

    async def defer(request):
        return ToolDecision.defer("approval needed")
    calls = []

    async def run_command(arguments, context):
        calls.append(arguments)
        return "done"
    model = ScriptedModel([tool_completion("run_command", {"command": "x"}, "x"),
                           Completion("finished")])
    async with make_sdk(config, model, run_command=run_command,
                        tool_hooks=callback_hooks(before=defer)) as sdk:
        waiting = await sdk.as_owner("test-owner").run("c", "go")
        assert (await sdk.as_owner("test-owner").suspend("c")).state == "suspended"
        receipt = await sdk.as_owner("test-owner").resolve_authorization("c", waiting.waiting_on[0], "allow",
                                                  decided_by="alice")
        assert receipt.status == "applied" and receipt.run_state == "suspended"
        assert calls == [] and await sdk.as_system().list_runnable() == []
        assert (await sdk.as_owner("test-owner").resume("c")).status == "completed" and len(calls) == 1
