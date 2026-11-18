"""Context-resilience regressions for plan_fix3 (C01-C07).

Every test here fails on the audited baseline for a specific, named reason. The fake
model below enforces a simulated server window on *every* request, agent and summary,
because the audit's main point is that a scripted one-time overflow proves a control-flow
branch rather than recovery: a recovery that resends the identical request, or that
overflows the summary it just built, must fail here instead of passing silently.
"""
from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from continuum_agent import AgentSDK, AsyncToolConfig, Completion, ToolResult
from continuum_agent import schema as s
from continuum_agent.compaction import Compactor, summary_source
from continuum_agent.context import ContextBudgetPolicy, Projection, RequestProfile
from continuum_agent.errors import ProviderContextOverflow
from continuum_agent.types import Message, json_text
from tests.helpers import (
    SUMMARY,
    FakeEmbedder,
    FakeIndex,
    ScriptedModel,
    tool_completion,
)


class LinearCounter:
    """Four characters per token, so a test can predict a request's size.

    ``TestCounter`` adds a per-message term that makes exact arithmetic awkward; the
    recovery tests need to know whether a specific request is over a specific limit.
    """

    def count(self, messages: list[dict], tools: list[dict] | None = None) -> int:
        total = sum(len(json_text(message)) for message in messages) // 4
        return total + len(json_text(tools or [])) // 8


class MeteredModel:
    """A model double that rejects any request larger than a simulated server window."""

    def __init__(self, replies: list[object], *, limit_agent: int,
                 limit_summary: int | None = None) -> None:
        self.replies = list(replies)
        self.limit_agent = limit_agent
        self.limit_summary = limit_summary
        self.counter = LinearCounter()
        self.accepted: list[dict] = []
        self.rejected: list[dict] = []

    async def complete(self, messages, *, tools=None, max_output_tokens: int,
                       summarizing: bool = False) -> Completion:
        limit = self.limit_summary if summarizing else self.limit_agent
        size = self.counter.count(messages, tools) + max_output_tokens
        record = {"summarizing": summarizing, "size": size, "output": max_output_tokens,
                  "limit": limit, "messages": messages}
        if limit is not None and size > limit:
            self.rejected.append(record)
            raise ProviderContextOverflow("simulated server window exceeded",
                                          limit_tokens=limit, requested_tokens=size)
        self.accepted.append(record)
        if summarizing:
            return Completion(SUMMARY, raw={"content": SUMMARY, "finish_reason": "stop",
                                            "usage": {"completion_tokens": 10}})
        if not self.replies:
            raise AssertionError("unexpected model request: no scripted reply remains")
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply  # type: ignore[return-value]


def sdk_for(config, model, counter=None, **kwargs):
    return AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                    token_counter=counter or LinearCounter(), **kwargs)


def sized(config, *, window: int, output: int = 1000, summary: int = 2000,
          recovery_attempts: int = 6, **extra):
    """A config whose numbers make the request sizes in these tests predictable."""
    agent = config.agent.model_copy(update={
        "context_window": window, "max_output_tokens": output,
        "summary_output_tokens": summary, "safety_tokens": 100,
        "context_recovery_attempts": recovery_attempts, **extra,
    })
    return config.model_copy(update={"agent": agent})


def bulk(tag: str, chars: int = 11200) -> str:
    return (tag + " ") * (chars // (len(tag) + 1))


# -- C01: an overstated configured window ---------------------------------- #
async def test_overstated_window_recovers_with_a_smaller_request(config):
    """50k configured against a 6k server must recover, not fail.

    This is the audit's reproduction: the configured window is only arithmetically
    validated, so it can describe more capacity than the endpoint enforces. Recovery has
    to learn a smaller target from the rejection and retry a materially smaller request.
    """
    tuned = sized(config, window=50000)
    model = MeteredModel([
        tool_completion("run_command", {"command": "one"}, "a"),
        tool_completion("run_command", {"command": "two"}, "b"),
        Completion("recovered"),
    ], limit_agent=6000, limit_summary=6000)
    executions = 0

    async def execute(arguments, context):
        nonlocal executions
        executions += 1
        return bulk("payload")

    async with sdk_for(tuned, model, run_command=execute) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "Implement the task")
        assert result.status == "completed", (result.status, result.reason)
        assert result.content == "recovered"
        # Recovery happened, and every accepted request genuinely fit the server.
        assert model.rejected, "the simulated server never rejected anything"
        assert all(item["size"] <= item["limit"] for item in model.accepted)
        # Only agent requests must shrink monotonically; summary and agent budgets are
        # independent by design.
        agent_rejections = [item["size"] for item in model.rejected
                            if not item["summarizing"]]
        assert agent_rejections == sorted(agent_rejections, reverse=True)
        policy = await sdk._context_policy("c")
        assert policy.window("agent") < 50000, "the rejection taught nothing"
        # No side effect is repeated while recovering: the tool ran exactly twice.
        assert executions == 2


