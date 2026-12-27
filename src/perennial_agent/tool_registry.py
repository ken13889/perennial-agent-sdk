"""Every tool the model can call, built-in or registered by the host.

A *family* says how a call executes: ``internal`` (inside the SDK, may be re-run after a
crash, so it must be idempotent by execution key), ``jobs`` (the SDK's job store) or
``executor`` (host code, supervised, can run in the background). A *kind* says what the
tool is for; hooks and UIs use it, the run loop never does.
"""
from __future__ import annotations

import copy
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel

from .tools import (
    ARGUMENT_MODELS,
    BUILTIN_NAMES,
    JOB_TOOL,
    JOB_TOOL_MODELS,
    NOTEBOOK_DESCRIPTION,
    NOTEBOOK_TOOL,
    SUGGESTION_DESCRIPTION,
    SUGGESTION_TOOL,
    TOOL_SCHEMAS,
    MemoryArgs,
    SuggestToolOrSkillArgs,
    ToolDisplay,
    ToolSpec,
    _schema,
    check_slug,
    job_tool_schemas,
)
from .types import JSON

__all__ = ["BUILTIN_NAMES", "FAMILIES", "Family", "ToolDefinition", "ToolDisplay",
           "ToolRegistry", "ToolSurface", "builtin_definitions"]

Family = Literal["internal", "jobs", "executor"]
FAMILIES: tuple[Family, ...] = ("internal", "jobs", "executor")
@dataclass(frozen=True, slots=True)
class ToolDefinition:
    name: str
    family: Family
    kind: str
    schema: JSON                       # provider schema before mode/reason patches
    arguments: type[BaseModel] | JSON
    parallel_safe: bool = False
    needs_history: bool = False
    stores_large_results: bool = True
    guidance: str | None = None        # one sentence for the system prompt
    display: ToolDisplay = field(default_factory=ToolDisplay)
    tags: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if self.family not in FAMILIES:
            raise ValueError(f"Unknown tool family {self.family!r}")
        check_slug("Tool kind", self.kind)


class ToolRegistry:
    """The definitions the model is offered, in the order it sees them."""

    def __init__(self, definitions: Iterable[ToolDefinition]) -> None:
        self._by_name: dict[str, ToolDefinition] = {}
        for definition in definitions:
            if definition.name in self._by_name:
                raise ValueError(f"Duplicate tool registration: {definition.name}")
            self._by_name[definition.name] = definition

    def get(self, name: str) -> ToolDefinition | None:
        return self._by_name.get(name)

    def __iter__(self) -> Iterator[ToolDefinition]:
        return iter(self._by_name.values())

    def __contains__(self, name: object) -> bool:
        return name in self._by_name

    def names(self, *, history_search: bool) -> frozenset[str]:
        return frozenset(d.name for d in self if history_search or not d.needs_history)

    def schemas(self, *, history_search: bool = True) -> list[JSON]:
        """Copies of the provider schemas, before mode and reason patches."""
        return [copy.deepcopy(d.schema) for d in self if history_search or not d.needs_history]


@dataclass(frozen=True, slots=True)
class ToolSurface:
    """Everything one conversation can call at one moment.

    The profile's own surface is fixed. With a ``tool_provider``, a conversation has the
    profile's tools plus the ones the provider returned last; a new surface replaces the old
    one whole, so what the model is shown and what is executed cannot disagree.
    """

    registry: ToolRegistry
    specs: Mapping[str, ToolSpec]
    schemas: list[JSON]
    schemas_without_history: list[JSON]
    provided: tuple[ToolSpec, ...] = ()

    def schemas_for(self, history_search: bool) -> list[JSON]:
        return copy.deepcopy(self.schemas if history_search else self.schemas_without_history)

    def exposed(self, history_search: bool) -> frozenset[str]:
        return self.registry.names(history_search=history_search)

    def meta(self) -> dict[str, tuple[str, str, tuple[str, str | None] | None]]:
        """Family, kind and card of each tool, as the store writes them on its events."""
        return {d.name: (d.family, d.kind, (d.display.card, d.display.label))
                for d in self.registry}


