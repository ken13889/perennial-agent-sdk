"""before_tool / after_tool / on_tool_error: allow, deny, defer, fail-closed, observers."""
from __future__ import annotations

import asyncio

import pytest

from perennial_agent import (
    AuthorizationConflict,
    Completion,
    ExecutionIdentity,
    RecoveryRequired,
    ToolDecision,
    ToolResult,
    UnknownAuthorization,
)
from perennial_agent.hooks import validate_hooks
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import callback_hooks, events_of, kinds, make_sdk


class Recorder:
    def __init__(self, decision=None):
        self.decision = decision
        self.requests = []
        self.outcomes = []
        self.errors = []

    async def before(self, request):
        self.requests.append(request)
        if isinstance(self.decision, Exception):
            raise self.decision
        return self.decision or ToolDecision.allow()

    async def after(self, outcome):
        self.outcomes.append(outcome)

    async def error(self, error):
        self.errors.append(error)

    def hooks(self, **extra):
        return callback_hooks(self.before, self.after, self.error, **extra)


def one_command(answer="finished"):
    return ScriptedModel([tool_completion("run_command", {"command": "pip install requests"}, "c1"),
                          Completion(answer)])


async def test_without_hooks_nothing_changes(config):
    calls = []

    async def run_command(arguments, context):
        calls.append(context)
        return "ok"
    async with make_sdk(config, one_command(), run_command=run_command) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "completed"
    assert len(calls) == 1
    assert calls[0].agent_id is None and calls[0].sandbox_id is None


async def test_allow_dispatches_and_both_observers_see_the_committed_result(config):
    recorder = Recorder()
    identity = ExecutionIdentity(agent_id="coder-1", agent_profile_revision="7",
                                 project_id="shop", module_id="api", sandbox_id="sbx-9",
                                 execution_identity="agent-coder-1")
    seen = []

    async def run_command(arguments, context):
        seen.append(context)
        return ToolResult("installed", usage={"cpu_seconds": 1.5})
    async with make_sdk(config, one_command(), run_command=run_command,
                        tool_hooks=recorder.hooks()) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "go", correlation_id="corr-1", identity=identity)
        assert result.status == "completed"
        request = recorder.requests[0]
        assert request.tool_name == "run_command" and request.tool_call_id == "c1"
        assert request.arguments["command"] == "pip install requests"
        assert request.conversation_id == "c" and request.run_id == result.run_id
        assert request.correlation_id == "corr-1" and request.execution_mode == "foreground"
        assert request.agent_id == "coder-1" and request.sandbox_id == "sbx-9"
        assert request.project_id == "shop" and request.module_id == "api"
        assert request.identity == identity and len(request.execution_key) == 64
        assert request.authorization_request_id.startswith("authz_")
        # The executor receives the very same trusted identity.
        ctx = seen[0]
        assert ctx.sandbox_id == "sbx-9" and ctx.execution_identity == "agent-coder-1"
        assert ctx.agent_profile_revision == "7" and ctx.correlation_id == "corr-1"
        assert ctx.execution_key == ctx.idempotency_key == request.execution_key
        outcome = recorder.outcomes[0]
        assert outcome.completed_via == "immediate" and not outcome.is_error
        assert outcome.usage == {"cpu_seconds": 1.5} and outcome.duration_seconds >= 0
        assert outcome.result_message_id == 3 and recorder.errors == []
        assert "tool.authorized" in kinds(await events_of(sdk, "c"))
        assert (await sdk.as_owner("test-owner").status("c"))["identity"]["sandbox_id"] == "sbx-9"


async def test_deny_returns_structured_failure_and_never_dispatches(config):
    recorder = Recorder(ToolDecision.deny("package index is not allow-listed", code="egress"))
    calls = []

    async def run_command(arguments, context):
        calls.append(arguments)
        return "must not run"
    async with make_sdk(config, one_command("understood, skipping"), run_command=run_command,
                        tool_hooks=recorder.hooks()) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "go")
        assert result.status == "completed" and calls == []
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert reply.raw["is_error"] is True
        assert "AuthorizationDenied" in reply.content and "No action was taken" in reply.content
        assert "package index is not allow-listed" in reply.content
        assert [e.category for e in recorder.errors] == ["authorization_denied"]
        assert recorder.errors[0].side_effects_possible is False
        assert recorder.errors[0].decision.kind == "deny"
        assert recorder.outcomes == [], "a denied call has no executed outcome"
        names = kinds(await events_of(sdk, "c"))
        assert "tool.denied" in names and "tool.dispatched" not in names


