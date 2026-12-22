"""Display and cards: what a UI is told about a tool and about one reply."""
from __future__ import annotations

import json

import pytest
from pydantic import BaseModel

from perennial_agent import Completion, Timelines, ToolDisplay, ToolResult, ToolSpec
from perennial_agent.config import AsyncToolConfig
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import events_of, make_sdk


class Job(BaseModel):
    title: str


def task_spec(handler, **extra) -> ToolSpec:
    return ToolSpec("delegate", "Hand work to a child agent.", Job, handler, kind="task",
                    tags=frozenset({"delegation"}), **extra)


# ---- validation ------------------------------------------------------------------------ #

def test_a_card_is_validated_and_copied():
    card = {"kind": "task", "id": "t-1", "status": "running", "title": "Build it"}
    result = ToolResult("ok", card=card)
    assert result.card == card and result.card is not card
    assert ToolResult("ok").card is None


@pytest.mark.parametrize("card", [
    "task", [], {}, {"kind": "Task"}, {"kind": 3}, {"kind": "t", "extra": "x"},
    {"kind": "t", "id": "x" * 129}, {"kind": "t", "status": "x" * 33},
    {"kind": "t", "title": "x" * 201}, {"kind": "t", "title": 5},
])
def test_a_bad_card_is_refused(card):
    with pytest.raises(ValueError):
        ToolResult("ok", card=card)


def test_a_card_is_limited_to_one_kilobyte():
    ToolResult("ok", card={"kind": "t", "id": "i" * 128, "status": "s" * 32, "title": "t" * 200})
    with pytest.raises(ValueError, match="1024"):
        # Escaped control characters make the JSON longer than the fields are.
        ToolResult("ok", card={"kind": "t", "id": "\x00" * 128, "title": "\x00" * 200})


def test_display_and_kind_are_validated():
    assert ToolDisplay().card == "tool"
    with pytest.raises(ValueError):
        ToolDisplay(card="Not A Slug")
    with pytest.raises(ValueError):
        ToolDisplay(label="x" * 61)
    with pytest.raises(ValueError):
        ToolSpec("x", "d", Job, lambda *a: "x", kind="Bad Kind")
    with pytest.raises(TypeError):
        ToolSpec("x", "d", Job, lambda *a: "x", display="task")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        ToolSpec("x", "d", Job, lambda *a: "x", tags=frozenset({"Bad Tag"}))
    spec = ToolSpec("x", "d", Job, lambda *a: "x", tags={"a"})  # type: ignore[arg-type]
    assert spec.tags == frozenset({"a"})


# ---- events and steps ------------------------------------------------------------------- #

async def test_requested_and_completed_events_carry_family_kind_and_card(config):
    async def handler(arguments, controller):
        return ToolResult("started", card={"kind": "task", "id": "t-9", "status": "running",
                                           "title": arguments["title"]})
    model = ScriptedModel([tool_completion("delegate", {"title": "Review"}, "d1"),
                           tool_completion("run_command", {"command": "ls"}, "d2"),
                           Completion("done")])
    spec = ToolSpec("delegate", "Hand work over.", Job, handler, kind="task",
                    display=ToolDisplay("task", "Child agent"))
    async def run_command(arguments, context):
        return "ok"
    async with make_sdk(config, model, tools=[spec], run_command=run_command) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
        events = await events_of(sdk, "c")
        requested = [e.data for e in events if e.kind == "tool.requested"]
        completed = [e.data for e in events if e.kind == "tool.completed"]
        beats = await Timelines(sdk.store).as_owner("test-owner").beats(
            (await sdk.store.conversation("c"))["timeline_id"])
        reply = next(m for m in await sdk.store.read_messages("c") if m.name == "delegate")
    assert [(r["name"], r["family"], r["kind"], r["card"]) for r in requested] == [
        ("delegate", "executor", "task", "task"), ("run_command", "executor", "command", "command")]
    assert requested[0]["label"] == "Child agent" and "label" not in requested[1]
    assert completed[0]["card"] == {"kind": "task", "id": "t-9", "status": "running", "title": "Review"}
    assert "card" not in completed[1]
    assert json.loads(json.dumps(reply.raw))["card"]["id"] == "t-9"
    assert "t-9" not in reply.content, "the card is never shown to the model"
    assert beats[-1].parts[-1].data == {"steps": [
        {"tool": "delegate", "kind": "task", "reason": None, "state": "done",
         "card": {"kind": "task", "id": "t-9", "status": "running", "title": "Review"}},
        {"tool": "run_command", "kind": "command", "reason": None, "state": "done"}]}