async def test_learned_window_is_persisted_and_survives_restart(config):
    """A restart must not re-learn the same rejection from scratch."""
    tuned = sized(config, window=50000)
    model = MeteredModel([
        tool_completion("run_command", {"command": "one"}, "a"),
        tool_completion("run_command", {"command": "two"}, "b"),
        Completion("recovered"),
    ], limit_agent=6000, limit_summary=6000)

    async def execute(arguments, context):
        return bulk("payload")

    async with sdk_for(tuned, model, run_command=execute) as sdk:
        await sdk.as_owner("test-owner").run("c", "Implement the task")
        learned = (await sdk._context_policy("c")).window("agent")
        rows = await sdk.store.load_context_checkpoints("c")
        assert rows and min(int(row["window"]) for row in rows) < 50000
    assert learned < 50000

    # A fresh SDK process, same database.
    model2 = MeteredModel([Completion("second")], limit_agent=6000, limit_summary=6000)
    async with sdk_for(tuned, model2, run_command=execute) as sdk:
        policy = await sdk._context_policy("c")
        assert policy.window("agent") == learned, (
            "a checkpoint older than the memory window must be adopted on restart")


async def test_stale_checkpoint_is_ignored(config):
    """Capacity can be corrected on the server, so a learned target must expire."""
    tuned = sized(config, window=50000)
    model = MeteredModel([Completion("x")], limit_agent=6000, limit_summary=6000)
    async with sdk_for(tuned, model) as sdk:
        await sdk.store.create_conversation("c", sdk._system_prompt(), owner_id="test-owner")
        lease = await sdk.store.acquire("run:c", 30)
        assert lease is not None
        await sdk.store.save_context_checkpoint(lease, "c", {
            "profile_key": (await sdk._context_policy("c")).profile.key, "kind": "agent",
            "window": 4000, "overflowed": True, "observations": 3,
            "estimated_input": 10, "requested_output": 10, "summary_id": None,
            "summary_through": 0, "usage": {}})
        await sdk.store.release(lease)
        # Pretend it was written a long time ago. `Store.call` runs a synchronous
        # callable inside the transaction, so this must not be a coroutine.
        await sdk.store.call(lambda conn: conn.exec_driver_sql(
            "UPDATE context_checkpoints SET updated_at = 0"))
        sdk._budgets.clear()
        policy = await sdk._context_policy("c")
        assert policy.window("agent") == 50000


async def test_budget_cache_evicts_the_least_recently_used_conversation(config):
    """A conversation that is still being touched must outlive older idle ones."""
    model = MeteredModel([Completion("x")], limit_agent=6000, limit_summary=6000)
    async with sdk_for(sized(config, window=50000), model) as sdk:
        async def no_checkpoints(*args, **kwargs):
            return []

        # Only the cache behaviour is under test; skip 500+ database round trips.
        sdk.store.load_context_checkpoints = no_checkpoints  # type: ignore[method-assign]
        sdk._budgets.clear()
        first = await sdk._context_policy("a")
        second = await sdk._context_policy("b")
        for index in range(510):
            await sdk._context_policy(f"filler-{index}")
        assert len(sdk._budgets) == 512
        # Touching "a" makes "b" the least recently used; FIFO would evict "a" instead.
        assert await sdk._context_policy("a") is first
        await sdk._context_policy("overflow")
        assert len(sdk._budgets) == 512
        assert "b" not in sdk._budgets
        assert await sdk._context_policy("a") is first
        assert await sdk._context_policy("b") is not second


