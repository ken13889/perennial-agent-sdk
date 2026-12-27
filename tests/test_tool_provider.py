"""Tools that come and go while the SDK runs (``AgentSDK(tool_provider=)``)."""
from __future__ import annotations

import asyncio

import pytest
from pydantic import BaseModel

from perennial_agent import Completion, ToolResult, ToolSpec
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import callback_hooks, events_of, make_sdk
from tests.test_async_jobs import async_config, until

OWNER = "test-owner"


class Text(BaseModel):
    text: str


def spec(name: str, ran: list | None = None, **extra) -> ToolSpec:
    async def handler(arguments, controller):
        if ran is not None:
            ran.append((name, arguments["text"]))
        return ToolResult(f"{name}:{arguments['text']}")
    return ToolSpec(name, f"The {name} tool.", Text, handler, **extra)


class Provider:
    def __init__(self, *specs: ToolSpec) -> None:
        self.specs = list(specs)
        self.asked: list = []

    async def __call__(self, turn):
        self.asked.append(turn)
        return list(self.specs)


def offered(model, index: int) -> set[str]:
    return {t["function"]["name"] for t in model.calls[index]["tools"]}


def results(model, index: int = -1) -> list[str]:
    return [m["content"] for m in model.calls[index]["messages"] if m["role"] == "tool"]


def sdk_for(config, model, provider, **extra):
    return make_sdk(config, model, default_tools=frozenset(), tool_provider=provider, **extra)


async def test_a_tool_added_between_turns_is_in_the_next_request(config):
    provider, ran = Provider(), []
    model = ScriptedModel([Completion("hi"), tool_completion("search", {"text": "x"}),
                           Completion("done"), Completion("bye")])
    async with sdk_for(config, model, provider, tools=[spec("fixed")]) as sdk:
        fingerprint = sdk.profile_fingerprint
        mine = sdk.as_owner(OWNER)
        await mine.run("c", "one")
        provider.specs.append(spec("search", ran))
        assert (await mine.run("c", "two")).content == "done"
        provider.specs.clear()
        await mine.run("c", "three")
        assert sdk.profile_fingerprint == fingerprint
        stored = (await sdk.store.conversation("c"))["system_prompt"]
    assert "search" not in offered(model, 0) and "search" in offered(model, 1)
    assert "search" not in offered(model, 3) and "fixed" in offered(model, 3)
    assert ran == [("search", "x")] and results(model, 2) == ["search:x"]
    assert "also exposed now: search." in model.calls[1]["messages"][0]["content"]
    assert "search" not in stored, "the stored prompt names the profile's tools only"
    assert provider.asked[0].conversation_id == "c" and provider.asked[0].owner_id == OWNER


async def test_a_tool_added_by_a_call_is_offered_in_the_same_run(config):
    provider = Provider()

    async def connect(arguments, controller):
        provider.specs.append(spec("search"))
        return "connected"
    model = ScriptedModel([tool_completion("connect", {"text": "s"}, "a"),
                           tool_completion("search", {"text": "x"}, "b"), Completion("done")])
    async with sdk_for(config, model, provider,
                       tools=[ToolSpec("connect", "Connect.", Text, connect)]) as sdk:
        assert (await sdk.as_owner(OWNER).run("c", "go")).content == "done"
    assert "search" not in offered(model, 0) and "search" in offered(model, 1)
    assert results(model)[-1] == "search:x"


async def test_a_pending_call_to_a_withdrawn_tool_is_refused(config):
    ran: list = []
    provider = Provider(spec("search", ran))

    class Withdraws(ScriptedModel):
        async def complete(self, *args, **kwargs):
            answer = await super().complete(*args, **kwargs)
            provider.specs.clear()
            return answer
    model = Withdraws([tool_completion("search", {"text": "x"}), Completion("ok")])
    async with sdk_for(config, model, provider) as sdk:
        assert (await sdk.as_owner(OWNER).run("c", "go")).content == "ok"
    assert ran == [] and "not available" in results(model)[0]