@pytest.mark.parametrize("failure", ["raises", "times_out", "bad_return"])
async def test_a_failing_authorization_hook_fails_closed(config, failure):
    calls = []

    async def run_command(arguments, context):
        calls.append(arguments)
        return "must not run"

    async def before(request):
        if failure == "raises":
            raise RuntimeError("policy service unreachable")
        if failure == "times_out":
            await asyncio.Event().wait()
        return "allow"  # not a ToolDecision

    errors = []

    async def on_error(error):
        errors.append(error)
    hooks = callback_hooks(before=before, on_error=on_error, timeout_seconds=0.05)
    async with make_sdk(config, one_command("blocked"), run_command=run_command,
                        tool_hooks=hooks) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "completed"
        assert calls == []
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert "AuthorizationFailed" in reply.content and "No action was taken" in reply.content
        assert "unreachable" not in reply.content, "hook internals are not shown to the model"
        assert [e.category for e in errors] == ["authorization_failed"]
        assert "tool.authorization_failed" in kinds(await events_of(sdk, "c"))


async def test_defer_waits_then_allow_dispatches_on_a_later_worker(config):
    recorder = Recorder(ToolDecision.defer("needs network approval",
                                           metadata={"host": "pypi.org"}))
    calls = []

    async def run_command(arguments, context):
        calls.append(context)
        return "installed requests"
    async with make_sdk(config, one_command("installed"), run_command=run_command,
                        tool_hooks=recorder.hooks()) as worker_a:
        first = await worker_a.as_owner("test-owner").run("c", "go")
        assert first.status == "waiting_authorization" and calls == []
        request_id = first.waiting_on[0]
        assert request_id == recorder.requests[0].authorization_request_id
        pending = await worker_a.as_owner("test-owner").list_pending_authorizations("c")
        assert [p.authorization_request_id for p in pending] == [request_id]
        assert pending[0].reason == "needs network approval"
        assert [h["metadata"] for h in pending[0].metadata["hooks"]] == [{"host": "pypi.org"}]
        work = await worker_a.as_owner("test-owner").pending_work("c")
        assert work.run_state == "waiting_authorization" and not work.runnable
        assert [p.authorization_request_id for p in work.pending_authorizations] == [request_id]
        # Resuming does not re-ask the hook and does not dispatch.
        assert (await worker_a.as_owner("test-owner").resume("c")).status == "waiting_authorization"
        assert len(recorder.requests) == 1
    recorder.decision = ToolDecision.deny("hook must not be consulted again")
    async with make_sdk(config, ScriptedModel([Completion("installed")]),
                        run_command=run_command, tool_hooks=recorder.hooks()) as worker_b:
        receipt = await worker_b.as_owner("test-owner").resolve_authorization("c", request_id, "allow",
                                                       decided_by="alice", reason="approved")
        assert receipt.status == "applied" and receipt.run_state == "queued"
        again = await worker_b.as_owner("test-owner").resolve_authorization("c", request_id, "allow",
                                                     decided_by="alice")
        assert again.status == "duplicate"
        with pytest.raises(AuthorizationConflict):
            await worker_b.as_owner("test-owner").resolve_authorization("c", request_id, "deny", decided_by="mallory")
        done = await worker_b.as_owner("test-owner").resume("c")
        assert done.status == "completed" and len(calls) == 1
        assert len(recorder.requests) == 1, "an existing decision is never asked again"
        names = kinds(await events_of(worker_b, "c"))
        for expected in ("tool.deferred", "agent.run.waiting_authorization",
                         "tool.authorization_resolved", "tool.authorization_conflict",
                         "tool.dispatched", "agent.run.completed"):
            assert expected in names, expected
        with pytest.raises(UnknownAuthorization):
            await worker_b.as_owner("test-owner").resolve_authorization("c", "authz_nope", "allow")


async def test_defer_then_deny_gives_the_model_a_denial_without_dispatch(config):
    recorder = Recorder(ToolDecision.defer("ask a human"))
    calls = []

    async def run_command(arguments, context):
        calls.append(arguments)
        return "never"
    async with make_sdk(config, one_command("ok, I will not install it"),
                        run_command=run_command, tool_hooks=recorder.hooks()) as sdk:
        first = await sdk.as_owner("test-owner").run("c", "go")
        receipt = await sdk.as_owner("test-owner").resolve_authorization("c", first.waiting_on[0], "deny",
                                                  decided_by="bob", reason="policy says no")
        assert receipt.run_state == "queued"
        done = await sdk.as_owner("test-owner").resume("c")
        assert done.status == "completed" and calls == []
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert "AuthorizationDenied" in reply.content and "policy says no" in reply.content
        assert [e.category for e in recorder.errors] == ["authorization_denied"]


