"""What the model is shown must not change when the tool registry is refactored.

``tests/contracts/tool_surface.json`` pins, for a matrix of setups, the schemas, the system
prompts, the exposed names and the profile fingerprint. A changed fingerprint would make a
deployed database refuse to start, so a change here is always intentional:

    UPDATE_CONTRACTS=1 python -m pytest tests/test_tool_registry.py
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from pydantic import BaseModel

from perennial_agent import SkillSpec, ToolResult, ToolSpec
from perennial_agent.config import AsyncToolConfig
from tests.helpers import ScriptedModel
from tests.orch import make_sdk

SNAPSHOT = Path(__file__).with_name("contracts") / "tool_surface.json"


class Echo(BaseModel):
    text: str


async def _echo(arguments, controller):
    return ToolResult(arguments["text"])


def _spec(**extra) -> ToolSpec:
    return ToolSpec("echo", "Echo text.", Echo, _echo, **extra)


async def _noop(arguments, context):
    return "ok"


def _setups(config):
    memory_off = config.model_copy(update={"memory": config.memory.model_copy(
        update={"enabled": False})})
    jobs_on = config.model_copy(update={"async_tools": AsyncToolConfig(enabled=True)})
    jobs_off = config.model_copy(update={"async_tools": AsyncToolConfig(
        enabled=True, expose_job_tools=False, default_delivery="manual")})
    no_cancel = config.model_copy(update={"async_tools": AsyncToolConfig(
        enabled=True, allow_model_cancel=False)})
    reasons_off = config.model_copy(update={"agent": config.agent.model_copy(
        update={"tool_reasons": not config.agent.tool_reasons})})
    return {
        "defaults": (config, {}),
        "no_default_tools": (config, {"default_tools": frozenset()}),
        "memory_disabled": (memory_off, {}),
        "one_tool_spec": (config, {"tools": [_spec()]}),
        "parallel_tool_spec": (config, {"tools": [_spec(parallel_safe=True)]}),
        "tool_spec_without_defaults": (config, {"default_tools": frozenset(), "tools": [_spec()]}),
        "executors": (config, {"run_command": _noop, "execute_skill": _noop,
                               "parallel_safe_callbacks": frozenset({"run_command"}),
                               "skills": [SkillSpec("lint", handler=_echo)]}),
        "job_tools_enabled": (jobs_on, {"tools": [_spec()], "run_command": _noop}),
        "job_tools_disabled": (jobs_off, {"tools": [_spec()]}),
        "job_tools_without_cancel": (no_cancel, {}),
        "tool_reasons_flipped": (reasons_off, {}),
    }


def _describe(sdk) -> dict:
    return {
        "tool_schemas": sdk.tool_schemas,
        "prompt_with_history": sdk._system_prompt(True),
        "prompt_without_history": sdk._system_prompt(False),
        "exposed": sorted(sdk._profile_surface.exposed(True)),
        "exposed_without_history": sorted(sdk._profile_surface.exposed(False)),
        "profile_fingerprint": sdk.profile_fingerprint,
    }


async def test_tool_surface_is_unchanged(config):
    observed = {}
    for label, (setup, kwargs) in _setups(config).items():
        sdk = make_sdk(setup, ScriptedModel([]), **kwargs)
        try:
            observed[label] = _describe(sdk)
        finally:
            await sdk.store.close()
    if os.environ.get("UPDATE_CONTRACTS"):
        SNAPSHOT.write_text(json.dumps(observed, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert observed.keys() == expected.keys()
    for label in expected:
        for field in expected[label]:
            assert observed[label][field] == expected[label][field], (label, field)


def test_snapshot_covers_the_matrix():
    expected = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    assert len(expected) >= 8


async def test_registry_describes_every_tool(config):
    jobs_on = config.model_copy(update={"async_tools": AsyncToolConfig(enabled=True)})
    sdk = make_sdk(jobs_on, ScriptedModel([]), tools=[_spec(parallel_safe=True)],
                   run_command=_noop, parallel_safe_callbacks=frozenset({"run_command"}))
    try:
        seen = {d.name: (d.family, d.kind, d.parallel_safe, d.needs_history, d.stores_large_results)
                for d in sdk.registry}
        assert seen == {
            "search_history": ("internal", "history", True, True, False),
            "read_history": ("internal", "history", True, True, False),
            "read_tool_result": ("internal", "result", True, False, False),
            "run_command": ("executor", "command", True, False, True),
            "execute_skill": ("executor", "skill", False, False, True),
            "echo": ("executor", "tool", True, False, True),
            "background_jobs": ("jobs", "jobs", False, False, False),
        }
        assert list(seen) == [s["function"]["name"] for s in sdk.tool_schemas]
        surface = sdk._profile_surface
        assert sdk._is_parallel_safe("read_history", surface)
        assert sdk._is_parallel_safe("run_command", surface)
        assert not sdk._is_parallel_safe("background_jobs", surface)
        assert not sdk._is_parallel_safe("no_such_tool", surface)
    finally:
        await sdk.store.close()


def test_registry_rejects_duplicates_and_bad_values():
    from perennial_agent.tool_registry import ToolDefinition, ToolRegistry

    def make(name="a", kind="tool"):
        return ToolDefinition(name=name, family="executor", kind=kind, schema={}, arguments={})
    with pytest.raises(ValueError, match="Duplicate"):
        ToolRegistry([make(), make()])
    with pytest.raises(ValueError, match="family"):
        ToolDefinition(name="a", family="other", kind="tool", schema={}, arguments={})  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="kind"):
        make(kind="Bad Kind")


def test_builtin_names_are_reserved():
    for name in ("search_history", "read_history", "read_tool_result", "run_command",
                 "execute_skill", "background_jobs"):
        with pytest.raises(ValueError, match="reserved|collides"):
            ToolSpec(name, "d", Echo, _echo)
