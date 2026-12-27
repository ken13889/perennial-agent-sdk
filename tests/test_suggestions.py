"""``suggest_tool_or_skill``: what it accepts, what it stores and who can read it."""
from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from perennial_agent import (
    Completion,
    ExecutionIdentity,
    SkillSpec,
    SuggestionConfig,
    ToolContext,
    ToolSpec,
    UnknownSuggestion,
)
from perennial_agent import schema as s
from perennial_agent.suggestions import normalize_skill_path
from tests.helpers import ScriptedModel, tool_completion
from tests.orch import events_of, make_sdk

OWNER = "test-owner"
TOOL = "suggest_tool_or_skill"
SCHEMA = {"type": "object", "properties": {"paths": {"type": "array", "items": {"type": "string"}}},
          "required": ["paths"], "additionalProperties": False}
IDENTITY = ExecutionIdentity(agent_id="builder", project_id="p1", agent_profile_revision="7")


def arguments(**changes):
    return {"kind": "tool", "name": "merge_pdfs", "description": "Merge PDF files into one.",
            "problem": "Merging takes six run_command calls.", "input_schema": SCHEMA,
            "implementation": "Appends the pages in order and returns the new path.", **changes}


def full(**changes):
    """As the tool receives them: every optional argument present."""
    return {"code": None, "code_language": None, "skill_path": None, **arguments(**changes)}


def context(key="k1", *, conversation="c", run="r1", owner=OWNER):
    return ToolContext(conversation_id=conversation, run_id=run, message_id=1, call_id=key,
                       idempotency_key=key, owner_id=owner, identity=IDENTITY)


def suggesting(config, model=None, *, skill_groups=(), max_per_run=5, **kwargs):
    return make_sdk(config, model or ScriptedModel([]), suggestions=SuggestionConfig(
        enabled=True, skill_groups=skill_groups, max_per_run=max_per_run), **kwargs)


async def conversation(sdk, name="c", owner=OWNER):
    await sdk.as_owner(owner).create_conversation(name, identity=IDENTITY)


async def count(sdk) -> int:
    return await sdk.store.call(lambda c: c.scalar(
        select(func.count()).select_from(s.tool_suggestions)), write=False)


async def test_off_by_default_and_off_changes_nothing(config):
    plain = make_sdk(config, ScriptedModel([]))
    off = make_sdk(config, ScriptedModel([]), suggestions=SuggestionConfig(enabled=False, max_per_run=9))
    on = suggesting(config)
    by_config = make_sdk(config.model_copy(update={"suggestions": SuggestionConfig(enabled=True)}),
                         ScriptedModel([]))
    try:
        assert TOOL not in plain.registry and TOOL not in plain._system_prompt()
        assert off.profile_fingerprint == plain.profile_fingerprint != on.profile_fingerprint
        assert TOOL in on.registry and TOOL in on._system_prompt()
        assert by_config.profile_fingerprint == on.profile_fingerprint
    finally:
        for sdk in (plain, off, on, by_config):
            await sdk.store.close()


async def test_a_run_records_the_suggestion_and_goes_on(config):
    model = ScriptedModel([tool_completion(TOOL, arguments(code="def merge(paths): ...",
                                                          code_language="python")),
                           Completion("done with run_command")])
    async with suggesting(config, model, partition="builder-1") as sdk:
        mine = sdk.as_owner(OWNER)
        result = await mine.run("c", "merge these", identity=IDENTITY)
        assert result.status == "completed" and result.content == "done with run_command"
        row, = await mine.list_tool_suggestions()
        saved = await mine.read_tool_suggestion(row["id"])
        events = [e for e in await events_of(sdk, "c") if e.kind == "tool.suggested"]
    assert "input_schema" not in row and "code" not in row
    assert saved["input_schema"] == SCHEMA and saved["code_language"] == "python"
    assert (saved["agent_id"], saved["project_id"], saved["agent_profile_revision"],
            saved["partition"], saved["run_id"]) == ("builder", "p1", "7", "builder-1", result.run_id)
    assert "run_command" in saved["available_tools"] and TOOL not in saved["available_tools"]
    assert "execution_key" not in saved and saved["skill_path"] is None
    assert [e.data for e in events] == [{"suggestion_id": row["id"], "kind": "tool"}]
    reply = [m for m in model.calls[1]["messages"] if m["role"] == "tool"][-1]["content"]
    assert row["id"] in reply and "not available now" in reply


