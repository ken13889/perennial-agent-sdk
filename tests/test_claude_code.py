"""api_style="claude_code": the Claude Code backend, offline.

``FakeClaude`` plays Claude's side of each CLI start: it reports the offered tools,
calls the adapter's real ``PreToolUse`` hook and MCP handlers, and ends each turn the
way the CLI does. Messages are the SDK's own types.
The live counterpart, against a real subscription, is scripts/claude_code_live.py.
"""
from __future__ import annotations

import asyncio
import json
import re
import time

import pytest

cc = pytest.importorskip("claude_agent_sdk")

from perennial_agent import (  # noqa: E402
    AgentSDK,
    ClaudeCodeSettings,
    EndpointConfig,
    GenerationDeferred,
    ProviderError,
)
from perennial_agent.claude_code import (  # noqa: E402
    TOOL_PREFIX,
    CalibratedTokenCounter,
    ClaudeCodeModel,
    ToolIsolationError,
    resume_plan,
    seed_prompt,
)
from perennial_agent.providers import ConservativeTokenCounter, build_chat_model  # noqa: E402
from perennial_agent.types import GenerationScope, current_generation  # noqa: E402
from tests.helpers import FakeEmbedder, FakeIndex, TestCounter  # noqa: E402
from tests.test_async_jobs import SlowArgs, async_config, until  # noqa: E402

USAGE = {"input_tokens": 5, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10,
         "output_tokens": 7}


class FakeClaude:
    """Scripted Claude Code processes, played the way the CLI does.

    Each script step is one model reply: ``("text", str)``, ``("call", name, args)``,
    ``("calls", [(name, args), ...])``, ``("foreign", tool_name)``, an exception to
    raise, or a function of the process record so far that returns one of these (a reply
    that depends on what Claude was sent). A reply is streamed as the CLI streams it (``message_start``, one assistant
    message per block, ``message_delta`` with the stop reason, ``message_stop``). After a
    reply with calls, each call goes through the real ``PreToolUse`` hook and MCP handler,
    one after another, and the same process continues with the next step: the handler
    waits for whatever the adapter delivers. A text reply ends the process.
    """

    def __init__(self, script, *, offered_extra=(), rate=None, error=None):
        self.script = list(script)
        self.offered_extra = list(offered_extra)
        self.rate, self.error = rate, error
        self.turns: list[dict] = []
        self.sessions: set[str] = set()
        self.ids = 0
        self.messages = 0

    def _id(self) -> str:
        self.ids += 1
        return f"toolu_{self.ids:03d}"

    def _reply(self, blocks, stop):
        self.messages += 1
        message_id = f"msg_{self.messages:03d}"
        yield cc.StreamEvent("e", "s", {"type": "message_start", "message": {
            "id": message_id, "usage": {k: v for k, v in USAGE.items() if k != "output_tokens"}}})
        for block in blocks:
            yield cc.AssistantMessage([block], "claude-test", usage=USAGE)
        yield cc.StreamEvent("e", "s", {"type": "message_delta", "delta": {"stop_reason": stop},
                                        "usage": {"output_tokens": 7}})
        yield cc.StreamEvent("e", "s", {"type": "message_stop"})

    async def __call__(self, turn):
        options = turn.options
        resume = options.resume
        session_id = resume or f"session-{len(self.sessions) + 1}"
        self.sessions.add(session_id)
        # A text-only prompt is recorded as its text, so assertions read naturally.
        text_only = all(b["type"] == "text" for b in turn.prompt)
        record = {"prompt": "\n\n".join(b["text"] for b in turn.prompt) if text_only else turn.prompt,
                  "resume": resume, "results": [], "options": options}
        self.turns.append(record)
        yield cc.SystemMessage("init", {"session_id": session_id,
                                        "tools": list(options.allowed_tools) + self.offered_extra})
        hook = options.hooks["PreToolUse"][0].hooks[0]

        async def decide(name, args, call_id):
            out = await hook({"tool_name": name, "tool_input": args}, call_id, None)
            return out["hookSpecificOutput"]["permissionDecision"]

        if self.rate is not None:
            yield cc.RateLimitEvent(self.rate, "rate-uuid", session_id)
        if self.error is not None:
            yield cc.AssistantMessage([cc.TextBlock("API Error")], "claude-test", error=self.error)
            yield cc.ResultMessage("success", 1, 1, True, 1, session_id, result="API Error")
            return
        while True:
            step = self.script.pop(0)
            if callable(step):
                step = step(record)
            if isinstance(step, BaseException):
                raise step
            kind = step[0]
            if kind in {"text", "foreign"}:
                if kind == "foreign":
                    await decide(step[1], {}, self._id())
                for message in self._reply([cc.TextBlock(step[1] if kind == "text" else "tried")],
                                           "end_turn"):
                    yield message
                yield cc.ResultMessage(
                    "success", 1, 1, False, 1, session_id, stop_reason="end_turn",
                    usage={"output_tokens": 7}, total_cost_usd=0.001,
                    uuid=f"result-{len(self.turns)}")
                return
            calls = [(step[1], step[2])] if kind == "call" else step[1]
            blocks = [cc.ToolUseBlock(self._id(), TOOL_PREFIX + name, args) for name, args in calls]
            for message in self._reply(blocks, "tool_use"):
                yield message
            for block in blocks:
                assert await decide(block.name, block.input, block.id) == "allow"
                result = await turn.tools[block.name].handler(block.input)
                record["results"].append("\n\n".join(c["text"] for c in result["content"]
                                                     if c["type"] == "text"))
                yield cc.UserMessage([cc.ToolResultBlock(block.id, result["content"])])


