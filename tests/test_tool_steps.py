"""Tool steps: the model's reason for each call reaches users, never a tool."""
from __future__ import annotations

import json

import pytest
from pydantic import BaseModel
from sqlalchemy import select

from perennial_agent import Completion, ConfigurationError, Timelines, ToolResult, ToolSpec
from perennial_agent import schema as s
from perennial_agent.steps import REASON_FIELD, clean, take_reason
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import events_of, make_sdk


@pytest.mark.parametrize("raw,expected", [
    ("find the build log", "find the build log"),
    ("I'm calling run_command to build the image", "build the image"),
    ("to check the deploy", "check the deploy"),
    ("line\nbreak‮and\x07bell", "line break and bell"),
    ("", None), ("   ", None), (42, None), (None, None),
])
def test_reasons_are_cleaned(raw, expected):
    assert clean(raw) == expected


def test_a_reason_is_taken_out_of_the_arguments():
    arguments, reason = take_reason(json.dumps({"command": "ls", REASON_FIELD: "x" * 500}))
    assert json.loads(arguments) == {"command": "ls"} and len(reason) == 120
    assert take_reason('{"command": "ls"}') == ('{"command": "ls"}', None)
    assert take_reason("not json") == ("not json", None)


async def test_the_reason_reaches_the_user_and_never_the_tool(config):
    seen = []

    async def execute(arguments, context):
        seen.append(arguments)
        return ToolResult("refused", is_error=True) if arguments["command"] == "deploy" else "built"
    model = ScriptedModel([
        tool_completion("run_command", {"command": "build", REASON_FIELD: "build the image you asked for"}, "a"),
        tool_completion("run_command", {"command": "deploy"}, "b"),
        Completion("Built; the deploy was refused.")])
    async with make_sdk(config, model, run_command=execute) as sdk:
        result = await sdk.as_owner("test-owner").run("c", "build and deploy")
        assert result.content == "Built; the deploy was refused."
        schemas = {t["function"]["name"]: t for t in model.calls[0]["tools"]}
        parameters = schemas["run_command"]["function"]["parameters"]
        assert REASON_FIELD in parameters["properties"] and REASON_FIELD in parameters["required"]
        assert [a["command"] for a in seen] == ["build", "deploy"] and all(REASON_FIELD not in a for a in seen)
        stored = await sdk.store.call(lambda c: [tuple(r) for r in c.execute(select(
            s.tool_executions.c.arguments, s.tool_executions.c.step_reason).order_by(
            s.tool_executions.c.assistant_message_id))], write=False)
        assert [json.loads(a) for a, _ in stored] == [{"command": "build"}, {"command": "deploy"}]
        requested = [e.data for e in await events_of(sdk, "c") if e.kind == "tool.requested"]
        assert [e["reason"] for e in requested] == ["build the image you asked for", None]
        beats = await Timelines(sdk.store).as_owner("test-owner").beats(
            (await sdk.store.conversation("c"))["timeline_id"])
        assert [b.actor_type for b in beats] == ["user", "model"]
        answer = beats[-1]
        assert answer.text == "Built; the deploy was refused."
        assert answer.parts[-1].data == {"steps": [
            {"tool": "run_command", "kind": "command", "reason": "build the image you asked for",
             "state": "done"},
            {"tool": "run_command", "kind": "command", "reason": None, "state": "failed"}]}


async def test_an_answer_without_tools_has_no_steps(config):
    async with make_sdk(config, ScriptedModel([Completion("hello")])) as sdk:
        await sdk.as_owner("test-owner").run("c", "hi")
        beats = await Timelines(sdk.store).as_owner("test-owner").beats(
            (await sdk.store.conversation("c"))["timeline_id"])
        assert [p.type for p in beats[-1].parts] == ["text"]


async def test_reasons_can_be_turned_off_and_a_tool_cannot_take_the_name(config):
    off = config.model_copy(update={"agent": config.agent.model_copy(update={"tool_reasons": False})})
    async with make_sdk(off, ScriptedModel([]), run_command=lambda a, c: "x") as sdk:
        assert all(REASON_FIELD not in t["function"].get("parameters", {}).get("properties", {})
                   for t in sdk.tool_schemas)

    class Clashing(BaseModel):
        perennial_step_reason: str

    async def handler(arguments, controller):
        return "x"
    spec = ToolSpec(name="clash", description="d", arguments=Clashing, handler=handler)
    with pytest.raises(ConfigurationError, match="reserved"):
        make_sdk(config, ScriptedModel([]), tools=[spec])
