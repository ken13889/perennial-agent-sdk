"""api_style="claude_code": the Claude Code backend, offline.

``FakeClaude`` plays Claude's side of each CLI start: it reports the offered tools,
calls the adapter's real ``PreToolUse`` hook and MCP handlers, and ends each turn the
way the CLI does (``tool_deferred`` or ``end_turn``). Messages are the SDK's own types.
The live counterpart, against a real subscription, is local_testing/claude_code_live.py.
"""
from __future__ import annotations

import json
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

USAGE = {"input_tokens": 5, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10,
         "output_tokens": 7}


class FakeClaude:
    """Scripted Claude Code sessions. Each script step is one Claude turn:

    ``("text", str)``, ``("call", name, args)``, ``("calls", [(name, args), ...])``,
    ``("foreign", tool_name)``, or an exception to raise.
    """

    def __init__(self, script, *, offered_extra=(), rate=None, error=None):
        self.script = list(script)
        self.offered_extra = list(offered_extra)
        self.rate, self.error = rate, error
        self.turns: list[dict] = []
        self.sessions: dict[str, dict] = {}
        self.ids = 0

    def _id(self) -> str:
        self.ids += 1
        return f"toolu_{self.ids:03d}"

    async def __call__(self, turn):
        options = turn.options
        resume = options.resume
        session_id = resume or f"session-{len(self.sessions) + 1}"
        session = self.sessions.setdefault(session_id, {"pending": None})
        record = {"prompt": turn.prompt, "resume": resume, "results": [], "options": options}
        self.turns.append(record)
        yield cc.SystemMessage("init", {"session_id": session_id,
                                        "tools": list(options.allowed_tools) + self.offered_extra})
        hook = options.hooks["PreToolUse"][0].hooks[0]

        async def decide(name, args, call_id):
            out = await hook({"tool_name": name, "tool_input": args}, call_id, None)
            return out["hookSpecificOutput"]["permissionDecision"]

        if session["pending"] is not None:
            call_id, name, args = session["pending"]
            assert await decide(name, args, call_id) == "allow"
            result = await turn.tools[name].handler(args)
            record["results"].append(result["content"][0]["text"])
            session["pending"] = None
        if self.rate is not None:
            yield cc.RateLimitEvent(self.rate, "rate-uuid", session_id)
        if self.error is not None:
            yield cc.AssistantMessage([cc.TextBlock("API Error")], "claude-test", error=self.error)
            yield cc.ResultMessage("success", 1, 1, True, 1, session_id, result="API Error")
            return
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        kind = step[0]
        deferred = None
        if kind == "text":
            yield cc.AssistantMessage([cc.TextBlock(step[1])], "claude-test", usage=USAGE)
            stop = "end_turn"
        elif kind == "foreign":
            await decide(step[1], {}, self._id())
            yield cc.AssistantMessage([cc.TextBlock("tried")], "claude-test", usage=USAGE)
            stop = "end_turn"
        else:
            calls = [(step[1], step[2])] if kind == "call" else step[1]
            for name, args in calls:
                call_id = self._id()
                full = TOOL_PREFIX + name
                yield cc.AssistantMessage([cc.ToolUseBlock(call_id, full, args)], "claude-test", usage=USAGE)
                assert await decide(full, args, call_id) == "defer"
                deferred = (call_id, full, args)
            # Claude keeps only the last deferred call of a turn.
            session["pending"] = deferred
            stop = "tool_deferred"
        yield cc.ResultMessage(
            "success", 1, 1, False, 1, session_id, stop_reason=stop, usage={"output_tokens": 7},
            total_cost_usd=0.001, uuid=f"result-{len(self.turns)}",
            deferred_tool_use=cc.DeferredToolUse(*deferred) if deferred else None)


def endpoint(tmp_path, **settings) -> EndpointConfig:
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

async def test_tool_call_is_deferred_then_resumed_with_perennials_result(config, tmp_path):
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
    first, second = fake.turns
    assert first["resume"] is None and first["prompt"] == "How many files?"
    assert second["resume"] == "session-1" and second["prompt"] is None
    assert second["results"] and "a.txt" in second["results"][0]
    call = messages[1]
    assert call.tool_calls[0]["id"] == "toolu_001"
    assert json.loads(call.tool_calls[0]["function"]["arguments"]) == {"command": "ls"}
    assert call.raw["claude_code"]["mode"] == "seeded"
    assert messages[-1].raw["claude_code"]["mode"] == "resumed"
    assert messages[-1].raw["claude_code"]["session_id"] == "session-1"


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
    segment = _Segment("s", _digest(history[:1]), 1, "", ["toolu_1"], "toolu_1")
    plan = resume_plan(segment, history)
    assert plan is not None and plan.prompt is None
    assert plan.results == {"toolu_1": "9 units\n\n[Message received while the tool ran]\nand red?"}
    other = [*history[:2], {"role": "tool", "tool_call_id": "toolu_2", "content": "x"}]
    assert resume_plan(segment, other) is None, "a result for another call is not this session's"
    assert resume_plan(segment, history[:2]) is None, "nothing new to send"
    assert seed_prompt([{"role": "user", "content": "only"}]) == "only"


# -- tool calls ------------------------------------------------------------------------

async def test_only_the_last_of_several_calls_in_one_turn_is_reported(tmp_path):
    fake = FakeClaude([("calls", [("lookup", {"product": "gears"}), ("lookup", {"product": "bolts"})])])
    model = ClaudeCodeModel(endpoint(tmp_path), runner=fake)
    reply = await complete(model, [{"role": "user", "content": "gears and bolts?"}], tools=TOOLS)
    assert reply.finish_reason == "tool_calls"
    assert [(c["id"], json.loads(c["function"]["arguments"])) for c in reply.tool_calls] == [
        ("toolu_002", {"product": "bolts"})]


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
                           "cache_read_input_tokens": 100}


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
    assert deferred.value.reason == "provider_rate_limited"
    assert 3500 < deferred.value.retry_after_seconds <= 3600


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
    with pytest.raises(ValueError, match="text input only"):
        EndpointConfig(api_style="claude_code", input_modalities=frozenset({"text", "image"}))
    with pytest.raises(ValueError):
        ClaudeCodeSettings(auto_compact_window=200_000)  # Claude's compaction is always off
    from perennial_agent import EmbeddingConfig
    with pytest.raises(ValueError, match="no embeddings"):
        EmbeddingConfig(api_style="claude_code")


def test_token_modes_get_their_own_config_folder(tmp_path, monkeypatch):
    from perennial_agent.claude_code import cli_environment
    from perennial_agent.errors import ConfigurationError
    settings = ClaudeCodeSettings(auth="environment", data_dir=str(tmp_path / "cc"))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    with pytest.raises(ConfigurationError, match="CLAUDE_CODE_OAUTH_TOKEN"):
        cli_environment(settings)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "token-from-setup")
    env = cli_environment(settings)
    assert env["CLAUDE_CONFIG_DIR"].endswith("config") and "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert "CLAUDE_CONFIG_DIR" not in cli_environment(ClaudeCodeSettings())
