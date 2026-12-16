from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import select

from perennial_agent import (
    CompactionError,
    Completion,
    IndexUnavailable,
    Message,
    ProtocolError,
    ToolResult,
)
from perennial_agent import schema as s
from perennial_agent.compaction import (
    SUMMARY_PROMPT,
    Compactor,
    append_open_jobs,
    extract_summary,
    render_context,
    select_boundary,
    validate_tool_pairs,
)
from perennial_agent.events import EventBus
from tests.helpers import SUMMARY, ScriptedModel, TestCounter, call, tool_completion


def user(i, content="request"):
    return Message("c", i, "user", content)


def assistant(i, calls=None):
    return Message("c", i, "assistant", "", tool_calls=calls or [])


def result(i, call_id):
    return Message("c", i, "tool", "result", tool_call_id=call_id)


def test_upstream_prompt_snapshot_matches_bundled_runtime():
    snapshot = Path(__file__).parents[1] / "vendor/vscode/SummaryPrompt.rendered.txt"
    # The snapshot is UTF-8. Reading it with the platform default (cp1252 on Windows)
    # turns "->" arrows into mojibake and fails a comparison that is actually correct.
    assert SUMMARY_PROMPT == snapshot.read_text(encoding="utf-8")
    assert "## Recent Context Analysis" in SUMMARY_PROMPT
    assert "8. Continuation Plan:" in SUMMARY_PROMPT


def test_boundary_retains_entire_latest_multi_call_round():
    messages = [user(1), assistant(2, [call("run_command", {}, "a"), call("run_command", {}, "b")]),
                result(3, "a"), result(4, "b"), assistant(5, [call("execute_skill", {}, "c")]), result(6, "c")]
    boundary = select_boundary(messages)
    assert boundary == 4
    validate_tool_pairs(messages[:boundary])
    validate_tool_pairs(messages[boundary:])


def test_boundary_preserves_current_request_when_only_one_round():
    messages = [user(1), Message("c", 2, "assistant", "old answer"), user(3),
                assistant(4, [call("run_command", {}, "a")]), result(5, "a")]
    assert select_boundary(messages) == 2


def test_boundary_no_prior_content_returns_none():
    assert select_boundary([user(1)]) is None
    assert select_boundary([user(1), assistant(2, [call("run_command", {}, "a")]), result(3, "a")]) is None


def test_boundary_after_prior_mid_turn_compaction():
    messages = [assistant(5, [call("run_command", {}, "a")]), result(6, "a"),
                assistant(7, [call("run_command", {}, "b")]), result(8, "b")]
    assert select_boundary(messages) == 2


@pytest.mark.parametrize("messages", [
    [result(1, "missing")],
    [assistant(1, [call("run_command", {}, "a")])],
    [assistant(1, [call("run_command", {}, "a")]), user(2)],
    [assistant(1, [call("run_command", {}, "a")]), result(2, "a"), result(3, "a")],
    [assistant(1, [call("run_command", {}, "a"), call("run_command", {}, "a")])],
])
def test_orphaned_and_duplicate_tools_are_rejected(messages):
    with pytest.raises(ProtocolError):
        validate_tool_pairs(messages)


def test_extracts_only_summary_never_analysis():
    extracted = extract_summary(SUMMARY)
    assert "Conversation Overview" in extracted
    assert "Internal summarizer" not in extracted
    assert "<summary>" not in extracted


@pytest.mark.parametrize("text,finish", [("", "stop"), (SUMMARY.replace("</summary>", ""), "stop"), (SUMMARY, "length"),
                                         ("<summary>empty sections</summary>", "stop"), (SUMMARY, "tool_calls")])
def test_bad_summary_is_rejected(text, finish):
    with pytest.raises(CompactionError):
        extract_summary(text, finish)


