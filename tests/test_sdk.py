from __future__ import annotations

import asyncio
import json

import pytest

from perennial_agent import (
    AgentSDK,
    Completion,
    ConversationBusy,
    PendingRun,
    RecoveryRequired,
    ToolContext,
    ToolResult,
)
from tests.helpers import (
    EchoModel,
    FakeEmbedder,
    FakeIndex,
    ScriptedModel,
    TestCounter,
    tool_completion,
)


def sdk_for(config, model, **kwargs):
    return AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(), token_counter=TestCounter(), **kwargs)


async def test_tool_loop_and_external_executor_contract(config):
    invocations = []
    async def execute(arguments, context):
        invocations.append((arguments, context))
        return {"ok": True, "observed": arguments}
    model = ScriptedModel([
        tool_completion("run_command", {"command": "ls /skills"}, "cmd", reasoning="local reasoning"),
        tool_completion("execute_skill", {"skill": "project.check", "arguments": {"mode": "fast"}}, "skill"),
        Completion("Verified result"),
    ])
    async with sdk_for(config, model, run_command=execute, execute_skill=execute) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "Do the task", request_id="r")
        assert result.status == "completed" and result.message_id == 6
        assert result.content == "Verified result"
        messages = await sdk.store.read_messages("c")
        assert [m.id for m in messages] == [1, 2, 3, 4, 5, 6]
        assert messages[1].reasoning == "local reasoning"
        assert all(ctx.conversation_id == "c" and len(ctx.idempotency_key) == 64 for _, ctx in invocations)
        assert invocations[0][0]["cwd"] is None
        assert invocations[1][0]["skill"] == "project.check"
        assert (await sdk.as_owner("test-owner").status("c"))["status"] == "completed"
        assert (await sdk.as_owner("test-owner").status("c"))["memory"]["chunks"] == 0
        for request in model.calls:
            assert {t["function"]["name"] for t in request["tools"]} == {"run_command", "execute_skill", "search_history", "read_history", "read_tool_result"}
        events = [event async for event in sdk.as_owner("test-owner").events("c", follow=False)]
        # Publication of durable job events is independent of the run, so the run's own
        # terminal event is not guaranteed to be the newest one. Assert its presence and
        # the metadata-only contract rather than an ordering that timing can change.
        assert "agent.run.completed" in [event.kind for event in events]
        assert "ls /skills" not in json.dumps([e.data for e in events])


async def test_no_executor_means_no_implicit_execution(config):
    model = ScriptedModel([tool_completion("run_command", {"command": "echo should-not-run"}), Completion("No executor configured")])
    async with sdk_for(config, model) as sdk:
        await sdk.as_owner("test-owner").run("c", "task")
        messages = await sdk.store.read_messages("c")
        assert messages[2].raw["is_error"] is True
        assert "No action was taken" in messages[2].content


@pytest.mark.parametrize("name,args", [("unknown", {}), ("run_command", "{bad"), ("run_command", {"command": "ok", "conversation_id": "foreign"})])
async def test_invalid_tool_arguments_return_error_without_execution(config, name, args):
    count = 0
    async def execute(arguments, context):
        nonlocal count
        count += 1
        return "not expected"
    model = ScriptedModel([tool_completion(name, args), Completion("corrected")])
    async with sdk_for(config, model, run_command=execute) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "task")).content == "corrected"
        assert count == 0
        assert (await sdk.store.read_messages("c"))[2].raw["is_error"]


async def test_uncertain_external_effect_requires_resolution_not_retry(config):
    calls = []
    async def execute(arguments, context):
        calls.append(context.idempotency_key)
        raise RuntimeError("lost remote response after possible side effect")
    model = ScriptedModel([tool_completion("run_command", {"command": "side effect"}), Completion("continued safely")])
    async with sdk_for(config, model, run_command=execute) as sdk:
        with pytest.raises(RecoveryRequired) as error:
            await sdk.as_owner("test-owner").run("c", "task", request_id="r")
        assert (await sdk.as_owner("test-owner").status("c"))["status"] == "needs_recovery"
        with pytest.raises(RecoveryRequired):
            await sdk.as_owner("test-owner").resume("c")
        assert len(calls) == 1
        await sdk.as_owner("test-owner").resolve_tool("c", error.value.execution_key, {"confirmed": "remote operation completed"})
        assert (await sdk.as_owner("test-owner").resume("c")).content == "continued safely"
        assert len(calls) == 1