def endpoint(tmp_path, **settings) -> EndpointConfig:
    settings.setdefault("config_dir", str(tmp_path / "signin"))
    return EndpointConfig(api_style="claude_code", model="haiku", context_window=200_000,
                          claude_code=ClaudeCodeSettings(data_dir=str(tmp_path / "cc"), **settings))


def sdk_with(config, tmp_path, fake, **kwargs) -> tuple[AgentSDK, ClaudeCodeModel]:
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    config = config.model_copy(update={"model": endpoint(tmp_path)})
    return AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                    token_counter=TestCounter(), **kwargs), model


async def complete(model, messages, *, conversation="conv", kind="agent", tools=None, **kwargs):
    token = current_generation.set(GenerationScope(conversation, "run", kind))
    try:
        return await model.complete(messages, tools=tools, max_output_tokens=1000, **kwargs)
    finally:
        current_generation.reset(token)


TOOLS = [{"type": "function", "function": {"name": "lookup", "description": "Look up stock.",
                                            "parameters": {"type": "object", "properties": {
                                                "product": {"type": "string"}}}}}]


# -- through the SDK's run loop --------------------------------------------------------

async def test_a_tool_call_waits_in_the_open_process_for_perennials_result(config, tmp_path):
    fake = FakeClaude([("call", "run_command", {"command": "ls"}), ("text", "There are 3 files.")])
    executed = []

    async def run_command(arguments, context):
        executed.append(arguments["command"])
        return "a.txt\nb.txt\nc.txt"

    sdk, _ = sdk_with(config, tmp_path, fake, run_command=run_command)
    async with sdk:
        result = await sdk.as_owner("me").run("c", "How many files?", request_id="r1")
        messages = await sdk.store.read_messages("c")
    assert result.status == "completed" and result.content == "There are 3 files."
    assert executed == ["ls"], "Perennial ran the tool exactly once"
    (only,) = fake.turns  # one CLI process: the call waited in it for the result
    assert only["resume"] is None and only["prompt"] == "How many files?"
    assert only["results"] and "a.txt" in only["results"][0]
    call = messages[1]
    assert call.tool_calls[0]["id"] == "toolu_001"
    assert json.loads(call.tool_calls[0]["function"]["arguments"]) == {"command": "ls"}
    assert call.raw["claude_code"]["mode"] == "seeded"
    assert messages[-1].raw["claude_code"]["mode"] == "continued"
    assert messages[-1].raw["claude_code"]["session_id"] == "session-1"


async def test_claude_can_suggest_a_tool(config, tmp_path):
    from perennial_agent import SuggestionConfig
    from tests.test_suggestions import SCHEMA, TOOL, arguments
    fake = FakeClaude([("call", TOOL, arguments()), ("text", "Done without it.")])
    sdk, _ = sdk_with(config, tmp_path, fake, suggestions=SuggestionConfig(enabled=True))
    async with sdk:
        owner = sdk.as_owner("me")
        result = await owner.run("c", "Merge the files", request_id="r1")
        saved = await owner.read_tool_suggestion((await owner.list_tool_suggestions())[0]["id"])
    assert result.content == "Done without it."
    assert saved["name"] == "merge_pdfs" and saved["input_schema"] == SCHEMA
    (only,) = fake.turns
    assert "Recorded suggestion" in only["results"][0]


async def test_next_user_turn_resumes_with_only_the_new_message(config, tmp_path):
    fake = FakeClaude([("text", "Hello."), ("text", "Still here.")])
    sdk, _ = sdk_with(config, tmp_path, fake)
    async with sdk:
        owner = sdk.as_owner("me")
        await owner.run("c", "hi", request_id="r1")
        again = await owner.run("c", "are you there?", request_id="r2")
    assert again.content == "Still here."
    assert [(t["resume"], t["prompt"]) for t in fake.turns] == [
        (None, "hi"), ("session-1", "are you there?")]