# What each built-in is, besides its name. Order is the order the model sees.
_BUILTIN: dict[str, dict[str, object]] = {
    "search_history": dict(family="internal", kind="history", parallel_safe=True,
                           needs_history=True, stores_large_results=False,
                           display=ToolDisplay("history")),
    "read_history": dict(family="internal", kind="history", parallel_safe=True,
                         needs_history=True, stores_large_results=False,
                         display=ToolDisplay("history")),
    "read_tool_result": dict(family="internal", kind="result", parallel_safe=True,
                             stores_large_results=False, display=ToolDisplay("result")),
    "run_command": dict(family="executor", kind="command", display=ToolDisplay("command")),
    "execute_skill": dict(family="executor", kind="skill", display=ToolDisplay("skill")),
}
assert _BUILTIN.keys() == ARGUMENT_MODELS.keys()


def builtin_definitions(
    *, default_tools: Collection[str], tool_specs: Sequence[ToolSpec],
    parallel_safe_callbacks: Collection[str], job_tools_enabled: bool,
    allow_model_cancel: bool, notebook_categories: Sequence[str] | None = None,
    suggestion_groups: Sequence[str] | None = None,
) -> list[ToolDefinition]:
    """The definitions of one SDK instance, in the order the model is shown them."""
    definitions: list[ToolDefinition] = []
    for schema in TOOL_SCHEMAS:
        name = schema["function"]["name"]
        if not (name in default_tools or (
                name == "read_tool_result"
                and (default_tools or tool_specs or job_tools_enabled))):
            continue
        traits = dict(_BUILTIN[name])
        if traits["family"] == "executor":
            traits["parallel_safe"] = name in parallel_safe_callbacks
        definitions.append(ToolDefinition(
            name=name, schema=copy.deepcopy(schema), arguments=ARGUMENT_MODELS[name],
            **traits))  # type: ignore[arg-type]
    for spec in tool_specs:
        definitions.append(ToolDefinition(
            name=spec.name, family="executor", kind=spec.kind, schema=spec.schema(),
            arguments=spec.arguments, parallel_safe=spec.parallel_safe,
            display=spec.display or ToolDisplay(card=spec.kind), tags=spec.tags))
    if job_tools_enabled:
        for schema in job_tool_schemas(allow_cancel=allow_model_cancel):
            definitions.append(ToolDefinition(
                name=schema["function"]["name"], family="jobs", kind="jobs", schema=schema,
                arguments=JOB_TOOL_MODELS[JOB_TOOL], stores_large_results=False,
                display=ToolDisplay("jobs")))
    if notebook_categories:
        # Last, because the order of the schemas is part of the profile fingerprint.
        schema = _schema(NOTEBOOK_TOOL, MemoryArgs, NOTEBOOK_DESCRIPTION)
        schema["function"]["parameters"]["properties"]["category"] = {
            "type": "string", "enum": list(notebook_categories)}
        definitions.append(ToolDefinition(
            name=NOTEBOOK_TOOL, family="internal", kind="memory", schema=schema,
            arguments=MemoryArgs, stores_large_results=False, display=ToolDisplay("memory"),
            guidance=("Keep lasting findings in memory (categories: "
                      + ", ".join(notebook_categories)
                      + ") and read relevant notes before relying on earlier conclusions.")))
    if suggestion_groups is not None:
        schema = _schema(SUGGESTION_TOOL, SuggestToolOrSkillArgs, SUGGESTION_DESCRIPTION)
        if suggestion_groups:
            schema["function"]["parameters"]["properties"]["skill_path"]["description"] += (
                " Skill groups: " + ", ".join(suggestion_groups) + ".")
        definitions.append(ToolDefinition(
            name=SUGGESTION_TOOL, family="internal", kind="suggestion", schema=schema,
            arguments=SuggestToolOrSkillArgs, stores_large_results=False,
            display=ToolDisplay("suggestion"),
            guidance=(f"When your job needs a tool or skill you do not have, or one that would "
                      f"replace a long chain of calls, record it once with {SUGGESTION_TOOL} "
                      "and continue with what you have.")))
    return definitions