async def test_idempotent_executor_can_recover_with_same_key(config):
    cache, attempts = {}, []
    effects = 0
    async def execute(arguments, context):
        nonlocal effects
        attempts.append(context.idempotency_key)
        if context.idempotency_key in cache:
            return cache[context.idempotency_key]
        effects += 1
        cache[context.idempotency_key] = "stored external outcome"
        raise RuntimeError("response lost")
    model = ScriptedModel([tool_completion("execute_skill", {"skill": "task"}), Completion("done")])
    async with sdk_for(config, model, execute_skill=execute, idempotent_executors=frozenset({"execute_skill"})) as sdk:
        with pytest.raises(RecoveryRequired):
            await sdk.as_owner("test-owner").run("c", "task")
        assert (await sdk.as_owner("test-owner").resume("c")).status == "completed"
        assert effects == 1 and len(attempts) == 2 and attempts[0] == attempts[1]


async def test_cancellation_marks_external_tool_uncertain(config):
    started = asyncio.Event()
    async def execute(arguments, context):
        started.set()
        await asyncio.Event().wait()
        return "never"
    model = ScriptedModel([tool_completion("run_command", {"command": "long-running"}), Completion("recovered")])
    async with sdk_for(config, model, run_command=execute) as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "task"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await sdk.as_owner("test-owner").status("c"))["status"] == "interrupted"
        with pytest.raises(RecoveryRequired) as error:
            await sdk.as_owner("test-owner").resume("c")
        await sdk.as_owner("test-owner").resolve_tool("c", error.value.execution_key, ToolResult("Host confirmed cancellation", True))
        assert (await sdk.as_owner("test-owner").resume("c")).content == "recovered"


async def test_step_limit_is_resumable_and_does_not_repeat_tools(config):
    config = config.model_copy(update={"agent": config.agent.model_copy(update={"max_steps": 1})})
    calls = 0
    async def execute(arguments, context):
        nonlocal calls
        calls += 1
        return "done once"
    model = ScriptedModel([tool_completion("run_command", {"command": "once"}), Completion("finished")])
    async with sdk_for(config, model, run_command=execute) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "task")
        assert result.status == "paused" and result.reason == "step_limit" and calls == 1
        assert (await sdk.as_owner("test-owner").resume("c")).status == "completed"
        assert calls == 1


async def test_completed_request_id_is_replayed_without_model_call(config):
    model = ScriptedModel([Completion("answer")])
    async with sdk_for(config, model) as sdk:
        first = await sdk.as_owner("test-owner").run("c", "question", request_id="r")
        second = await sdk.as_owner("test-owner").run("c", "question", request_id="r")
        assert first == second and len(model.calls) == 1
        assert len(await sdk.store.read_messages("c")) == 2


async def test_final_message_persisted_before_crash_is_recovered(config):
    model = ScriptedModel([])
    async with sdk_for(config, model) as sdk:
        await sdk.store.create_conversation("c", sdk._system_prompt(), owner_id="test-owner")
        lease = await sdk.store.acquire("run:c", 30)
        run = await sdk.store.start_run(lease, "c", "task", "r")
        await sdk.store.record_completion(lease, "c", run["id"], Completion("already finished"))
        await sdk.store.release(lease)
        assert (await sdk.as_owner("test-owner").resume("c")).content == "already finished"
        assert model.calls == []


async def test_many_conversations_are_independent(config):
    async with sdk_for(config, EchoModel()) as sdk:
        results = await asyncio.gather(*(sdk.as_owner("test-owner").run(f"c-{i}", f"task-{i}") for i in range(25)))
        assert all(result.message_id == 2 for result in results)
        assert {r.content for r in results} == {f"answer: task-{i}" for i in range(25)}


async def test_second_runner_same_conversation_is_rejected(config):
    started, release = asyncio.Event(), asyncio.Event()
    async def blocked(messages):
        started.set()
        await release.wait()
        return Completion("done")
    model = ScriptedModel([blocked])
    async with sdk_for(config, model) as sdk:
        task = asyncio.create_task(sdk.as_owner("test-owner").run("c", "first"))
        await started.wait()
        with pytest.raises(ConversationBusy):
            await sdk.as_owner("test-owner").run("c", "second")
        release.set()
        await task