# -- C01/C02: independent agent and summary budgets ------------------------ #
async def test_summary_overflow_shrinks_the_summary_budget_not_the_agent_one(config):
    """A summary that does not fit must retry smaller, independently.

    The audit's C01 table shows both summary modes overflowing at the configured budget
    while the agent request had already been accepted. A single shared budget cannot
    express that, which is why the two kinds are tracked separately.
    """
    tuned = sized(config, window=50000)
    model = MeteredModel([
        tool_completion("run_command", {"command": "one"}, "a"),
        tool_completion("run_command", {"command": "two"}, "b"),
        ProviderContextOverflow("agent request rejected"),
        Completion("done"),
    ], limit_agent=6000, limit_summary=4000)

    async def execute(arguments, context):
        return bulk("payload")

    async with sdk_for(tuned, model, run_command=execute) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "Implement the task")
        assert result.status == "completed"
        policy = await sdk._context_policy("c")
        # The summary had its own ceiling and shrank on its own evidence.
        assert policy.window("summary") < 50000, "the summary budget never adapted"
        assert any(item["summarizing"] for item in model.rejected)
        assert all(item["size"] <= item["limit"] for item in model.accepted)


async def test_overflow_after_reactive_compaction_still_recovers(config):
    """A rejection *after* a reactive compaction must not be unrecoverable.

    The baseline's ``if compacted: raise`` turned the first rejection into a failed run,
    because by then the cursor had advanced and no legal boundary remained.
    """
    from continuum_agent import ToolResultConfig
    tuned = sized(config, window=50000, max_tool_context_chars=100000)
    tuned = tuned.model_copy(update={"tool_results": ToolResultConfig(inline_max_chars=100000)})
    model = MeteredModel([
        tool_completion("run_command", {"command": "one"}, "a"),
        tool_completion("run_command", {"command": "two"}, "b"),
        ProviderContextOverflow("server template larger than estimated"),
        Completion("recovered after compaction"),
    ], limit_agent=20000, limit_summary=20000)

    async def execute(arguments, context):
        return bulk("payload", 20000)

    async with sdk_for(tuned, model, run_command=execute) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "Implement the task")
        assert result.status == "completed", (result.status, result.reason)
        assert (await sdk.as_owner("test-owner").status("c"))["summary_until"] > 0
        assert result.content == "recovered after compaction"


async def test_overflow_immediately_after_proactive_compaction(config):
    """Proactive compaction, then a rejection: recovery must refine, not give up."""
    tuned = sized(config, window=40000, recovery_attempts=8)
    # A low ratio makes the second round trigger proactive compaction.
    tuned = tuned.model_copy(update={"agent": tuned.agent.model_copy(
        update={"compaction_ratio": 0.3})})
    model = MeteredModel([
        tool_completion("run_command", {"command": "one"}, "a"),
        tool_completion("run_command", {"command": "two"}, "b"),
        ProviderContextOverflow("rejected right after compaction"),
        Completion("finished"),
    ], limit_agent=12000, limit_summary=12000)

    async def execute(arguments, context):
        return bulk("payload", 9000)

    async with sdk_for(tuned, model, run_command=execute) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "Implement the task")
        assert result.status == "completed", (result.status, result.reason)
        assert result.content == "finished"
        events = [event async for event in sdk.as_owner("test-owner").events("c", follow=False)]
        kinds = [event.kind for event in events]
        assert "context_overflow" in kinds
        assert "compaction_completed" in kinds


async def test_a_checkpoint_from_another_endpoint_is_not_adopted(config):
    """Capacity belongs to (endpoint, model, tokenizer, template), not to a conversation.

    Applying one model's rejection to another model would silently shrink requests that
    were never rejected. The profile key is what prevents that contamination.
    """
    tuned = sized(config, window=50000)
    model = MeteredModel([Completion("x")], limit_agent=6000, limit_summary=6000)
    async with sdk_for(tuned, model) as sdk:
        await sdk.store.create_conversation("c", sdk._system_prompt(), owner_id="test-owner")
        mine = (await sdk._context_policy("c")).profile.key
        other = RequestProfile("https://api.example.com/v1", "another-model",
                               "other-counter", "chat").key
        assert mine != other
        lease = await sdk.store.acquire("run:c", 30)
        assert lease is not None
        await sdk.store.save_context_checkpoint(lease, "c", {
            "profile_key": other, "kind": "agent", "window": 3000,
            "overflowed": True, "observations": 5, "estimated_input": 10,
            "requested_output": 10, "summary_id": None, "summary_through": 0, "usage": {}})
        await sdk.store.release(lease)
        sdk._budgets.clear()
        assert (await sdk._context_policy("c")).window("agent") == 50000


