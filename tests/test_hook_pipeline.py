"""The hook list: combined decisions, observers, boundary notices and validation."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import select

from perennial_agent import (
    BoundaryContext,
    Completion,
    ExecutionIdentity,
    Notice,
    RecoveryRequired,
    ToolDecision,
    ToolHook,
    ToolMatch,
)
from perennial_agent import schema as s
from perennial_agent.hooks import implements, validate_hooks
from perennial_agent.notices import render_notices
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import events_of, make_sdk


def one_command(answer: str = "finished") -> ScriptedModel:
    return ScriptedModel([tool_completion("run_command", {"command": "ls"}, "c1"),
                          Completion(answer)])


def before_hook(hook_id: str, decision, log: list | None = None, **match) -> ToolHook:
    """A hook whose ``before`` answers with ``decision`` (a value or an exception)."""
    async def before(self, request):
        if log is not None:
            log.append((hook_id, request.tool_name))
        if isinstance(decision, Exception):
            raise decision
        return decision
    return type("Before", (ToolHook,), {"id": hook_id, "before": before,
                                         "match": ToolMatch(**match)})()


def boundary_hook(hook_id: str, produce, log: list | None = None) -> ToolHook:
    async def boundary(self, context):
        if log is not None:
            log.append(context)
        result = produce(context) if callable(produce) else produce
        if isinstance(result, Exception):
            raise result
        return result
    return type("Boundary", (ToolHook,), {"id": hook_id, "boundary": boundary})()


async def authorizations(sdk) -> list[dict]:
    return await sdk.store.call(lambda c: [dict(r) for r in c.execute(
        select(s.tool_authorizations)).mappings()], write=False)


async def notices_of(sdk, conversation_id: str = "c") -> list:
    return [m for m in await sdk.store.read_messages(conversation_id)
            if m.raw.get("sdk_generated") == "hook_notices"]


async def run_command(arguments, context):
    return "ok"


# ---- before: combining decisions -------------------------------------------------------- #

async def test_allow_then_deny_is_denied_with_the_second_reason_and_both_entries(config):
    hooks = [before_hook("a.allow", ToolDecision.allow(reason="fine")),
             before_hook("b.deny", ToolDecision.deny("no shell today", code="policy"))]
    async with make_sdk(config, one_command("blocked"), run_command=run_command,
                        tool_hooks=hooks) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "completed"
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert "AuthorizationDenied" in reply.content and "no shell today" in reply.content
        (row,) = await authorizations(sdk)
    assert row["state"] == "denied" and row["reason"] == "no shell today"
    assert row["metadata"]["code"] == "policy"
    assert [(h["hook"], h["decision"]) for h in row["metadata"]["hooks"]] == [
        ("a.allow", "allow"), ("b.deny", "deny")]


async def test_a_deny_stops_the_later_hooks(config):
    log: list = []
    hooks = [before_hook("a.deny", ToolDecision.deny("stop"), log),
             before_hook("b.never", ToolDecision.allow(), log)]
    async with make_sdk(config, one_command(), run_command=run_command, tool_hooks=hooks) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
    assert log == [("a.deny", "run_command")]


async def test_a_failing_hook_blocks_the_call_and_stops_the_chain(config):
    log: list = []
    calls: list = []

    async def command(arguments, context):
        calls.append(arguments)
        return "must not run"
    hooks = [before_hook("a.boom", RuntimeError("policy service down"), log),
             before_hook("b.never", ToolDecision.allow(), log)]
    async with make_sdk(config, one_command(), run_command=command, tool_hooks=hooks) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert "AuthorizationFailed" in reply.content and "service down" not in reply.content
        (row,) = await authorizations(sdk)
    assert calls == [] and log == [("a.boom", "run_command")]
    assert row["state"] == "failed"
    assert row["metadata"]["hooks"] == [{"hook": "a.boom", "version": "1", "decision": "failed",
                                         "error_type": "RuntimeError"}]


async def test_when_every_hook_abstains_the_call_is_allowed_and_recorded(config):
    hooks = [before_hook("a.pass", None), before_hook("b.pass", None)]
    async with make_sdk(config, one_command(), run_command=run_command, tool_hooks=hooks) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert reply.content == "ok"
        (row,) = await authorizations(sdk)
    assert row["state"] == "allowed"
    assert [h["decision"] for h in row["metadata"]["hooks"]] == ["abstain", "abstain"]


async def test_hooks_cover_builtin_tools_and_defer_there_becomes_a_denial(config):
    log: list = []
    model = ScriptedModel([tool_completion("read_history", {"start_id": 1}, "h1"), Completion("ok")])
    hooks = [before_hook("h.defer", ToolDecision.defer("ask someone"), log, names=frozenset({"read_history"}))]
    async with make_sdk(config, model, tool_hooks=hooks) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "completed"
        reply = next(m for m in await sdk.store.read_messages("c") if m.role == "tool")
        assert "AuthorizationDenied" in reply.content and "cannot wait for approval" in reply.content
        (row,) = await authorizations(sdk)
    assert log == [("h.defer", "read_history")]
    assert row["state"] == "denied" and row["metadata"]["code"] == "defer_unsupported"


async def test_an_allowing_hook_on_a_builtin_tool_lets_it_run(config):
    outcomes: list = []

    class Watch(ToolHook):
        id = "watch.history"
        match = ToolMatch(kinds=frozenset({"history"}))

        async def before(self, request):
            return ToolDecision.allow()

        async def after(self, outcome):
            outcomes.append((outcome.request.tool_name, outcome.request.family, outcome.is_error))
    model = ScriptedModel([tool_completion("read_history", {"start_id": 1}, "h1"), Completion("ok")])
    async with make_sdk(config, model, tool_hooks=[Watch()]) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
    assert outcomes == [("read_history", "internal", False)]


async def test_no_matching_hook_leaves_no_authorization_row(config):
    hooks = [before_hook("only.skills", ToolDecision.deny("x"), kinds=frozenset({"skill"}))]
    async with make_sdk(config, one_command(), run_command=run_command, tool_hooks=hooks) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
        assert await authorizations(sdk) == []


def test_tool_match_by_name_kind_family_tag_and_empty():
    everything = ToolMatch()
    assert everything.matches("x", "internal", "history", frozenset())
    by_name = ToolMatch(names=frozenset({"run_command"}))
    assert by_name.matches("run_command", "executor", "command", frozenset())
    assert not by_name.matches("other", "executor", "tool", frozenset())
    assert ToolMatch(kinds=frozenset({"task"})).matches("a", "executor", "task", frozenset())
    assert ToolMatch(families=frozenset({"jobs"})).matches("b", "jobs", "jobs", frozenset())
    by_tag = ToolMatch(tags=frozenset({"delegation"}))
    assert by_tag.matches("c", "executor", "task", frozenset({"delegation", "x"}))
    assert not by_tag.matches("c", "executor", "task", frozenset({"x"}))


async def test_the_decision_is_stored_once_and_not_asked_again_after_a_crash(config):
    log: list = []
    started = asyncio.Event()

    async def hanging(arguments, context):
        started.set()
        await asyncio.Event().wait()
    async with make_sdk(config, one_command(), run_command=hanging,
                        tool_hooks=[before_hook("a.allow", ToolDecision.allow(), log)]) as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "go"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    async with make_sdk(config, one_command(), run_command=hanging,
                        tool_hooks=[before_hook("a.deny", ToolDecision.deny("changed my mind"),
                                                log)]) as sdk:
        with pytest.raises(RecoveryRequired):
            await sdk.as_owner("test-owner").resume("c")
    assert log == [("a.allow", "run_command")]


# ---- after / on_error ------------------------------------------------------------------- #

async def test_a_failing_after_hook_does_not_stop_the_next_one(config):
    seen: list = []

    class Boom(ToolHook):
        id = "a.boom"

        async def after(self, outcome):
            raise RuntimeError("billing down")

    class Second(ToolHook):
        id = "b.second"

        async def after(self, outcome):
            seen.append(outcome.request.tool_name)
    async with make_sdk(config, one_command(), run_command=run_command,
                        tool_hooks=[Boom(), Second()]) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "go")).status == "completed"
        failed = [e for e in await events_of(sdk, "c") if e.kind == "tool.hook_failed"]
    assert seen == ["run_command"]
    assert len(failed) == 1
    assert failed[0].data["hook"] == "after_tool" and failed[0].data["hook_id"] == "a.boom"
    assert "billing" not in str(failed[0].data)


async def test_hook_request_carries_family_kind_and_metadata(config):
    seen: list = []

    class Spy(ToolHook):
        id = "spy"

        async def before(self, request):
            seen.append((request.family, request.kind, request.tags, request.metadata))
            return None
    async with make_sdk(config, one_command(), run_command=run_command, tool_hooks=[Spy()],
                        hook_metadata={"tenant": "t-1"}) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
    assert seen == [("executor", "command", frozenset(), {"tenant": "t-1"})]


# ---- boundary notices ------------------------------------------------------------------- #

async def test_a_notice_is_shown_once_per_conversation_and_key(config):
    hooks = [boundary_hook("n.once", lambda ctx: [Notice("fact-1", "the sky is blue", "Facts")])]
    async with make_sdk(config, one_command(), run_command=run_command, tool_hooks=hooks) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
        shown = await notices_of(sdk)
        kinds = [e.kind for e in await events_of(sdk, "c")]
    assert len(shown) == 1 and shown[0].role == "user"
    assert "the sky is blue" in shown[0].content and "Facts" in shown[0].content
    assert shown[0].raw["keys"] == ["fact-1"]
    assert kinds.count("hook.notices_delivered") == 1


async def test_two_hooks_with_the_same_key_make_one_line(config):
    hooks = [boundary_hook("n.a", [Notice("same", "from a")]),
             boundary_hook("n.b", [Notice("same", "from b")])]
    async with make_sdk(config, ScriptedModel([Completion("done")]), tool_hooks=hooks) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
        (shown,) = await notices_of(sdk)
        rows = await sdk.store.call(lambda c: [dict(r) for r in c.execute(
            select(s.hook_notices)).mappings()], write=False)
    assert "from a" in shown.content and "from b" not in shown.content
    assert [(r["key"], r["hook_id"]) for r in rows] == [("same", "n.a")]


async def test_a_key_from_another_conversation_does_not_suppress(config):
    hooks = [boundary_hook("n.once", [Notice("shared-key", "hello")])]
    async with make_sdk(config, ScriptedModel([Completion("one"), Completion("two")]),
                        tool_hooks=hooks) as sdk:
        await sdk.as_owner("test-owner").run("c1", "go")
        await sdk.as_owner("test-owner").run("c2", "go")
        assert len(await notices_of(sdk, "c1")) == 1 and len(await notices_of(sdk, "c2")) == 1


async def test_a_failing_boundary_hook_does_not_stop_the_run(config):
    hooks = [boundary_hook("n.boom", RuntimeError("secret detail")),
             boundary_hook("n.ok", [Notice("k", "still delivered")])]
    async with make_sdk(config, ScriptedModel([Completion("done")]), tool_hooks=hooks) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "go")
        failed = [e for e in await events_of(sdk, "c") if e.kind == "tool.hook_failed"]
        (shown,) = await notices_of(sdk)
    assert result.status == "completed" and "still delivered" in shown.content
    assert [(e.data["hook"], e.data["hook_id"]) for e in failed] == [("boundary", "n.boom")]
    assert "secret" not in str(failed[0].data)


async def test_first_of_run_and_tools_ran_describe_each_boundary(config):
    log: list[BoundaryContext] = []
    hooks = [boundary_hook("n.watch", (), log)]
    identity = ExecutionIdentity(agent_id="a-1", project_id="shop")
    async with make_sdk(config, one_command(), run_command=run_command, tool_hooks=hooks) as sdk:
        await sdk.as_owner("test-owner").run("c", "go", identity=identity)
    assert [c.first_of_run for c in log] == [True, False]
    assert log[0].tools_ran == ()
    assert [(t.name, t.family, t.kind, t.is_error) for t in log[1].tools_ran] == [
        ("run_command", "executor", "command", False)]
    assert log[0].owner_id == "test-owner" and log[0].identity is not None
    assert log[0].identity.project_id == "shop" and log[0].conversation_id == "c"


def test_notice_rendering_groups_by_heading_and_marks_them_as_facts():
    text = render_notices([("a", Notice("k1", "one", "H")), ("b", Notice("k2", "two", "H")),
                           ("c", Notice("k3", "plain"))])
    assert text.splitlines()[0].startswith("[Runtime notices.")
    assert "H\n- one\n- two" in text and "- plain" in text


def test_notice_limits():
    with pytest.raises(ValueError):
        Notice("", "x")
    with pytest.raises(ValueError):
        Notice("k", "x" * 2001)
    with pytest.raises(ValueError):
        Notice("k", "x", "h" * 301)


def test_a_notice_reaches_claude_code_like_a_message_received_during_a_tool_round():
    from perennial_agent.claude_code import _digest, _Segment, resume_plan
    notice = render_notices([("n", Notice("k", "code changed", "Heads up"))])
    history = [{"role": "user", "content": "q"},
               {"role": "assistant", "content": "", "tool_calls": [
                   {"id": "toolu_1", "type": "function", "function": {"name": "t", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "toolu_1", "content": "9 units"},
               {"role": "user", "content": notice}]
    plan = resume_plan(_Segment("s", _digest(history[:1]), 1, "", ["toolu_1"], "default"), history)
    assert plan is not None
    text = plan.results["toolu_1"][0]["text"]
    assert text.startswith("9 units") and "[Message received while the tool ran]" in text
    assert "code changed" in text


# ---- validation ------------------------------------------------------------------------- #

def _hook(hook_id: str, **attrs) -> ToolHook:
    return type("H", (ToolHook,), {"id": hook_id, **attrs})()


def test_hook_ids_are_validated():
    assert validate_hooks([_hook("ok.id-1")])
    for bad in ("", "Upper", "has space", "x" * 65, "-lead"):
        with pytest.raises(ValueError, match="ToolHook.id"):
            validate_hooks([_hook(bad)])
    with pytest.raises(ValueError, match="Duplicate"):
        validate_hooks([_hook("same"), _hook("same")])
    with pytest.raises(ValueError, match="reserved"):
        validate_hooks([_hook("perennial.mine")])
    assert validate_hooks([_hook("perennial.builtin")], builtin=True)
    with pytest.raises(TypeError):
        validate_hooks([object()])  # type: ignore[list-item]
    with pytest.raises(ValueError, match="timeout"):
        validate_hooks([_hook("t", timeout_seconds=0)])


def test_only_overridden_phases_count_as_implemented():
    hook = type("OnlyAfter", (ToolHook,), {"id": "x", "after": lambda self, outcome: None})()
    assert implements(hook, "after")
    assert not any(implements(hook, phase) for phase in ("before", "on_error", "boundary"))


async def test_the_sdk_rejects_bad_hooks_at_construction(config):
    with pytest.raises(ValueError, match="reserved"):
        make_sdk(config, ScriptedModel([]), tool_hooks=[_hook("perennial.x")])
