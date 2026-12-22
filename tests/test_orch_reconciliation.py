"""Lost wake-ups, independent scheduler processes, and trust boundaries.

An orchestration platform will crash between "the result arrived" and "the agent was
scheduled". Nothing may depend on a transient notification: the durable state alone must
tell a restarted scheduler what to continue.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "examples" / "orchestration"))
from common import make_config  # noqa: E402

from perennial_agent import (  # noqa: E402
    Completion,
    ExecutionIdentity,
    ExternalSignal,
    PendingRun,
    ToolDecision,
    UnknownAuthorization,
)
from tests.helpers import ScriptedModel, tool_completion  # noqa: E402
from tests.orch import PendingExecutor, build_then_answer, callback_hooks, events_of, make_sdk  # noqa: E402

SCHEDULER = Path(__file__).with_name("orch_scheduler.py")


@pytest.fixture
def shared(tmp_path):
    """One configuration every worker process (and the test) shares."""
    return make_config(tmp_path)


def reasons(items) -> dict[str, str]:
    return {item.conversation_id: item.reason for item in items}


# ---- lost wake-ups --------------------------------------------------------------------- #

async def test_a_result_that_arrived_before_a_scheduler_crash_is_still_discoverable(shared):
    executor = PendingExecutor()
    async with make_sdk(shared, build_then_answer("deployed"), run_command=executor) as first:
        key = (await first.as_owner("test-owner").run("c", "deploy")).waiting_on[0]
        assert await first.as_system().list_runnable() == [], "a waiting run is not runnable"
        await first.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="ok",
                                       executor_ref="docker-gw")
        # ...the platform crashes here, before anyone schedules the agent...

    async with make_sdk(shared, ScriptedModel([Completion("deployed")]), run_command=executor) as restarted:
        found = await restarted.as_system().list_runnable()           # periodic reconciliation
        assert reasons(found) == {"c": "queued"}
        assert (await restarted.as_system().list_runnable()) == found, "listing is read-only and repeatable"
        result = await restarted.as_owner("test-owner").resume("c")
        assert result.status == "completed" and len(executor.calls) == 1
        assert await restarted.as_system().list_runnable() == [], "nothing left to continue"


async def test_a_decision_made_before_a_scheduler_crash_is_still_discoverable(shared):
    hooks = callback_hooks(before=lambda request: _defer())
    ran = []

    async def run_command(arguments, context):
        ran.append(1)
        return "installed"

    async def _unused():  # pragma: no cover
        return None

    model = ScriptedModel([tool_completion("run_command", {"command": "pip install x"}, "c1"),
                           Completion("done")])
    async with make_sdk(shared, model, run_command=run_command, tool_hooks=hooks) as first:
        waiting = await first.as_owner("test-owner").run("c", "go")
        assert waiting.status == "waiting_authorization" and await first.as_system().list_runnable() == []
        await first.as_owner("test-owner").resolve_authorization("c", waiting.waiting_on[0], "allow", decided_by="alice")
    async with make_sdk(shared, model, run_command=run_command) as restarted:
        assert reasons(await restarted.as_system().list_runnable()) == {"c": "queued"}
        assert (await restarted.as_owner("test-owner").resume("c")).status == "completed" and ran == [1]


async def _defer():
    return ToolDecision.defer("needs approval")


async def test_a_signal_that_arrived_while_nobody_was_scheduling_is_still_discoverable(shared):
    async with make_sdk(shared, ScriptedModel([])) as first:
        await first.as_owner("test-owner").create_conversation("c")
        await first.as_owner("test-owner").submit_signal("c", ExternalSignal(
            event_id="e1", event_type="git.commit.created", source="forgejo"))
    async with make_sdk(shared, ScriptedModel([Completion("saw it")])) as restarted:
        assert reasons(await restarted.as_system().list_runnable()) == {"c": "signals_pending"}
        assert (await restarted.as_owner("test-owner").run("c", "Handle the new events.")).status == "completed"
        assert await restarted.as_system().list_runnable() == []


# ---- independent scheduler processes --------------------------------------------------- #

async def test_two_independent_scheduler_processes_continue_a_run_exactly_once(tmp_path, shared):
    executor = PendingExecutor()
    async with make_sdk(shared, build_then_answer(), run_command=executor) as platform:
        key = (await platform.as_owner("test-owner").run("c", "deploy")).waiting_on[0]
        await platform.as_owner("test-owner").submit_tool_result("c", execution_key=key, result="deployed v2",
                                          executor_ref="docker-gw")
    assert len(executor.calls) == 1

    processes = [await asyncio.create_subprocess_exec(
        sys.executable, str(SCHEDULER), str(tmp_path), name, "4",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE) for name in ("s1", "s2")]
    reports = []
    for process in processes:
        out, err = await asyncio.wait_for(process.communicate(), 60)
        assert process.returncode == 0, err.decode()
        reports.append(json.loads(out.decode().strip().splitlines()[-1]))

    completed = [o for report in reports for o in report["outcomes"]
                 if o.get("status") == "completed"]
    assert len(completed) >= 1
    model_calls = (tmp_path / "model-calls").read_text().split()
    assert len(model_calls) == 1, f"the model was asked {len(model_calls)} times: {model_calls}"
    assert not (tmp_path / "executor-calls").exists(), "the tool was never dispatched again"

    async with make_sdk(shared, ScriptedModel([]), operator_only=True) as check:
        status = await check.as_owner("test-owner").status("c")
        assert status["active_run_id"] is None and status["run_state"] is None
        names = [e.kind for e in await events_of(check, "c")]
        assert names.count("agent.run.completed") == 1
        replies = [m.content for m in await check.store.read_messages("c") if m.role == "tool"]
        assert replies == ["deployed v2"], "the tool result was applied exactly once"
        assert await check.as_system().list_runnable() == []


# ---- trust boundaries ------------------------------------------------------------------ #

async def test_an_authorization_decision_cannot_be_made_through_another_conversation(shared):
    hooks = callback_hooks(before=lambda request: _defer())

    async def run_command(arguments, context):
        raise AssertionError("must not dispatch")

    model = ScriptedModel([tool_completion("run_command", {"command": "x"}, "c1")])
    async with make_sdk(shared, model, run_command=run_command, tool_hooks=hooks) as sdk:
        request_id = (await sdk.as_owner("test-owner").run("victim", "go")).waiting_on[0]
        await sdk.as_owner("test-owner").create_conversation("attacker")
        with pytest.raises(UnknownAuthorization):
            await sdk.as_owner("test-owner").resolve_authorization("attacker", request_id, "allow", decided_by="mallory")
        assert (await sdk.as_owner("test-owner").status("victim"))["run_state"] == "waiting_authorization"
        assert [p.authorization_request_id for p in await sdk.as_owner("test-owner").list_pending_authorizations(
            "victim")] == [request_id]
        assert await sdk.as_owner("test-owner").list_pending_authorizations("attacker") == []


async def test_identity_is_fixed_by_the_application_not_by_the_model_or_a_later_caller(shared):
    trusted = ExecutionIdentity(agent_id="coder-1", sandbox_id="sbx-1")
    seen = []

    async def run_command(arguments, context):
        seen.append(context.identity)
        return "ok"

    # The model tries to impersonate: its own arguments claim a different agent and sandbox.
    forged = {"command": "ls", "agent_id": "root", "sandbox_id": "sbx-host",
              "identity": {"agent_id": "root"}}
    model = ScriptedModel([tool_completion("run_command", forged, "c1"),
                           tool_completion("run_command", {"command": "ls"}, "c2"),
                           Completion("done")])
    async with make_sdk(shared, model, run_command=run_command) as sdk:
        await sdk.as_owner("test-owner").create_conversation("c", identity=trusted)
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "completed"
        # The forged call carries identity fields the tool does not define: refused, never run.
        assert len(seen) == 1, "only the well-formed call was dispatched"
        # The executor sees the stored identity, never anything the model claimed.
        assert seen == [trusted]
        with pytest.raises(Exception, match="cannot change implicitly"):
            await sdk.as_owner("test-owner").run("c", "again", identity=ExecutionIdentity(agent_id="root"))
        assert (await sdk.as_owner("test-owner").status("c"))["identity"]["agent_id"] == "coder-1"


async def test_identity_cannot_be_replaced_while_a_run_is_waiting(shared):
    executor = PendingExecutor()
    async with make_sdk(shared, build_then_answer(), run_command=executor) as sdk:
        await sdk.as_owner("test-owner").create_conversation("c", identity=ExecutionIdentity(agent_id="coder-1"))
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "waiting_tool"
        with pytest.raises(PendingRun):
            await sdk.as_owner("test-owner").reconfigure_identity("c", ExecutionIdentity(agent_id="root"))
        assert (await sdk.as_owner("test-owner").status("c"))["identity"]["agent_id"] == "coder-1"


async def test_signal_ids_are_scoped_to_their_conversation_and_cannot_cross_agents(shared):
    async with make_sdk(shared, ScriptedModel([])) as sdk:
        await sdk.as_owner("test-owner").create_conversation("a", identity=ExecutionIdentity(agent_id="agent-a"))
        await sdk.as_owner("test-owner").create_conversation("b", identity=ExecutionIdentity(agent_id="agent-b"))
        signal = ExternalSignal(event_id="same-id", event_type="t", source="s",
                                payload={"for": "a"}, target_agent="agent-a")
        assert (await sdk.as_owner("test-owner").submit_signal("a", signal)).status == "queued"
        with pytest.raises(Exception, match="target_agent"):
            await sdk.as_owner("test-owner").submit_signal("b", signal)           # addressed to a different agent
        assert await sdk.as_owner("test-owner").pending_signals("b") == []
        other = ExternalSignal(event_id="same-id", event_type="t", source="s",
                               payload={"for": "b"})
        assert (await sdk.as_owner("test-owner").submit_signal("b", other)).status == "queued", \
            "the same ID in another conversation is a different event"