# -- C04: the newest round too large -------------------------------------- #
async def test_oversized_latest_tool_result_uses_a_smaller_preview(config):
    """A single large result must be representable without touching the transcript."""
    tuned = sized(config, window=8000)
    big = bulk("huge", 40000)
    model = MeteredModel([
        tool_completion("run_command", {"command": "one"}, "a"),
        Completion("done"),
    ], limit_agent=6000, limit_summary=6000)

    async def execute(arguments, context):
        return big

    async with sdk_for(tuned, model, run_command=execute) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "Implement the task")
        assert result.status == "completed", (result.status, result.reason)
        messages = await sdk.store.read_messages("c")
        stored = next(json.loads(m.content) for m in messages if m.role == "tool")
        assert stored["type"] == "stored_tool_result"
        blob = await sdk.tool_results.read("c", result_id=stored["result_id"])
        assert not blob.is_error
        accepted = [item for item in model.accepted if not item["summarizing"]]
        rendered = json_text(accepted[-1]["messages"])
        assert "stored_tool_result" in rendered
        assert "read_tool_result" in rendered


async def test_irreducible_system_prompt_pauses_and_names_the_component(config):
    """When nothing can shrink, pause with an actionable reason, never spin."""
    tuned = sized(config, window=6000)
    model = MeteredModel([Completion("never")], limit_agent=6000)
    agent = tuned.agent.model_copy(update={"system_prompt": "policy " * 4000})
    tuned = tuned.model_copy(update={"agent": agent})
    async with sdk_for(tuned, model) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "Implement the task")
        assert result.status == "paused"
        assert result.reason == "context_configuration_required"
        assert model.accepted == [] and model.rejected == []
        events = [event async for event in sdk.as_owner("test-owner").events("c", follow=False)]
        paused = [event for event in events if event.kind == "agent.run.paused"][-1]
        assert paused.data["limiting_component"] == "system_prompt_and_tools"
        assert paused.data["component_tokens"]["retained_messages"] > 0
        # Bounded: a pause is not a retry loop.
        assert len([event for event in events if event.kind == "agent.run.paused"]) == 1


# -- C03: error-shape normalisation --------------------------------------- #
def test_overflow_is_recognised_in_every_supported_shape():
    """`code`, `type`, a nested detail code, and a narrow message match must all work."""
    from continuum_agent.providers import provider_error_from_body

    assert isinstance(provider_error_from_body(
        400, {"error": {"code": "context_length_exceeded"}}), ProviderContextOverflow)
    assert isinstance(provider_error_from_body(
        400, {"error": {"type": "context_window_exceeded"}}), ProviderContextOverflow)
    assert isinstance(provider_error_from_body(
        400, {"error": {"details": {"code": "model_context_window_exceeded"}}}),
        ProviderContextOverflow)
    matched = provider_error_from_body(
        400, {"error": {"message": "This model's maximum context length is 8192 tokens"}})
    assert isinstance(matched, ProviderContextOverflow)
    # Capacity is picked up when the provider states it in a numeric field.
    limited = provider_error_from_body(
        400, {"error": {"code": "context_length_exceeded", "limit": 8192}})
    assert limited is not None and limited.limit_tokens == 8192
    # Everything else keeps its normal handling, and no body is echoed.
    assert provider_error_from_body(401, {"error": {"code": "invalid_api_key"}}) is None
    assert provider_error_from_body(400, {"error": {"code": "invalid_request_error",
                                                    "message": "missing field"}}) is None
    assert provider_error_from_body(429, {}) is None
    assert provider_error_from_body(400, "not json at all") is None
    assert provider_error_from_body(500, [1, 2, 3]) is None