# -- segments --------------------------------------------------------------------------

async def test_changed_history_seeds_a_new_session_from_the_record(tmp_path):
    fake = FakeClaude([("text", "One."), ("text", "Two.")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    base = [{"role": "system", "content": "Be brief."}, {"role": "user", "content": "first"}]
    await complete(model, base)
    # Perennial compacted: the next request starts from a summary, not the old prefix.
    compacted = [{"role": "system", "content": "Be brief."},
                 {"role": "user", "content": "<conversation-summary>\nfirst was asked\n</conversation-summary>"},
                 {"role": "user", "content": "second"}]
    reply = await complete(model, compacted)
    assert reply.raw["claude_code"]["mode"] == "seeded"
    assert fake.turns[1]["resume"] is None
    assert fake.turns[1]["prompt"] == "<conversation-summary>\nfirst was asked\n</conversation-summary>\n\nsecond"
    assert fake.turns[1]["options"].system_prompt == "Be brief."


async def test_a_lost_session_record_seeds_instead_of_resuming(tmp_path):
    fake = FakeClaude([("text", "One."), ("text", "Two.")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    first = [{"role": "user", "content": "first"}]
    reply = await complete(model, first)
    for path in (tmp_path / "cc" / "sessions").glob("*.json"):
        path.unlink()
    second = first + [{"role": "assistant", "content": reply.content}, {"role": "user", "content": "second"}]
    again = await complete(model, second)
    assert again.raw["claude_code"]["mode"] == "seeded"
    prompt = fake.turns[1]["prompt"]
    assert prompt.startswith("<conversation-so-far>\n[user]\nfirst\n\n[assistant]\nOne.\n</conversation-so-far>")
    assert prompt.endswith("second")


async def test_a_session_file_claude_deleted_is_reseeded_in_the_same_request(tmp_path):
    fake = FakeClaude([("text", "One."), cc.ClaudeSDKError(
        "Claude Code returned an error result: No conversation found with session ID: x"),
        ("text", "Two.")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    first = [{"role": "user", "content": "first"}]
    reply = await complete(model, first)
    second = first + [{"role": "assistant", "content": reply.content}, {"role": "user", "content": "second"}]
    again = await complete(model, second)
    assert again.content == "Two." and again.raw["claude_code"]["mode"] == "reseeded"
    assert [t["resume"] for t in fake.turns] == [None, "session-1", None]
    assert fake.turns[2]["prompt"].endswith("second")


async def test_a_failed_turn_drops_the_record_so_the_retry_seeds(tmp_path):
    fake = FakeClaude([("text", "One."), RuntimeError("cli crashed"), ("text", "Two.")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    first = [{"role": "user", "content": "first"}]
    reply = await complete(model, first)
    second = first + [{"role": "assistant", "content": reply.content}, {"role": "user", "content": "second"}]
    with pytest.raises(RuntimeError):
        await complete(model, second)
    again = await complete(model, second)
    assert again.raw["claude_code"]["mode"] == "seeded"


async def test_conversations_keep_separate_sessions(tmp_path):
    fake = FakeClaude([("text", "A1"), ("text", "B1"), ("text", "A2")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    a = [{"role": "user", "content": "a"}]
    await complete(model, a, conversation="A")
    await complete(model, [{"role": "user", "content": "b"}], conversation="B")
    await complete(model, a + [{"role": "assistant", "content": "A1"}, {"role": "user", "content": "a2"}],
                   conversation="A")
    assert [t["resume"] for t in fake.turns] == [None, None, "session-1"]
    assert fake.turns[0]["options"].cwd != fake.turns[1]["options"].cwd


def test_resume_plan_rules():
    history = [{"role": "user", "content": "q"},
               {"role": "assistant", "content": "", "tool_calls": [
                   {"id": "toolu_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "toolu_1", "content": "9 units"},
               {"role": "user", "content": "and red?"}]
    from perennial_agent.claude_code import _digest, _Segment
    segment = _Segment("s", _digest(history[:1]), 1, "", ["toolu_1"], "default")
    plan = resume_plan(segment, history)
    assert plan is not None and plan.prompt is None
    assert plan.results == {"toolu_1": [{"type": "text", "text": (
        "9 units\n\n[Message received while the tool ran]\n\nand red?")}]}
    other = [*history[:2], {"role": "tool", "tool_call_id": "toolu_2", "content": "x"}]
    assert resume_plan(segment, other) is None, "a result for another call is not this session's"
    assert resume_plan(segment, history[:2]) is None, "nothing new to send"
    assert seed_prompt([{"role": "user", "content": "only"}]) == [{"type": "text", "text": "only"}]


# -- tool calls ------------------------------------------------------------------------

async def test_every_call_of_a_reply_is_returned_and_answered_in_the_same_process(tmp_path):
    fake = FakeClaude([("calls", [("lookup", {"product": "gears"}), ("lookup", {"product": "bolts"})]),
                       ("text", "12 gears, 3 bolts.")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    history = [{"role": "user", "content": "gears and bolts?"}]
    reply = await complete(model, history, tools=TOOLS)
    assert reply.finish_reason == "tool_calls"
    assert [(c["id"], json.loads(c["function"]["arguments"])) for c in reply.tool_calls] == [
        ("toolu_001", {"product": "gears"}), ("toolu_002", {"product": "bolts"})]
    history += [{"role": "assistant", "content": "", "tool_calls": reply.tool_calls},
                {"role": "tool", "tool_call_id": "toolu_001", "content": "12"},
                {"role": "tool", "tool_call_id": "toolu_002", "content": "3"}]
    final = await complete(model, history, tools=TOOLS)
    assert final.content == "12 gears, 3 bolts." and final.raw["claude_code"]["mode"] == "continued"
    assert len(fake.turns) == 1 and fake.turns[0]["results"] == ["12", "3"]
    assert not model._live, "a finished reply releases its process"


async def test_a_changed_tool_list_reopens_the_process(tmp_path):
    fake = FakeClaude([("call", "lookup", {"product": "gears"}), ("text", "12 gears.")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    history = [{"role": "user", "content": "gears?"}]
    reply = await complete(model, history, tools=TOOLS)
    history += [{"role": "assistant", "content": "", "tool_calls": reply.tool_calls},
                {"role": "tool", "tool_call_id": "toolu_001", "content": "12"}]
    added = [*TOOLS, {"type": "function", "function": {
        "name": "search", "description": "Search.", "parameters": {"type": "object"}}}]
    final = await complete(model, history, tools=added)
    assert final.content == "12 gears." and final.raw["claude_code"]["mode"] == "reseeded"
    assert TOOL_PREFIX + "search" in fake.turns[1]["options"].allowed_tools
    assert "[result of call toolu_001]\n12" in fake.turns[1]["prompt"]
    assert not model._live, "the process with the old tools is closed"


async def test_results_for_a_process_that_is_gone_seed_a_new_session(tmp_path):
    fake = FakeClaude([("call", "lookup", {"product": "gears"}), ("text", "12 gears.")])
    history = [{"role": "user", "content": "gears?"}]
    first = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    reply = await complete(first, history, tools=TOOLS)
    await first.close()  # the process ends, as on a restart
    history += [{"role": "assistant", "content": "", "tool_calls": reply.tool_calls},
                {"role": "tool", "tool_call_id": "toolu_001", "content": "12"}]
    again = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    final = await complete(again, history, tools=TOOLS)
    assert final.raw["claude_code"]["mode"] == "reseeded" and fake.turns[1]["resume"] is None
    assert "[result of call toolu_001]\n12" in fake.turns[1]["prompt"]


async def test_a_process_waiting_longer_than_hold_seconds_is_stopped(tmp_path):
    fake = FakeClaude([("call", "lookup", {"product": "gears"}), ("text", "unused")])
    model = ClaudeCodeModel(endpoint(tmp_path, hold_seconds=0.05), runner=fake)
    await complete(model, [{"role": "user", "content": "gears?"}], tools=TOOLS)
    (process,) = model._live.values()
    await asyncio.sleep(0.2)
    assert not model._live and not process.alive


async def test_parallel_calls_run_as_one_batch_through_the_sdk(config, tmp_path):
    from perennial_agent import ToolSpec
    fake = FakeClaude([("calls", [("stock", {"product": "gears"}), ("stock", {"product": "bolts"})]),
                       ("text", "15 in all.")])
    started: list[str] = []
    both = asyncio.Event()

    async def stock(arguments, context):
        # Returns only once both calls are running: a sequential round would time out.
        started.append(arguments["product"])
        if len(started) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 10)
        return {"gears": "12", "bolts": "3"}[arguments["product"]]

    tool = ToolSpec(name="stock", description="Units in stock.", handler=stock, parallel_safe=True,
                    arguments={"type": "object", "properties": {"product": {"type": "string"}},
                               "required": ["product"]})
    sdk, _ = sdk_with(config, tmp_path, fake, tools=[tool])
    async with sdk:
        result = await sdk.as_owner("me").run("c", "Stock of gears and bolts?", request_id="r1")
        messages = await sdk.store.read_messages("c")
    assert result.status == "completed" and result.content == "15 in all."
    assert sorted(started) == ["bolts", "gears"], "Perennial ran both calls of the reply together"
    assert len(fake.turns) == 1 and sorted(fake.turns[0]["results"]) == ["12", "3"]
    assert len(messages[1].tool_calls) == 2


# -- background jobs that finish later --------------------------------------------------
# Claude Code cannot take a tool call it did not make, so a finished job reaches it as
# Perennial's text notice; Claude then reads the result with background_jobs.

def detached_report(release: asyncio.Event):
    from perennial_agent import ToolSpec

    async def report(arguments, context):
        await release.wait()
        return "payload-report: 42 pages"
    return ToolSpec(name="report", description="Write the report.", arguments=SlowArgs,
                    handler=report, background_supported=True)


def read_the_job(record) -> tuple:
    """Claude's reply to a notice: read the job it names."""
    sent = "\n".join([record["prompt"] if isinstance(record["prompt"], str) else "",
                      *record["results"]])
    (code,) = re.findall(r"Background job (\w+) \(report\) finished with state completed", sent)
    return ("call", "background_jobs", {"action": "status", "ids": [code]})


def answer_with_the_payload(record) -> tuple:
    (payload,) = re.findall(r"payload-report: \d+ pages", record["results"][-1])
    return ("text", f"The report is done ({payload}).")


async def job_done(sdk) -> bool:
    jobs = (await sdk.store.list_jobs("c", view="all", limit=10))[0]
    return bool(jobs) and jobs[0]["state"] == "completed"


async def test_a_job_finishing_while_the_conversation_is_idle_wakes_it_and_resumes_the_session(
        config, tmp_path):
    release = asyncio.Event()
    fake = FakeClaude([("call", "report", {"label": "q3", "execution_mode": "detached"}),
                       ("text", "I started the report."),
                       read_the_job, answer_with_the_payload])
    sdk, _ = sdk_with(async_config(config), tmp_path, fake, tools=[detached_report(release)])
    async with sdk:
        first = await sdk.as_owner("me").run("c", "Write the report.", request_id="r1")
        assert first.status == "completed" and first.content == "I started the report."
        release.set()

        async def woken():
            messages = await sdk.store.read_messages("c")
            done = messages[-1].role == "assistant" and "The report is done" in messages[-1].content
            return messages if done else None
        messages = await until(woken, timeout=20)
    assert messages, "the finished job woke the conversation"
    assert messages[-1].content == "The report is done (payload-report: 42 pages)."
    first_process, wake = fake.turns
    assert first_process["resume"] is None and wake["resume"] == "session-1"
    assert "finished with state completed" in wake["prompt"]
    assert "payload-report" not in wake["prompt"], "the notice names the job, not its result"
    assert "payload-report: 42 pages" in wake["results"][0], "background_jobs read the result"
    modes = [m.raw["claude_code"]["mode"] for m in messages if "claude_code" in m.raw]
    assert modes == ["seeded", "continued", "resumed", "continued"]


async def test_a_job_finishing_during_another_tool_call_reaches_the_open_process(config, tmp_path):
    release = asyncio.Event()
    holder: dict = {}

    async def check_mail(arguments, context):
        # The detached report finishes while this call runs.
        release.set()
        assert await until(lambda: job_done(holder["sdk"]), timeout=10)
        return "no new mail"

    fake = FakeClaude([("call", "report", {"label": "q3", "execution_mode": "detached"}),
                       ("call", "check_mail", {}),
                       read_the_job, answer_with_the_payload])
    from perennial_agent import ToolSpec
    mail = ToolSpec(name="check_mail", description="Check mail.", handler=check_mail,
                    arguments={"type": "object", "properties": {}})
    sdk, _ = sdk_with(async_config(config), tmp_path, fake,
                      tools=[detached_report(release), mail])
    holder["sdk"] = sdk
    async with sdk:
        result = await sdk.as_owner("me").run("c", "Write the report, then check mail.",
                                              request_id="r1")
        messages = await sdk.store.read_messages("c")
    assert result.status == "completed"
    assert result.content == "The report is done (payload-report: 42 pages)."
    (only,) = fake.turns  # one CLI process from start to finish
    mail_result = only["results"][1]
    assert mail_result.startswith("no new mail")
    assert "[Message received while the tool ran]" in mail_result
    assert "finished with state completed" in mail_result
    assert "payload-report: 42 pages" in only["results"][2], "background_jobs read the result"
    assert not [m for m in messages if m.raw.get("sdk_generated") == "background_wake"]
    modes = [m.raw["claude_code"]["mode"] for m in messages if "claude_code" in m.raw]
    assert modes == ["seeded", "continued", "continued", "continued"]


async def test_only_the_requests_tools_are_passed(tmp_path):
    fake = FakeClaude([("text", "ok")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    await complete(model, [{"role": "user", "content": "hi"}], tools=TOOLS)
    options = fake.turns[0]["options"]
    assert options.tools == [] and options.strict_mcp_config is True
    assert options.setting_sources == [] and options.permission_mode == "dontAsk"
    assert options.allowed_tools == ["mcp__perennial__lookup"]
    assert list(options.mcp_servers) == ["perennial"]
    assert options.env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    for hidden in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN"):
        assert options.env[hidden] == ""
    assert json.loads(options.settings) == {"autoCompactEnabled": False, "cleanupPeriodDays": 3650}


async def test_an_offered_tool_we_did_not_pass_fails_the_generation(tmp_path):
    fake = FakeClaude([("text", "ok")], offered_extra=["mcp__claude_ai_Google_Drive__search"])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    with pytest.raises(ToolIsolationError, match="Google_Drive"):
        await complete(model, [{"role": "user", "content": "hi"}], tools=TOOLS)


async def test_an_attempted_foreign_tool_is_denied_and_fails_the_generation(tmp_path):
    fake = FakeClaude([("foreign", "mcp__claude_ai_Claude_Docs__delete")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    with pytest.raises(ToolIsolationError, match="Claude_Docs__delete"):
        await complete(model, [{"role": "user", "content": "hi"}], tools=TOOLS)


# -- summaries, usage, limits, errors --------------------------------------------------

async def test_a_summary_is_a_one_shot_call_without_tools_or_session(tmp_path):
    fake = FakeClaude([("text", "<summary>done</summary>")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    reply = await complete(model, [{"role": "system", "content": "Summarize."},
                                   {"role": "user", "content": "history"}],
                           kind="summary", tools=TOOLS, summarizing=True)
    options = fake.turns[0]["options"]
    assert reply.content == "<summary>done</summary>"
    assert options.allowed_tools == [] and options.mcp_servers == {}
    assert options.extra_args == {"no-session-persistence": None} and options.resume is None
    assert reply.raw["claude_code"]["mode"] == "one_shot"
    assert not list((tmp_path / "cc").glob("sessions/*.json"))


async def test_usage_reports_the_real_context_of_the_last_call(tmp_path):
    fake = FakeClaude([("text", "Answer.")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    reply = await complete(model, [{"role": "user", "content": "hi"}])
    assert reply.usage == {"prompt_tokens": 115, "completion_tokens": 7, "total_tokens": 122,
                           "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10}


# -- images and documents --------------------------------------------------------------

PNG = "data:image/png;base64,iVBORw0KGgo="
PDF = "data:application/pdf;base64,JVBERi0xLjQ="


def image(url=PNG):
    return {"type": "image_url", "image_url": {"url": url}}


def test_images_and_pdfs_become_claude_blocks_and_the_rest_stays_a_marker():
    prompt = seed_prompt([{"role": "user", "content": [
        {"type": "text", "text": "Compare these."}, image(),
        {"type": "file", "file": {"filename": "spec.pdf", "file_data": PDF}},
        image("data:image/bmp;base64,Qk0="), image("https://example.test/a.png")]}])
    assert prompt == [
        {"type": "text", "text": "Compare these."},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
        {"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                        "data": "JVBERi0xLjQ="}, "title": "spec.pdf"},
        {"type": "text", "text": "[image]"},
        {"type": "image", "source": {"type": "url", "url": "https://example.test/a.png"}}]


async def test_a_run_with_an_image_and_a_pdf_sends_them_to_claude(config, tmp_path):
    from perennial_agent import Attachment, AttachmentConfig
    fake = FakeClaude([("text", "A chart and a spec.")])
    claude = endpoint(tmp_path).model_copy(update={
        "input_modalities": frozenset({"text", "image", "document"})})
    model = ClaudeCodeModel(claude, runner=fake)
    config = config.model_copy(update={"model": claude, "attachments": AttachmentConfig(
        enabled=True, directory=str(tmp_path / "attachments"))})
    png = b"\x89PNG\r\n\x1a\n" + b"x" * 64
    pdf = b"%PDF-1.7\n" + b"pdf" * 10
    async with AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                        token_counter=TestCounter()) as sdk:
        result = await sdk.as_owner("me").run("c", "What are these?", attachments=[
            Attachment(png, "image/png", "chart.png"), Attachment(pdf, "application/pdf", "spec.pdf")])
    assert result.status == "completed"
    blocks = fake.turns[0]["prompt"]
    assert [b["type"] for b in blocks] == ["text", "image", "document"]
    assert blocks[0]["text"].endswith("What are these?")
    assert blocks[1]["source"]["media_type"] == "image/png"
    assert blocks[2]["title"] == "spec.pdf"


def test_a_seeded_session_keeps_earlier_images_in_place():
    prompt = seed_prompt([
        {"role": "user", "content": [{"type": "text", "text": "Look:"}, image()]},
        {"role": "assistant", "content": "A red square."},
        {"role": "user", "content": "And now?"}])
    assert [b["type"] for b in prompt] == ["text", "image", "text"]
    assert prompt[0]["text"] == "<conversation-so-far>\n[user]\nLook:"
    assert prompt[2]["text"].startswith("[assistant]\nA red square.\n</conversation-so-far>")
    assert prompt[2]["text"].endswith("And now?")


async def test_a_new_image_resumes_the_session_and_a_changed_one_reseeds(tmp_path):
    fake = FakeClaude([("text", "Red."), ("text", "Blue."), ("text", "Green.")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    first = [{"role": "user", "content": [{"type": "text", "text": "Colour?"}, image()]}]
    await complete(model, first)
    second = [*first, {"role": "assistant", "content": "Red."},
              {"role": "user", "content": [image("data:image/png;base64,AAAA")]}]
    await complete(model, second)
    assert fake.turns[1]["resume"] == "session-1"
    assert fake.turns[1]["prompt"] == [{"type": "image", "source": {
        "type": "base64", "media_type": "image/png", "data": "AAAA"}}]
    changed = [{"role": "user", "content": [{"type": "text", "text": "Colour?"},
                                            image("data:image/png;base64,BBBB")]}, *second[1:]]
    changed.append({"role": "assistant", "content": "Blue."})
    changed.append({"role": "user", "content": "Again?"})
    await complete(model, changed)
    assert fake.turns[2]["resume"] is None, "a different earlier image is a different conversation"


def test_a_tool_result_with_an_image_reaches_claude_as_mcp_image_content():
    history = [{"role": "user", "content": "Snapshot?"},
               {"role": "assistant", "content": "", "tool_calls": [
                   {"id": "toolu_1", "type": "function", "function": {"name": "snap", "arguments": "{}"}}]},
               {"role": "tool", "tool_call_id": "toolu_1", "content": [
                   {"type": "text", "text": "Taken."}, image()]}]
    from perennial_agent.claude_code import _digest, _Segment
    segment = _Segment("s", _digest(history[:1]), 1, "", ["toolu_1"], "default")
    plan = resume_plan(segment, history)
    assert plan is not None and plan.results == {"toolu_1": [
        {"type": "text", "text": "Taken."},
        {"type": "image", "data": "iVBORw0KGgo=", "mimeType": "image/png"}]}


async def test_base64_media_does_not_calibrate_the_counter(tmp_path):
    fake = FakeClaude([("text", "Red.")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    big = "data:image/png;base64," + "A" * 400_000
    await complete(model, [{"role": "user", "content": [{"type": "text", "text": "word " * 40},
                                                         image(big)]}])
    assert model.token_counter.scale > 0.2, "the estimate counted the placeholder, not the bytes"


# -- token counting --------------------------------------------------------------------

def test_the_calibrated_counter_scales_the_byte_estimate_by_reported_usage(tmp_path):
    path = tmp_path / "calibration.json"
    counter = CalibratedTokenCounter(path)
    messages = [{"role": "user", "content": "word " * 2000}]
    estimate = ConservativeTokenCounter().count(messages)
    assert counter.count(messages) == estimate  # nothing observed: the byte estimate
    counter.observe(messages, None, estimate // 4)
    expected = estimate * min(1.0, 1.15 * (estimate // 4) / estimate)
    assert counter.count(messages) == pytest.approx(expected, abs=1)
    # Kept across restarts.
    assert CalibratedTokenCounter(path).count(messages) == counter.count(messages)
    # Never above the byte estimate, never below the floor.
    counter.observe(messages, None, estimate * 10)
    assert counter.count(messages) <= estimate
    tiny = CalibratedTokenCounter(tmp_path / "tiny.json")
    tiny.observe(messages, None, 1)
    assert tiny.scale == CalibratedTokenCounter.FLOOR


def test_the_scale_follows_the_last_samples_only(tmp_path):
    counter = CalibratedTokenCounter(tmp_path / "calibration.json")
    messages = [{"role": "user", "content": "x" * 4000}]
    estimate = ConservativeTokenCounter().count(messages)
    counter.observe(messages, None, estimate)
    for _ in range(CalibratedTokenCounter.SAMPLES):
        counter.observe(messages, None, estimate // 3)
    assert counter.scale == pytest.approx(1.15 * (estimate // 3) / estimate)


async def test_each_reply_calibrates_the_models_counter(tmp_path):
    fake = FakeClaude([("text", "Answer.")])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    messages = [{"role": "user", "content": "word " * 40}]
    await complete(model, messages)
    estimate = ConservativeTokenCounter().count(messages)
    assert 0.2 < 1.15 * 115 / estimate < 1  # reported: 115 tokens (see USAGE)
    assert model.token_counter.scale == pytest.approx(1.15 * 115 / estimate)
    assert (tmp_path / "cc" / "calibration.json").exists()


def test_the_sdk_counts_with_the_models_counter_only_when_every_endpoint_is_claude_code(
        config, tmp_path):
    model = ClaudeCodeModel(endpoint(tmp_path), runner=FakeClaude([]))
    claude = config.model_copy(update={"model": endpoint(tmp_path)})
    sdk = AgentSDK(claude, model=model, embedder=FakeEmbedder(), index=FakeIndex())
    assert sdk.counter.counter is model.token_counter
    mixed = claude.model_copy(update={"model_fallbacks": (config.model,)})
    sdk = AgentSDK(mixed, model=model, embedder=FakeEmbedder(), index=FakeIndex())
    assert isinstance(sdk.counter.counter, ConservativeTokenCounter)


async def test_a_rejected_rate_limit_defers_until_the_reset(tmp_path):
    rate = cc.RateLimitInfo("rejected", resets_at=int(time.time()) + 3600, rate_limit_type="seven_day")
    fake = FakeClaude([], rate=rate, error="rate_limit")
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    with pytest.raises(GenerationDeferred) as deferred:
        await complete(model, [{"role": "user", "content": "hi"}])
    assert deferred.value.reason == "provider_usage_limit"
    assert deferred.value.retry_after_seconds == 900, "capped at the probe interval"


async def test_a_signed_out_cli_is_an_authentication_error(tmp_path):
    fake = FakeClaude([], error="authentication_failed")
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    with pytest.raises(ProviderError) as error:
        await complete(model, [{"role": "user", "content": "hi"}])
    assert error.value.status_code == 401 and "claude-code login" in str(error.value)


# -- configuration ---------------------------------------------------------------------

def test_configuration_rules(tmp_path):
    assert isinstance(build_chat_model(endpoint(tmp_path)), ClaudeCodeModel)
    with pytest.raises(ValueError, match="apply only"):
        EndpointConfig(claude_code=ClaudeCodeSettings())
    with pytest.raises(ValueError, match="not api_key"):
        EndpointConfig(api_style="claude_code", api_key="sk-test")
    EndpointConfig(api_style="claude_code", input_modalities=frozenset({"text", "image", "document"}))
    with pytest.raises(ValueError):
        ClaudeCodeSettings(auto_compact_window=200_000)  # Claude's compaction is always off
    from perennial_agent import EmbeddingConfig
    with pytest.raises(ValueError, match="no embeddings"):
        EmbeddingConfig(api_style="claude_code")


def test_every_auth_mode_uses_the_backends_own_config_folder(tmp_path, monkeypatch):
    from pathlib import Path

    from perennial_agent.claude_code import cli_environment
    from perennial_agent.errors import ConfigurationError
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "inherited")
    login = cli_environment(ClaudeCodeSettings(config_dir=str(tmp_path / "app")))
    assert login["CLAUDE_CONFIG_DIR"] == str((tmp_path / "app").resolve())
    assert login["CLAUDE_CODE_OAUTH_TOKEN"] == ""  # the app's sign-in, not an inherited token
    default = Path(ClaudeCodeSettings().config_dir).expanduser()
    assert default == Path.home() / ".perennial" / "claude-code" != Path.home() / ".claude"
    environment = ClaudeCodeSettings(auth="environment", config_dir=str(tmp_path / "app"))
    env = cli_environment(environment)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env and env["CLAUDE_CONFIG_DIR"] == login["CLAUDE_CONFIG_DIR"]
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    with pytest.raises(ConfigurationError, match="CLAUDE_CODE_OAUTH_TOKEN"):
        cli_environment(environment)
    # The sign-in commands create the credential, so they run without one.
    keyring = ClaudeCodeSettings(auth="keyring", config_dir=str(tmp_path / "app"))
    assert cli_environment(keyring, credential=False)["CLAUDE_CODE_OAUTH_TOKEN"] == ""


async def test_the_backends_folders_are_ignored_by_git(tmp_path):
    """Sign-in (config_dir) and sessions, replies and calibration (data_dir) never reach
    a project's repository, wherever the folders are put."""
    from perennial_agent.claude_code import cli_environment
    model = ClaudeCodeModel(endpoint(tmp_path, config_dir=str(tmp_path / "repo" / "signin")),
                            runner=FakeClaude([("text", "hi")]))
    cli_environment(model.settings)
    for folder in (tmp_path / "cc", tmp_path / "repo" / "signin"):
        assert (folder / ".gitignore").read_text(encoding="utf-8").splitlines()[-1] == "*"
    existing = tmp_path / "mine"
    existing.mkdir()
    cli_environment(ClaudeCodeSettings(config_dir=str(existing)))
    assert not (existing / ".gitignore").exists(), "a folder that already exists is left alone"
