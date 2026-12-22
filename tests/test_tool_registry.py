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
        "exposed": sorted(sdk._exposed),
        "exposed_without_history": sorted(sdk._exposed_without_history),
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