def test_overflow_error_never_carries_the_body():
    from continuum_agent.providers import provider_error_from_body

    error = provider_error_from_body(400, {"error": {
        "code": "context_length_exceeded", "message": "SECRET-PROMPT-TEXT"}})
    assert error is not None
    assert "SECRET-PROMPT-TEXT" not in str(error)


def test_host_supplied_normalizer_is_used_and_can_defer(config):
    """A deployment with an exotic error shape can classify it without forking.

    Returning ``None`` must defer to the built-in rules, so an extension cannot silence a
    normal rejection by accident.
    """
    from continuum_agent.providers import OpenAICompatible

    seen: list[tuple[int, object]] = []

    def custom(status_code: int, body: object):
        seen.append((status_code, body))
        if status_code == 418 and isinstance(body, dict) and body.get("kind") == "too-big":
            return ProviderContextOverflow("custom shape", status_code=status_code,
                                           limit_tokens=4096)
        return None

    adapter = OpenAICompatible(config.model, error_normalizer=custom)
    assert adapter.error_normalizer is custom
    assert adapter.error_normalizer(418, {"kind": "too-big"}).limit_tokens == 4096
    assert adapter.error_normalizer(400, {"error": {"code": "invalid_request_error"}}) is None
    assert len(seen) == 2


# -- C06/C07: capability-aware hints and hidden archives ------------------ #
def test_truncation_hint_matches_the_available_tools():
    hidden = Message("c", 7, "tool", "x" * 5000)
    with_history = hidden.wire(max_tool_chars=100, history_search=True)["content"]
    without_history = hidden.wire(max_tool_chars=100, history_search=False)["content"]
    assert "read_history" in with_history
    assert "read_history" not in without_history
    assert "full transcript retrieval is unavailable" in without_history
    # Both name the permanent row: retention and retrieval are different guarantees.
    assert "7" in with_history and "7" in without_history


async def test_hidden_archive_is_manifested_not_copied_in_full(config):
    """A hidden full-result archive must not inflate a summary request."""
    tuned = sized(config, window=50000)
    async with sdk_for(tuned, ScriptedModel([])) as sdk:
        await sdk.store.create_conversation("c", sdk._system_prompt(), owner_id="test-owner")
        archive = Message("c", 2, "user", "z" * 30000,
                          raw={"sdk_generated": "background_result_archive",
                               "context_hidden": True, "job_id": "j", "digest": "abc123"})
        rendered = summary_source(archive, max_chars=1000)
        assert len(rendered) < 2000, "the archive was copied at full size"
        assert "hidden full-result archive" in rendered
        assert "abc123" in rendered and "30000 chars" in rendered
        # The permanent row is untouched.
        normal = Message("c", 3, "user", "plain")
        assert summary_source(normal, max_chars=1000) == "plain"


def test_simple_summary_does_not_promise_an_unavailable_tool(config):
    """The summarizer must be told the truth about retrieval in this conversation."""
    tuned = sized(config, window=50000)
    compactor = Compactor(store=object(), model=object(), memory=object(),
                          counter=LinearCounter(), config=tuned.agent,
                          events=object(), tool_schemas=[])
    prefix = [Message("c", 1, "user", "task " * 200)]
    enabled = json_text(compactor.simple_prompt(prefix, None, history_search=True))
    disabled = json_text(compactor.simple_prompt(prefix, None, history_search=False))
    assert "read_history" in enabled
    assert "read_history" not in disabled
    assert "History tools are disabled" in disabled