@pytest.mark.parametrize("changes, says", [
    ({"name": "merge pdfs"}, "letters, digits"),
    ({"name": "run_command"}, "already have a tool"),
    ({"implementation": None}, "implementation, code or both"),
    ({"code_language": "python"}, "needs code"),
    ({"skill_path": "office"}, "only for a skill"),
    ({"input_schema": {}}, "must describe an object"),
    ({"input_schema": {"type": "object", "properties": {"a": {"type": "strin"}}}}, "properties/a/type"),
    ({"input_schema": {"type": "object", "description": "x" * 60_000}}, "longer than"),
    ({"input_schema": {"type": "object", "maxProperties": float("inf")}}, "finite numbers"),
    ({"input_schema": {"type": "object", "description": "\ud800"}}, "valid Unicode"),
    ({"input_schema": {"type": "object", "$schema": 5}}, "$schema must be"),
    ({"problem": "a\0b"}, "NUL"),
])
async def test_a_bad_call_is_refused_with_a_reason_and_writes_nothing(config, changes, says):
    async with suggesting(config) as sdk:
        await conversation(sdk)
        result = await sdk.suggestions.call(context(), full(**changes))
        assert result.is_error and says in result.content
        assert await count(sdk) == 0


async def test_code_that_mentions_a_nul_escape_is_accepted(config):
    async with suggesting(config) as sdk:
        await conversation(sdk)
        assert not (await sdk.suggestions.call(
            context(), full(code='text.replace("\\u0000", "")'))).is_error


async def test_skill_path_is_needed_only_when_skills_are_installed(config):
    skill = full(kind="skill", name="Quarterly report")
    async with suggesting(config, partition="none") as sdk:
        await conversation(sdk)
        assert not (await sdk.suggestions.call(context(), skill)).is_error
        assert (await sdk.as_owner(OWNER).list_tool_suggestions())[0]["skill_path"] is None
    async with suggesting(config, partition="some", skills=[
            SkillSpec("lint", handler=lambda a, c: "ok")]) as sdk:
        await conversation(sdk, "d")
        refused = await sdk.suggestions.call(context("k2", conversation="d"), skill)
        assert refused.is_error and "Skills are installed" in refused.content
        taken = await sdk.suggestions.call(context("k3", conversation="d"), {**skill, "name": "lint"})
        assert taken.is_error and "already have a skill" in taken.content
        ok = await sdk.suggestions.call(context("k4", conversation="d"),
                                        {**skill, "skill_path": "/skills/office/"})
        assert not ok.is_error
        row = (await sdk.as_owner(OWNER).list_tool_suggestions(conversation_id="d"))[0]
        assert row["skill_path"] == "office"
        assert (await sdk.as_owner(OWNER).read_tool_suggestion(row["id"]))["available_skills"] == ["lint"]


async def test_declared_groups_bound_the_path_and_are_shown_to_the_model(config):
    skill = full(kind="skill", name="report")
    async with suggesting(config, skill_groups=("office", "data/sql")) as sdk:
        schema = next(t for t in sdk.tool_schemas if t["function"]["name"] == TOOL)
        assert "office, data/sql" in schema["function"]["parameters"]["properties"]["skill_path"]["description"]
        await conversation(sdk)
        for key, path, accepted in (("a", None, False), ("b", "data", False), ("c", "officer", False),
                                    ("d", "../office", False), ("e", "data/sql/reports", True)):
            result = await sdk.suggestions.call(context(key), {**skill, "skill_path": path})
            assert result.is_error is not accepted, path
            assert accepted or "office, data/sql" in result.content


@pytest.mark.parametrize("path, expected", [
    ("office", "office"), ("/skills", "."), ("/skills/a/b/", "a/b"), (".", "."), ("/etc", None),
    ("a/../b", None), ("a//b", None), ("a\\b", None), ("C:/x", None), ("a\nb", None),
    ("/skills2/a", None), ("/", None)])