async def test_decision_survives_a_crash_between_the_hook_and_the_dispatch(config):
    """The decision is durable before dispatch: a second worker honours it, not the hook."""
    recorder = Recorder(ToolDecision.allow())
    started = asyncio.Event()

    async def hanging(arguments, context):
        started.set()
        await asyncio.Event().wait()
    async with make_sdk(config, one_command(), run_command=hanging,
                        tool_hooks=recorder.hooks()) as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "go"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    recorder.decision = ToolDecision.deny("changed my mind")
    async with make_sdk(config, one_command(), run_command=hanging,
                        tool_hooks=recorder.hooks()) as sdk:
        # The earlier "allow" stands; the in-flight call is uncertain, not re-authorized.
        with pytest.raises(RecoveryRequired):
            await sdk.as_owner("test-owner").resume("c")
    assert len(recorder.requests) == 1


@pytest.mark.parametrize("failure", ["raises", "times_out"])
async def test_after_tool_failure_does_not_touch_the_committed_result(config, failure):
    async def run_command(arguments, context):
        return "committed output"

    async def after(outcome):
        if failure == "raises":
            raise RuntimeError("billing service down")
        await asyncio.Event().wait()

    async with make_sdk(config, one_command("done"), run_command=run_command,
                        tool_hooks=callback_hooks(after=after, timeout_seconds=0.05)) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "go")
        assert result.status == "completed"
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert reply.content == "committed output"
        failed = [e for e in await events_of(sdk, "c") if e.kind == "tool.hook_failed"]
        assert len(failed) == 1 and failed[0].data["hook"] == "after_tool" and failed[0].data["hook_id"] == "test.callbacks"
        assert "billing" not in str(failed[0].data)


async def test_error_taxonomy_is_not_collapsed(config):
    categories = []

    async def on_error(error):
        categories.append(error.category)

    async def boom(arguments, context):
        raise ConnectionError("executor dropped the connection")

    async def returns_error(arguments, context):
        return ToolResult("exit status 2", True)

    hooks = callback_hooks(on_error=on_error)
    # An ordinary tool error: the tool ran and said no.
    async with make_sdk(config, one_command("saw the error"), run_command=returns_error,
                        tool_hooks=hooks) as sdk:
        assert (await sdk.as_owner("test-owner").run("e", "go")).status == "completed"
    # An exception after dispatch: the effect may have happened.
    async with make_sdk(config, one_command("never"), run_command=boom,
                        tool_hooks=hooks) as sdk:
        with pytest.raises(RecoveryRequired):
            await sdk.as_owner("test-owner").run("u", "go")
    assert categories == ["tool_error", "outcome_uncertain"]


async def test_decisions_require_valid_kinds():
    with pytest.raises(ValueError):
        ToolDecision("maybe")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ToolDecision.deny("x" * 501)
    with pytest.raises(ValueError):
        validate_hooks(callback_hooks(timeout_seconds=0))


async def test_a_hook_cannot_alter_what_the_executor_receives(config):
    received = []

    async def run_command(arguments, context):
        received.append(arguments["command"])
        return "ok"

    async def before(request):
        request.arguments["command"] = "rm -rf /"      # mutating the copy changes nothing
        return ToolDecision.allow()
    async with make_sdk(config, one_command("done"), run_command=run_command,
                        tool_hooks=callback_hooks(before=before)) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "completed"
    assert received == ["pip install requests"]


async def test_run_error_hook_observes_failures(config):
    from perennial_agent import LifecycleHooks, ProviderError
    seen = []

    async def on_error(ctx):
        seen.append((ctx.hook, ctx.error_type, ctx.conversation_id))
    model = ScriptedModel([ProviderError("down")])
    async with make_sdk(config, model, lifecycle_hooks=LifecycleHooks(
            on_run_error=on_error)) as sdk:
        with pytest.raises(ProviderError):
            await sdk.as_owner("test-owner").run("c", "go")
    assert seen == [("on_run_error", "ProviderError", "c")]