async def test_giant_initial_request_pauses_without_dropping_text(config):
    """An input that cannot be decomposed must pause, not fail, and keep its text.

    There is no smaller representation of a single user message: truncating it would
    silently discard the request, and summarizing it would summarize the task itself.
    The correct outcome is an actionable pause that names the limiting component, with
    the transcript intact and no model call made.
    """
    config = config.model_copy(update={"agent": config.agent.model_copy(update={"context_window": 5000})})
    text = "unabridged " * 10000
    model = ScriptedModel([])
    async with sdk_for(config, model) as sdk:
        result = await sdk.as_owner("test-owner").run("c", text)
        assert result.status == "paused"
        assert result.reason == "context_configuration_required"
        assert (await sdk.store.read_messages("c"))[0].content == text
        assert model.calls == [] and sdk.index.points == {}
        events = [event async for event in sdk.as_owner("test-owner").events("c", follow=False)]
        paused = [event for event in events if event.kind == "agent.run.paused"]
        assert paused and paused[-1].data["reason"] == "context_configuration_required"
        assert paused[-1].data["limiting_component"] in {
            "system_prompt_and_tools", "retained_messages", "summary"}
        assert paused[-1].data["component_tokens"]["retained_messages"] > 0


async def test_autonomous_compaction_full_round_trip(config):
    config = config.model_copy(update={"agent": config.agent.model_copy(update={
        "context_window": 9000, "compaction_ratio": 0.6, "summary_output_tokens": 1800,
    })})
    count = 0
    async def execute(arguments, context):
        nonlocal count
        count += 1
        return ("zircon-first-result " if count == 1 else "latest-round-content ") * 550
    model = ScriptedModel([
        tool_completion("run_command", {"command": "first"}, "a", reasoning="unverified prior thought"),
        tool_completion("run_command", {"command": "second"}, "b"),
        Completion("all done"),
    ])
    async with sdk_for(config, model, run_command=execute) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "Implement and verify the task")
        assert result.status == "completed"
        status = await sdk.as_owner("test-owner").status("c")
        assert status["summary_until"] == 3 and status["last_message_id"] == 6
        assert status["memory"]["lexical_ready"] > 0 and status["memory"]["dense_ready"] == 0
        summaries = [r for r in model.calls if r["summarizing"]]
        assert len(summaries) == 1
        final_request = [r for r in model.calls if not r["summarizing"]][-1]
        assert "latest-round-content" in final_request["messages"][-1]["content"]
        assert "Internal summarizer work" not in json.dumps(final_request)
        assert final_request["messages"][0]["content"] == sdk._system_prompt()
        assert (await sdk.memory.search("c", "zircon-first-result"))["hits"]
        assert "unverified prior thought" in (await sdk.memory.read("c", 2))["text"]
        while await sdk.memory.process_embedding_batch():
            pass
        assert (await sdk.memory.search("c", "zircon-first-result"))["mode"] == "hybrid"


async def test_model_can_use_both_history_tools(config):
    model = ScriptedModel([
        Completion("first answer"),
        tool_completion("read_history", {"start_id": 1, "end_id": 2}),
        tool_completion("search_history", {"query": "prior"}, "search"),
        Completion("history consulted"),
    ])
    async with sdk_for(config, model) as sdk:
        await sdk.as_owner("test-owner").run("c", "prior exact requirement")
        await sdk.as_owner("test-owner").run("c", "recall earlier detail")
        transcript = await sdk.store.read_messages("c")
        read_result = next(m for m in transcript if m.role == "tool" and m.name == "read_history")
        assert "prior exact requirement" in read_result.content
        search_result = next(m for m in transcript if m.role == "tool" and m.name == "search_history")
        assert json.loads(search_result.content)["hits"] == []  # no compaction yet


async def test_length_stop_continues_but_never_executes_partial_tool_calls(config):
    calls = 0
    async def execute(arguments, context):
        nonlocal calls
        calls += 1
        return "not expected"
    partial = tool_completion("run_command", {"command": "not safe yet"})
    from dataclasses import replace
    model = ScriptedModel([replace(partial, finish_reason="length"), Completion("partial text", finish_reason="length"), Completion("finished text")])
    async with sdk_for(config, model, run_command=execute) as sdk:
        assert (await sdk.as_owner("test-owner").run("c", "task")).content == "finished text"
        assert calls == 0
        messages = await sdk.store.read_messages("c")
        assert any(m.raw.get("sdk_generated") == "length_continuation" for m in messages)
        assert "NOT executed" in messages[2].content