async def test_each_conversation_has_its_own_tools(config):
    async def provide(turn):
        return [spec("only_" + turn.conversation_id)]
    model = ScriptedModel([Completion("1"), Completion("2"),
                           tool_completion("only_a", {"text": "x"}), Completion("3")])
    async with make_sdk(config, model, default_tools=frozenset(), tool_provider=provide) as sdk:
        mine = sdk.as_owner(OWNER)
        await mine.run("a", "x")
        await mine.run("b", "x")
        await mine.run("b", "again")
    assert "only_a" in offered(model, 0) and "only_b" not in offered(model, 0)
    assert "only_b" in offered(model, 1) and "only_a" not in offered(model, 1)
    assert "not available" in results(model)[0], "another conversation's tool cannot be called"


async def test_the_new_definition_validates_the_arguments(config):
    class Number(BaseModel):
        n: int

    async def handler(arguments, controller):
        return str(arguments["n"] + 1)
    provider = Provider(spec("t"))
    model = ScriptedModel([Completion("hi"), tool_completion("t", {"n": 1}), Completion("done")])
    async with sdk_for(config, model, provider) as sdk:
        await sdk.as_owner(OWNER).run("c", "one")
        provider.specs = [ToolSpec("t", "Now a number.", Number, handler)]
        await sdk.as_owner(OWNER).run("c", "two")
    assert results(model) == ["2"]


async def test_events_and_hooks_know_a_provided_tool(config):
    seen: list = []

    async def after(payload):
        seen.append((payload.request.tool_name, payload.request.kind, payload.request.tags))
    provider = Provider(spec("search", kind="search", tags=frozenset({"mcp"})))
    model = ScriptedModel([tool_completion("search", {"text": "x"}), Completion("done")])
    async with sdk_for(config, model, provider, tool_hooks=callback_hooks(after=after)) as sdk:
        await sdk.as_owner(OWNER).run("c", "go")
        requested = [e for e in await events_of(sdk, "c") if e.kind == "tool.requested"]
    assert requested[0].data["kind"] == "search" and requested[0].data["card"] == "search"
    assert seen == [("search", "search", frozenset({"mcp"}))]


async def test_a_background_call_is_delivered_after_the_tool_is_gone(config):
    gate = asyncio.Event()

    async def slow(arguments, controller):
        await gate.wait()
        return "slow result"
    provider = Provider(ToolSpec("slow", "Slow.", Text, slow))
    model = ScriptedModel([
        tool_completion("slow", {"text": "x", "execution_mode": "background"}),
        Completion("waiting"), Completion("got it"), Completion("got it")])
    async with sdk_for(async_config(config), model, provider) as sdk:
        mine = sdk.as_owner(OWNER)
        await mine.run("c", "go")
        provider.specs.clear()
        gate.set()

        async def delivered():
            return any("slow result" in str(m["content"]) for m in model.calls[-1]["messages"])
        await until(delivered)


async def test_recovery_asks_the_provider(config):
    from perennial_agent.errors import RecoveryTargetUnavailable
    provider = Provider(spec("search"))
    model = ScriptedModel([tool_completion("search", {"text": "x"}), Completion("done")])
    async with sdk_for(config, model, provider) as sdk:
        await sdk.as_owner(OWNER).run("c", "go")
        row = await sdk.store.call(lambda c: dict(c.exec_driver_sql(
            "select id from async_jobs").mappings().one()), write=False)
        job = await sdk.store.execution_job(row["id"])
    async with sdk_for(config, ScriptedModel([]), provider) as other:
        assert (await other._recovery_target(job)).tool_name == "search"
        provider.specs.clear()
        assert await other._recovery_target(job) is None

        async def broken(turn):
            raise RuntimeError("host down")
        other.tool_provider = broken
        with pytest.raises(RecoveryTargetUnavailable):
            await other._recovery_target(job)


@pytest.mark.parametrize("specs, error", [
    ([spec("fixed")], ValueError), (["fixed"], TypeError),
    ([spec("a"), spec("a")], ValueError)])
async def test_an_invalid_answer_fails_the_run(config, specs, error):
    async with sdk_for(config, ScriptedModel([]), Provider(*specs), tools=[spec("fixed")]) as sdk:
        with pytest.raises(error):
            await sdk.as_owner(OWNER).run("c", "go")


async def test_without_a_provider_the_fingerprint_is_unchanged(config):
    plain = make_sdk(config, ScriptedModel([]))
    provided = make_sdk(config, ScriptedModel([]), tool_provider=Provider())
    assert plain.profile_fingerprint != provided.profile_fingerprint
    with pytest.raises(TypeError):
        make_sdk(config, ScriptedModel([]), tool_provider="no")