# -- C05: automatic delivery honours the conversation policy --------------- #
async def test_automatic_delivery_compaction_honours_disabled_history(config):
    """Background delivery is a compaction caller too, and used to ignore the policy.

    The baseline counted against the global tool list and compacted without the
    conversation's history flag, so a conversation that had opted out still produced
    index chunks and a summary promising `read_history`.
    """
    tuned = sized(config, window=3000, max_tool_context_chars=12000)
    tuned = tuned.model_copy(update={"async_tools": AsyncToolConfig(
        enabled=True, result_preview_chars=12000, scheduler_poll_seconds=0.01,
        unread_grace_turns=0, execution_timeout_seconds=5, heartbeat_seconds=0.5,
        foreground_yield_after_seconds=0.05, shutdown_grace_seconds=1,
        wait_default_seconds=1, wait_max_seconds=2)})
    model = MeteredModel([], limit_agent=10 ** 9, limit_summary=10 ** 9)
    async with sdk_for(tuned, model) as sdk:
        await sdk.store.create_conversation("c", sdk._system_prompt(False),
                                            history_search=False, owner_id="test-owner")
        lease = await sdk.store.acquire("run:c", 30)
        run = await sdk.store.start_run(lease, "c", "task", "req")
        execution = None
        for ordinal in (1, 2):
            await sdk.store.record_completion(
                lease, "c", run["id"],
                tool_completion("job", {"n": ordinal}, f"call{ordinal}"))
            execution = (await sdk.store.pending_tools(run["id"]))[-1]
            job = await sdk.store.register_execution(
                lease, "c", run_id=run["id"], execution_key=execution["key"],
                tool_name="job", arguments={}, requested_mode="background",
                background_visible=True, timeout_seconds=5)
            claim = await sdk.store.claim_job(job["id"], "owner", 30)
            await sdk.store.settle_job(job["id"], "owner", claim["claim_generation"],
                                       state="completed", content=bulk("result", 6000))
            # The *transcript* must be large as well: a delivery only needs to compact
            # when the surrounding prompt is already pressing against the ceiling.
            await sdk.store.finish_tool(lease, execution["key"],
                                        ToolResult(bulk("output", 12000)))
        await sdk.store.append_message(lease, "c", role="user", content="next " * 400)
        await sdk.store.release(lease)

        captured: dict = {}
        original = sdk.compactor.compact

        async def spy(*args, **kwargs):
            captured.update(kwargs)
            return await original(*args, **kwargs)

        sdk.compactor.compact = spy  # type: ignore[method-assign]
        rows, _ = await sdk.store.list_jobs("c", view="all", limit=10)
        assert len(rows) == 2, f"expected two settled job rows, got {len(rows)}"
        lease = await sdk.store.acquire("run:c", 30)
        await sdk.store.set_run_waiting(lease, run["id"], reason=None, required_jobs=[j["id"] for j in rows])
        await sdk._deliver_background_results(lease, "c", run["id"])
        await sdk.store.release(lease)

        assert captured, "the delivery path never compacted, so this proves nothing"
        assert captured["history_search"] is False
        assert all(schema["function"]["name"] not in {"search_history", "read_history"}
                   for schema in captured["tool_schemas"])
        assert isinstance(captured["projection"], Projection)
        assert sdk.index.points == {}, "a disabled conversation paid for indexing"
        # If the compaction succeeded, its summary must not promise a tool that is not
        # exposed. (It may legitimately fail at this tiny window; the point of this test
        # is what the delivery path *asked* for, which is what the baseline got wrong.)
        conversation = await sdk.store.conversation("c")
        summary = await sdk.store.get_summary(conversation["summary_id"])
        if summary is not None:
            assert "read_history" not in summary["text"]


# -- usage accounting ----------------------------------------------------- #
# -- configuration surface ------------------------------------------------- #
def test_context_environment_values_fail_clearly(monkeypatch):
    """Missing/blank/non-numeric window settings must not surface as `int('')`.

    A blank value is a deployment escaping accident, not an instruction to use zero
    capacity, so it means "absent". A non-numeric value is a configuration error with the
    variable named, which is the difference between a five-second fix and a bisect.
    """
    from continuum_agent import SDKConfig
    from continuum_agent.errors import ConfigurationError

    monkeypatch.delenv("MODEL_CONTEXT_WINDOW", raising=False)
    assert SDKConfig.from_env().agent.context_window == 32768

    monkeypatch.setenv("MODEL_CONTEXT_WINDOW", "   ")
    assert SDKConfig.from_env().agent.context_window == 32768

    monkeypatch.setenv("MODEL_CONTEXT_WINDOW", "lots")
    with pytest.raises(ConfigurationError) as error:
        SDKConfig.from_env()
    assert "MODEL_CONTEXT_WINDOW" in str(error.value)

    monkeypatch.setenv("MODEL_CONTEXT_WINDOW", "0")
    with pytest.raises(ValidationError):
        # Zero capacity is arithmetically impossible, so validation rejects it.
        SDKConfig.from_env()


