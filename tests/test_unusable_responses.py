"""A model-authored response must never turn a run into a failed one.

Three shapes used to raise ``ProtocolError`` and mark the run ``failed`` before the
completion was even recorded: an unsupported finish reason (``content_filter``), a
``tool_calls`` finish with no calls, and a tool round over the per-response limit. A
resume regenerates nearly the same request, so each is now recorded, answered honestly,
and bounded by ``max_stalled_responses``. The empty/truncated tests in
``test_async_hardening.py`` pin the pre-existing streak behaviour these reuse.
"""
from __future__ import annotations

from continuum_agent import AgentSDK, Completion, ToolResult
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter, call, tool_completion

FILTERED = "content_filter"


def sdk_for(config, model, **kwargs):
    return AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                    token_counter=TestCounter(), **kwargs)


def bounded(config, *, stalled: int = 3, max_calls: int | None = None):
    update = {"max_stalled_responses": stalled}
    if max_calls is not None:
        update["max_tool_calls_per_response"] = max_calls
    return config.model_copy(update={"agent": config.agent.model_copy(update=update)})


class Recorder:
    """An executor double that records every dispatch."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def __call__(self, arguments, context):
        self.calls.append(arguments)
        return ToolResult("ran")


def kinds(messages):
    return [m.raw.get("sdk_generated") for m in messages]


async def test_a_content_filtered_response_is_recorded_and_the_run_recovers(config):
    model = ScriptedModel([
        Completion("partial", finish_reason=FILTERED), Completion("the real answer")])
    async with sdk_for(bounded(config), model) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.status == "completed"
        messages = await sdk.store.read_messages("c")
        run = await sdk.store.get_run(result.run_id)
    assert run["status"] == "completed"
    filtered = [m for m in messages if m.finish_reason == FILTERED]
    assert len(filtered) == 1 and filtered[0].content == "partial", (
        "the transcript must keep what actually happened")
    assert "unsupported_finish_continuation" in kinds(messages)
    reminder = next(m for m in messages
                    if m.raw.get("sdk_generated") == "unsupported_finish_continuation")
    assert FILTERED in reminder.content
    assert messages[-1].content == "the real answer"


async def test_a_filtered_response_is_never_taken_for_a_final_answer(config):
    """The persisted message must not satisfy the top-of-loop completion check."""
    model = ScriptedModel([Completion("filtered text", finish_reason=FILTERED),
                           Completion("final")])
    async with sdk_for(bounded(config), model) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        run = await sdk.store.get_run(result.run_id)
        final = await sdk.store.read_messages("c", run["final_message_id"], run["final_message_id"])
    assert final[0].content == "final"
    assert len(model.calls) == 2


async def test_a_persistent_unsupported_finish_pauses_with_its_cause(config):
    model = ScriptedModel([Completion("", finish_reason=FILTERED) for _ in range(10)])
    tuned = bounded(config, stalled=3)
    async with sdk_for(tuned, model) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        run = await sdk.store.get_run(result.run_id)
        events = await sdk.store.list_events("c", limit=1000)
    assert result.status == "paused" and result.reason == "model_stalled"
    assert run["status"] == "paused", "the run must stay resumable, never failed"
    assert len(model.calls) == tuned.agent.max_stalled_responses
    stalled = [e for e in events if e.kind == "model_stalled"]
    assert len(stalled) == 1
    assert stalled[0].data["cause"] == "unsupported_finish_reason"
    assert stalled[0].data["finish_reason"] == FILTERED
    assert stalled[0].data["consecutive"] == 3


async def test_an_unsupported_finish_with_tool_calls_executes_nothing(config):
    executor = Recorder()
    filtered = Completion("", tool_calls=[call("run_command", {"command": "rm -rf x"}, "a"),
                                          call("run_command", {"command": "ls"}, "b")],
                          finish_reason=FILTERED)
    model = ScriptedModel([filtered, Completion("done")])
    async with sdk_for(bounded(config), model, run_command=executor) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        messages = await sdk.store.read_messages("c")
    assert result.status == "completed"
    assert executor.calls == [], "a response that did not finish normally is never dispatched"
    replies = [m for m in messages if m.role == "tool"]
    assert [m.tool_call_id for m in replies] == ["a", "b"], "replies are committed in call order"
    assert all("NOT executed" in m.content and FILTERED in m.content for m in replies)
    # Every call is answered before the reminder, so the transcript stays valid.
    order = [m.role for m in messages]
    assert order.index("user", 1) > max(i for i, role in enumerate(order) if role == "tool")


async def test_a_tool_calls_finish_without_calls_is_an_empty_response(config):
    """The adapter never produces this shape, so a fake model injects it directly."""
    model = ScriptedModel([Completion("", finish_reason="tool_calls"), Completion("recovered")])
    async with sdk_for(bounded(config), model) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        messages = await sdk.store.read_messages("c")
        run = await sdk.store.get_run(result.run_id)
    assert result.status == "completed" and run["status"] == "completed"
    assert "empty_response_continuation" in kinds(messages)


async def test_a_tool_calls_finish_without_calls_forever_pauses_as_empty(config):
    model = ScriptedModel([Completion("", finish_reason="tool_calls") for _ in range(10)])
    async with sdk_for(bounded(config, stalled=2), model) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        events = await sdk.store.list_events("c", limit=1000)
    assert result.status == "paused" and result.reason == "model_stalled"
    assert len(model.calls) == 2
    assert next(e for e in events if e.kind == "model_stalled").data["cause"] == "empty"


async def test_an_oversized_tool_round_is_refused_whole_and_the_run_continues(config):
    executor = Recorder()
    limit = 2
    oversized = Completion("", tool_calls=[
        call("run_command", {"command": f"c{i}"}, f"call-{i}") for i in range(limit + 1)],
        finish_reason="tool_calls")
    model = ScriptedModel([oversized, tool_completion("run_command", {"command": "ok"}, "good"),
                           Completion("finished")])
    async with sdk_for(bounded(config, max_calls=limit), model, run_command=executor) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        messages = await sdk.store.read_messages("c")
        run = await sdk.store.get_run(result.run_id)
    assert result.status == "completed" and run["status"] == "completed"
    assert [c["command"] for c in executor.calls] == ["ok"], (
        "only the compliant round may reach the executor")
    refused = [m for m in messages if m.role == "tool" and m.tool_call_id.startswith("call-")]
    assert [m.tool_call_id for m in refused] == ["call-0", "call-1", "call-2"]
    for reply in refused:
        assert reply.content == (
            f"Tool round was NOT executed: {limit + 1} simultaneous calls exceed the limit of "
            f"{limit}. Re-issue at most {limit} calls per response.")


async def test_an_endless_over_caller_still_hits_the_stall_bound(config):
    executor = Recorder()
    limit = 1

    def too_many(_messages):
        return Completion("", tool_calls=[
            call("run_command", {"command": "a"}, f"x{len(model.calls)}a"),
            call("run_command", {"command": "b"}, f"x{len(model.calls)}b")],
            finish_reason="tool_calls")

    model = ScriptedModel([too_many for _ in range(10)])
    tuned = bounded(config, stalled=3, max_calls=limit)
    async with sdk_for(tuned, model, run_command=executor) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        run = await sdk.store.get_run(result.run_id)
        events = await sdk.store.list_events("c", limit=1000)
        leftover = await sdk.store.pending_tools(result.run_id)
    assert result.status == "paused" and result.reason == "model_stalled"
    assert run["status"] == "paused"
    assert len(model.calls) == 3 and executor.calls == []
    stalled = next(e for e in events if e.kind == "model_stalled")
    assert stalled.data["cause"] == "tool_round_over_limit" and stalled.data["limit"] == limit
    # Resuming must not dispatch the refused round: every call already has its reply.
    assert leftover == []