def test_context_preview_does_not_mutate_original(config):
    message = Message("c", 3, "tool", "x" * 3000, tool_call_id="a")
    cfg = config.agent.model_copy(update={"max_tool_context_chars": 128})
    context = render_context("SYSTEM", "HANDOFF", [user(1), assistant(2, [call("run_command", {}, "a")]), message], cfg)
    assert context[0] == {"role": "system", "content": "SYSTEM"}
    assert context[1]["role"] == "user"
    assert "read_history(start_id=3" in context[-1]["content"]
    assert len(message.content) == 3000


async def seed_rounds(store):
    await store.create_conversation("c", "system", owner_id="test-owner")
    lease = await store.acquire("run:c", 30)
    run = await store.start_run(lease, "c", "Implement the zircon task exactly.", "r")
    await store.record_completion(lease, "c", run["id"], tool_completion("run_command", {"command": "inspect"}, "a", reasoning="tentative amber " * 100))
    pending = await store.pending_tools(run["id"])
    await store.finish_tool(lease, pending[0]["key"], ToolResult("zircon actual result " * 600))
    await store.record_completion(lease, "c", run["id"], tool_completion("execute_skill", {"skill": "next"}, "b"))
    pending = await store.pending_tools(run["id"])
    await store.finish_tool(lease, pending[0]["key"], ToolResult("latest round retained verbatim"))
    return lease, run


async def test_foreground_compaction_archives_then_commits(store, memory, config):
    lease, run = await seed_rounds(store)
    model = ScriptedModel([])
    compactor = Compactor(store, model, memory, TestCounter(), config.agent, EventBus(store))
    original = await store.read_messages("c")
    await compactor.compact(lease, await store.conversation("c"), original, None, run["id"])
    conversation = await store.conversation("c")
    assert conversation["summary_until"] == 3
    assert await store.read_messages("c") == original
    summary = await store.get_summary(conversation["summary_id"])
    assert "read_history" in summary["text"]
    assert "Internal summarizer" not in summary["text"]
    assert "messages 1 through 3" in summary["text"]
    assert all(p["payload"]["message_id"] <= 3 for p in memory.index.points.values())
    assert memory.embedder.calls == []
    assert (await memory.search("c", "zircon", mode="bm25"))["hits"]
    kinds = [e.kind for e in await store.list_events("c")]
    assert kinds.index("history_lexical_ready") < kinds.index("compaction_completed")
    assert model.calls[0]["tools"] and model.calls[0]["summarizing"]
    attempts = await store.call(lambda c: [dict(r) for r in c.execute(select(s.summary_attempts)).mappings()], write=False)
    assert attempts[0]["raw"]["reasoning_content"] == "summary reasoning"


async def test_full_to_simple_fallback_is_upstream_derived(store, memory, config):
    lease, run = await seed_rounds(store)
    model = ScriptedModel([], [Completion("invalid"), Completion(SUMMARY)])
    compactor = Compactor(store, model, memory, TestCounter(), config.agent, EventBus(store))
    await compactor.compact(lease, await store.conversation("c"), await store.read_messages("c"), None, run["id"])
    assert len(model.calls) == 2
    assert model.calls[0]["tools"] is not None
    assert model.calls[1]["tools"] is None
    assert [m["role"] for m in model.calls[1]["messages"]] == ["system", "user", "user"]
    assert "Implement the zircon task exactly." in model.calls[1]["messages"][1]["content"]
    assert "Used tool run_command" in model.calls[1]["messages"][1]["content"]
    attempts = await store.call(lambda c: [dict(r) for r in c.execute(select(s.summary_attempts)).mappings()], write=False)
    assert {r["mode"] for r in attempts} == {"full", "simple"}
    assert sum(r["error"] is not None for r in attempts) == 1


async def test_failed_summaries_never_advance_cursor(store, memory, config):
    lease, run = await seed_rounds(store)
    original = await store.read_messages("c")
    model = ScriptedModel([], [Completion("bad"), Completion(SUMMARY, finish_reason="length")])
    compactor = Compactor(store, model, memory, TestCounter(), config.agent, EventBus(store))
    with pytest.raises(CompactionError):
        await compactor.compact(lease, await store.conversation("c"), original, None, run["id"])
    assert (await store.conversation("c"))["summary_until"] == 0
    assert await store.read_messages("c") == original
    assert (await store.conversation("c"))["summary_id"] is None