async def test_a_card_on_an_error_result_reaches_the_failed_event(config):
    async def handler(arguments, controller):
        return ToolResult("boom", True, card={"kind": "task", "status": "failed"})
    model = ScriptedModel([tool_completion("delegate", {"title": "x"}, "d1"), Completion("done")])
    async with make_sdk(config, model, tools=[task_spec(handler)]) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
        failed = [e.data for e in await events_of(sdk, "c") if e.kind == "tool.failed"]
    assert failed[0]["card"] == {"kind": "task", "status": "failed"}


async def test_a_card_survives_a_supervised_background_run(config):
    async def handler(arguments, controller):
        return ToolResult("finished", card={"kind": "task", "status": "done"})
    supervised = config.model_copy(update={"async_tools": AsyncToolConfig(enabled=True)})
    model = ScriptedModel([tool_completion("delegate", {"title": "x"}, "d1"), Completion("done")])
    async with make_sdk(supervised, model, tools=[task_spec(handler)]) as sdk:
        await sdk.as_owner("test-owner").run("c", "go")
        completed = [e.data for e in await events_of(sdk, "c") if e.kind == "tool.completed"]
    assert completed[0]["card"] == {"kind": "task", "status": "done"}


async def test_builtin_tools_have_display_cards(config):
    async with make_sdk(config, ScriptedModel([]), run_command=lambda a, c: "ok",
                        execute_skill=lambda a, c: "ok") as sdk:
        cards = {d.name: d.display.card for d in sdk.registry}
    assert cards == {"search_history": "history", "read_history": "history",
                     "read_tool_result": "result", "run_command": "command",
                     "execute_skill": "skill"}


async def test_a_task_spec_shows_a_task_card_and_changes_the_profile(config):
    async def handler(arguments, controller):
        return "x"
    plain = ToolSpec("delegate", "Hand work over.", Job, handler)
    a = make_sdk(config, ScriptedModel([]), tools=[plain])
    b = make_sdk(config, ScriptedModel([]), tools=[task_spec(handler)])
    try:
        definition = b.registry.get("delegate")
        assert definition is not None
        assert (definition.kind, definition.display.card, definition.tags) == (
            "task", "task", frozenset({"delegation"}))
        assert a.registry.get("delegate").display.card == "tool"  # type: ignore[union-attr]
        assert a.profile_fingerprint != b.profile_fingerprint
    finally:
        await a.store.close()
        await b.store.close()


def test_task_tool_is_a_delegation_tool_with_a_task_card():
    from pydantic import BaseModel

    from perennial_agent import task_tool
    from perennial_agent.tool_registry import builtin_definitions

    class Args(BaseModel):
        task: str

    class Adapter:
        name = "child"

        async def start(self, arguments, controller): ...

        async def status(self, operation): ...

    adapter = Adapter()
    spec = task_tool("review", "delegate a review", Args, adapter=adapter,  # type: ignore[arg-type]
                     max_launches=3)
    assert (spec.kind, spec.display.card, spec.tags, spec.handler, spec.max_launches) == (
        "task", "task", frozenset({"delegation"}), None, 3)
    (definition,) = [d for d in builtin_definitions(
        default_tools=frozenset(), tool_specs=[spec], parallel_safe_callbacks=frozenset(),
        job_tools_enabled=False, allow_model_cancel=True) if d.name == "review"]
    assert definition.kind == "task" and definition.display.card == "task"