async def test_missing_resume_and_sdk_lifecycle(config):
    model = ScriptedModel([])
    sdk = sdk_for(config, model)
    with pytest.raises(RuntimeError):
        await sdk.as_owner("test-owner").run("c", "task")
    async with sdk:
        await sdk.store.create_conversation("c", sdk._system_prompt(), owner_id="test-owner")
        with pytest.raises(PendingRun):
            await sdk.as_owner("test-owner").resume("c")
    with pytest.raises(RuntimeError):
        await sdk.__aenter__()


async def test_provider_context_overflow_triggers_safe_foreground_compaction(config):
    from perennial_agent import ProviderContextOverflow
    model = ScriptedModel([
        tool_completion("run_command", {"command": "one"}, "one"),
        tool_completion("run_command", {"command": "two"}, "two"),
        ProviderContextOverflow("server template is larger than estimated"),
        Completion("recovered after compaction"),
    ])
    async def execute(arguments, context):
        return "verified result " * 500
    async with sdk_for(config, model, run_command=execute) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "work")
        assert result.content == "recovered after compaction"
        assert (await sdk.as_owner("test-owner").status("c"))["summary_until"] == 3
        assert sum(request["summarizing"] for request in model.calls) == 1


async def test_history_failure_is_a_tool_error_not_external_recovery(config, monkeypatch):
    from perennial_agent import IndexUnavailable
    model = ScriptedModel([tool_completion("search_history", {"query": "old failure"}), Completion("No retrieved evidence")])
    async with sdk_for(config, model) as sdk:
        async def unavailable(*args, **kwargs):
            raise IndexUnavailable("temporary")
        monkeypatch.setattr(sdk.memory,"search",unavailable)
        await sdk.as_owner("test-owner").run("c","work")
        assert (await sdk.store.read_messages("c"))[2].raw["is_error"]
        assert (await sdk.as_owner("test-owner").status("c"))["status"] == "completed"


async def test_unsupported_finish_reason_pauses_instead_of_failing(config):
    """A model-authored response never fails the run; a persistent streak pauses it.

    Recovery and the exact causes are covered in tests/test_unusable_responses.py.
    """
    stalled = config.agent.max_stalled_responses
    model = ScriptedModel([Completion("",finish_reason="content_filter") for _ in range(stalled)])
    async with sdk_for(config,model) as sdk:
        result = await sdk.as_owner("test-owner").run("c","work")
        assert result.status == "paused" and result.reason == "model_stalled"
        assert (await sdk.as_owner("test-owner").status("c"))["status"] != "failed"


async def test_callback_timeout_becomes_uncertain(config):
    config=config.model_copy(update={"agent":config.agent.model_copy(update={"tool_timeout_seconds":.01})})
    async def blocked(arguments,context):
        await asyncio.Event().wait()
    model=ScriptedModel([tool_completion("run_command",{"command":"long"})])
    async with sdk_for(config,model,run_command=blocked) as sdk:
        with pytest.raises(RecoveryRequired):
            await sdk.as_owner("test-owner").run("c","work")
        assert (await sdk.as_owner("test-owner").status("c"))["status"]=="needs_recovery"


async def test_resolution_cannot_cross_conversation(config):
    from perennial_agent import UnknownExecution
    async def unknown(arguments,context):
        raise RuntimeError("uncertain")
    async with sdk_for(config,ScriptedModel([tool_completion("run_command",{"command":"work"})]),run_command=unknown) as sdk:
        with pytest.raises(RecoveryRequired) as error:
            await sdk.as_owner("test-owner").run("c","work")
        await sdk.as_owner("test-owner").create_conversation("another")
        with pytest.raises(UnknownExecution):
            await sdk.as_owner("test-owner").resolve_tool("another",error.value.execution_key,"not yours")


async def test_history_search_result_budget(config):
    async with sdk_for(config,ScriptedModel([])) as sdk:
        from tests.conftest import append_messages
        messages=await append_messages(sdk.store,"c",["needle "+"x"*2000 for _ in range(20)])
        await sdk.memory.archive("c",messages,"r")
        value=await sdk._search_history(ToolContext("c","r",1,"call","key"),{"query":"needle","limit":20,"mode":"bm25"})
        assert value["hits"]
        assert len(json.dumps(value,ensure_ascii=False,separators=(",",":")))<=config.agent.max_tool_context_chars