async def test_index_failure_prevents_compaction_commit(store, memory, config):
    lease, run = await seed_rounds(store)
    memory.index.fail_upsert = True
    model = ScriptedModel([])
    compactor = Compactor(store, model, memory, TestCounter(), config.agent, EventBus(store))
    with pytest.raises(IndexUnavailable):
        await compactor.compact(lease, await store.conversation("c"), await store.read_messages("c"), None, run["id"])
    assert model.calls == []
    assert (await store.conversation("c"))["summary_until"] == 0


async def test_summary_tool_calls_are_never_executed(store, memory, config):
    lease, run = await seed_rounds(store)
    bad = tool_completion("run_command", {"command": "never execute"})
    model = ScriptedModel([], [bad, Completion(SUMMARY)])
    compactor = Compactor(store, model, memory, TestCounter(), config.agent, EventBus(store))
    await compactor.compact(lease, await store.conversation("c"), await store.read_messages("c"), None, run["id"])
    assert not await store.pending_tools(run["id"])
    assert len(await store.read_messages("c")) == 5


async def test_summary_lists_open_background_jobs_the_summarizer_omitted(store, memory, config):
    lease, run = await seed_rounds(store)

    async def job(key, *, visible=True):
        return await store.register_execution(
            lease, "c", run_id=run["id"], execution_key=key, tool_name="run_command",
            arguments={}, requested_mode="background", background_visible=visible)

    running = await job("running")
    hidden = await job("foreground", visible=False)
    compactor = Compactor(store, ScriptedModel([]), memory, TestCounter(), config.agent,
                          EventBus(store), preserve_jobs=True)
    await compactor.compact(lease, await store.conversation("c"), await store.read_messages("c"),
                            None, run["id"])
    text = (await store.get_summary((await store.conversation("c"))["summary_id"]))["text"]
    assert f"- {running['code']}: run_command, queued" in text
    assert f"- {hidden['code']}:" not in text


def test_open_job_listing_marks_unread_results_and_counts_the_rest():
    done = {"code": "j1", "tool_name": "run_command", "skill_name": None, "state": "completed"}
    text = append_open_jobs("SUMMARY", [done], 3)
    assert "- j1: run_command, completed, result not read" in text
    assert "- and 2 more" in text
    assert append_open_jobs("SUMMARY", [], 0) == "SUMMARY"


async def test_summary_chain_preserves_previous_handoff(store, memory, config):
    lease, run = await seed_rounds(store)
    model = ScriptedModel([])
    compactor = Compactor(store, model, memory, TestCounter(), config.agent, EventBus(store))
    await compactor.compact(lease, await store.conversation("c"), await store.read_messages("c"), None, run["id"])
    first_conversation = await store.conversation("c")
    first = await store.get_summary(first_conversation["summary_id"])
    # Enlarge the second retained round by adding another completed round; then
    # compact again. Original immutable messages are never changed to "make room".
    await store.record_completion(lease, "c", run["id"], tool_completion("run_command", {"command": "big third"}, "c"))
    pending = await store.pending_tools(run["id"])
    await store.finish_tool(lease, pending[0]["key"], ToolResult("third results " * 1000))
    await store.record_completion(lease, "c", run["id"], tool_completion("run_command", {"command": "latest"}, "d"))
    pending = await store.pending_tools(run["id"])
    await store.finish_tool(lease, pending[0]["key"], ToolResult("last result"))
    active = await store.read_messages("c", first_conversation["summary_until"] + 1)
    await compactor.compact(lease, await store.conversation("c"), active, first, run["id"])
    second = await store.get_summary((await store.conversation("c"))["summary_id"])
    assert second["previous_id"] == first["id"]
    assert second["through_id"] == 7
    assert first["text"] in json_repr(model.calls[-1]["messages"])
    assert len(await store.read_messages("c")) == 9


def json_repr(value):
    import json
    return json.dumps(value, ensure_ascii=False).replace("\\n", "\n")