def test_skill_paths_stay_inside_the_directory(path, expected):
    assert normalize_skill_path(path, "/skills") == expected


@pytest.mark.parametrize("groups", [("a", "a"), ("../a",), ("/a",), (".",), ("",), ("a/",)])
def test_bad_groups_are_refused_at_configuration(groups):
    with pytest.raises(ValidationError):
        SuggestionConfig(skill_groups=groups)


async def test_the_same_call_twice_writes_one_row_and_a_run_has_a_limit(config):
    async with suggesting(config, max_per_run=2) as sdk:
        await conversation(sdk)
        first = await sdk.suggestions.call(context("same"), full())
        assert await sdk.suggestions.call(context("same"), full()) == first
        assert not (await sdk.suggestions.call(context("two"), full())).is_error
        over = await sdk.suggestions.call(context("three"), full())
        assert over.is_error and "the most allowed" in over.content
        assert await sdk.suggestions.call(context("same"), full()) == first, "a replay is no new one"
        assert not (await sdk.suggestions.call(context("four", run="r2"), full())).is_error
        assert await count(sdk) == 3


async def test_owners_read_their_own_across_agent_profiles_in_pages(config):
    for number, partition in enumerate(("agent-a", "agent-b")):
        async with suggesting(config, partition=partition) as sdk:
            await conversation(sdk, partition)
            for i in range(2):
                await sdk.suggestions.call(context(f"{number}{i}", conversation=partition),
                                           full(name=f"tool_{number}{i}"))
    # Another agent, with the tool off, still reads what was stored.
    async with make_sdk(config, ScriptedModel([]), partition="reader") as sdk:
        mine = sdk.as_owner(OWNER)
        names, after = [], None
        while page := await mine.list_tool_suggestions(after=after, limit=3):
            names += [row["name"] for row in page]
            after = page[-1]["id"]
        assert names == ["tool_11", "tool_10", "tool_01", "tool_00"]
        assert await mine.list_tool_suggestions(kind="skill") == []
        assert len(await mine.list_tool_suggestions(conversation_id="agent-a")) == 2
        assert len(await mine.list_tool_suggestions(agent_id="builder", project_id="p1", run_id="r1")) == 4
        other = sdk.as_owner("someone-else")
        assert await other.list_tool_suggestions() == []
        for call in (other.read_tool_suggestion(after), other.list_tool_suggestions(after=after),
                     mine.read_tool_suggestion("missing")):
            with pytest.raises(UnknownSuggestion):
                await call


async def test_deleting_a_conversation_deletes_its_suggestions_only(config):
    async with suggesting(config) as sdk:
        for name in ("c", "d"):
            await conversation(sdk, name)
            await sdk.suggestions.call(context(name, conversation=name), full(name=f"tool_{name}"))
        await sdk.as_owner(OWNER).delete_conversation("c")
        assert [r["name"] for r in await sdk.as_owner(OWNER).list_tool_suggestions()] == ["tool_d"]


async def test_the_name_is_reserved():
    with pytest.raises(ValueError, match="reserved"):
        ToolSpec(TOOL, "x", SCHEMA, lambda a, c: "x")


async def test_wrongly_typed_arguments_never_reach_the_store(config):
    model = ScriptedModel([tool_completion(TOOL, arguments(kind="plugin"), "a"),
                           tool_completion(TOOL, arguments(input_schema="none"), "b"),
                           Completion("ok")])
    async with suggesting(config, model) as sdk:
        assert (await sdk.as_owner(OWNER).run("c", "go")).status == "completed"
        assert await count(sdk) == 0
    replies = [m["content"] for m in model.calls[2]["messages"] if m["role"] == "tool"]
    assert "kind" in replies[0] and "input_schema" in replies[1]


async def test_the_stored_schema_is_plain_json(config):
    async with suggesting(config) as sdk:
        await conversation(sdk)
        await sdk.suggestions.call(context(), full())
        mine = sdk.as_owner(OWNER)
        saved = await mine.read_tool_suggestion((await mine.list_tool_suggestions())[0]["id"])
        assert json.loads(json.dumps(saved)) == saved