def test_output_reservation_shrinks_with_the_window(config):
    """The output reservation must leave room inside a shrunk window.

    An output reservation that consumes most of the target makes every retry fail for a
    different reason than the one being recovered from, so the projection derives the
    reservation from the effective window rather than always using the configured one.
    """
    policy = ContextBudgetPolicy(_agent_config(), RequestProfile("http://x", "m"))
    wide = policy.projection("summary")
    assert wide.max_output_tokens == 2000
    for _ in range(policy.config.context_recovery_attempts):
        assert policy.on_overflow("summary", requested_tokens=1) is not None
    narrow = policy.projection("summary")
    assert narrow.window < wide.window
    assert narrow.max_output_tokens <= max(256, narrow.window // 2 - 100)
    assert narrow.input_budget(100) > 0


def test_recovery_never_exceeds_its_attempt_budget():
    """The decrease is bounded: a rejected request cannot become an infinite retry."""
    policy = ContextBudgetPolicy(_agent_config(), RequestProfile("http://x", "m"))
    seen = []
    for _ in range(50):
        projection = policy.on_overflow("agent", limit_tokens=None, requested_tokens=1)
        if projection is None:
            break
        seen.append(projection.window)
    assert len(seen) == policy.config.context_recovery_attempts
    assert seen == sorted(seen, reverse=True)
    assert seen[-1] >= policy.floor


def _agent_config():
    from continuum_agent import AgentConfig

    return AgentConfig(context_window=50000, max_output_tokens=1000,
                       summary_output_tokens=2000, safety_tokens=100)


def test_projection_never_reserves_more_than_half_the_window():
    policy = ContextBudgetPolicy(_agent_config(), RequestProfile("http://x", "m"))
    projection = policy.projection("agent")
    assert projection.window == 50000
    assert projection.input_budget(100) > 0
    tiny = Projection(window=policy.floor, max_output_tokens=policy.floor // 2,
                      max_tool_context_chars=512)
    assert tiny.input_budget(100) > 0


# -- rejection must not acknowledge anything ------------------------------ #
async def test_rejected_request_does_not_acknowledge_a_job_result(config):
    """Coverage is committed with a response, never with a request."""
    tuned = sized(config, window=3000)
    tuned = tuned.model_copy(update={"async_tools": AsyncToolConfig(
        enabled=True, result_preview_chars=300, scheduler_poll_seconds=0.01,
        unread_grace_turns=0, execution_timeout_seconds=5, heartbeat_seconds=0.5,
        foreground_yield_after_seconds=0.05, shutdown_grace_seconds=1,
        wait_default_seconds=1, wait_max_seconds=2)})
    async with sdk_for(tuned, ScriptedModel([])) as sdk:
        await sdk.store.create_conversation("c", sdk._system_prompt(), owner_id="test-owner")
        lease = await sdk.store.acquire("run:c", 30)
        run = await sdk.store.start_run(lease, "c", "task", "req")
        await sdk.store.record_completion(lease, "c", run["id"],
                                         tool_completion("job", {"n": 1}, "call1"))
        execution = (await sdk.store.pending_tools(run["id"]))[-1]
        job = await sdk.store.register_execution(
            lease, "c", run_id=run["id"], execution_key=execution["key"],
            tool_name="job", arguments={}, requested_mode="background",
            background_visible=True, timeout_seconds=5)
        claim = await sdk.store.claim_job(job["id"], "owner", 30)
        await sdk.store.settle_job(job["id"], "owner", claim["claim_generation"],
                                   state="completed", content="payload")
        request_id = await sdk.store.prepare_model_request(
            lease, "c", run["id"], [{"job_id": job["id"], "revision": 1, "start": 0, "end": 7}])
        await sdk.store.discard_model_request(request_id)
        await sdk.store.release(lease)

        current = await sdk.store.get_job("c", job["id"])
        assert current["retrieved_at"] is None
        assert int(current["retrieved_revision"]) == 0
        rows = await sdk.store.call(
            lambda conn: conn.execute(s.model_requests.select()).mappings().all(),
            write=False)
        assert [row["id"] for row in rows] == [], (
            "a rejected request left an intent row behind")
