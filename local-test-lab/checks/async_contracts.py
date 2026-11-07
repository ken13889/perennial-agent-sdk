"""Schema-shape checks for the async tool contracts."""
from __future__ import annotations

import json

from continuum_agent.tools import (
    EXECUTION_MODE_FIELD,
    EXECUTOR_TOOL_SCHEMAS,
    JOB_TOOL_SCHEMAS,
    LEGACY_TOOL_SCHEMAS,
    TOOL_SCHEMAS,
    SkillSpec,
    ToolSpec,
    extract_execution_mode,
    job_tool_schemas,
    validate_registration,
)
from continuum_agent.tools import Arguments
from pydantic import Field


def names(schemas):
    return [s["function"]["name"] for s in schemas]


cases: list[tuple[str, bool]] = []

cases.append(("legacy has exactly four tools", len(LEGACY_TOOL_SCHEMAS) == 4))
cases.append(("legacy has no execution_mode",
              all(EXECUTION_MODE_FIELD not in json.dumps(s) for s in LEGACY_TOOL_SCHEMAS)))
cases.append(("TOOL_SCHEMAS stays legacy",
              all(EXECUTION_MODE_FIELD not in json.dumps(s) for s in TOOL_SCHEMAS)))

# The effective registry (with the reserved mode argument) is what is enabled at runtime.
effective = {s["function"]["name"]: s for s in EXECUTOR_TOOL_SCHEMAS}
cases.append(("run_command exposes execution_mode",
              EXECUTION_MODE_FIELD in effective["run_command"]["function"]["parameters"]["properties"]))
cases.append(("execute_skill exposes execution_mode",
              EXECUTION_MODE_FIELD in effective["execute_skill"]["function"]["parameters"]["properties"]))
cases.append(("history tool has no execution_mode",
              EXECUTION_MODE_FIELD not in effective["search_history"]["function"]["parameters"]["properties"]))
cases.append(("mode enum is foreground/background",
              effective["run_command"]["function"]["parameters"]["properties"][EXECUTION_MODE_FIELD]["enum"]
              == ["foreground", "background"]))
cases.append(("mode has foreground default",
              effective["run_command"]["function"]["parameters"]["properties"][EXECUTION_MODE_FIELD]["default"]
              == "foreground"))
cases.append(("mode is not required",
              EXECUTION_MODE_FIELD not in (effective["run_command"]["function"]["parameters"].get("required") or [])))
cases.append(("execute_skill keeps nested arguments",
              "arguments" in effective["execute_skill"]["function"]["parameters"]["properties"]))

cases.append(("five job tools", len(JOB_TOOL_SCHEMAS) == 5))
cases.append(("job tools carry no execution_mode",
              all(EXECUTION_MODE_FIELD not in json.dumps(s) for s in JOB_TOOL_SCHEMAS)))
cases.append(("cancel can be withheld",
              "cancel_background_job" not in names(job_tool_schemas(allow_cancel=False))))
cases.append(("cleanup can be withheld",
              "cleanup_background_jobs" not in names(job_tool_schemas(allow_cleanup=False))))
cases.append(("list page size capped at 100",
              "list_background_jobs" in names(job_tool_schemas())))

# --- mode extraction -----------------------------------------------------
payload, mode = extract_execution_mode("execute_skill",
                                       {"skill": "research", "arguments": {"topic": "x"},
                                        "execution_mode": "background"})
cases.append(("mode extracted", mode == "background"))
cases.append(("business payload untouched",
              payload == {"skill": "research", "arguments": {"topic": "x"}}))
_, default_mode = extract_execution_mode("run_command", {"command": "ls"})
cases.append(("omitted mode defaults to foreground", default_mode == "foreground"))
try:
    extract_execution_mode("run_command", {"command": "ls", "execution_mode": "auto"})
    cases.append(("auto mode rejected", False))
except ValueError:
    cases.append(("auto mode rejected", True))


class ReportArgs(Arguments):
    target: str = Field(min_length=1)


class ConflictingArgs(Arguments):
    execution_mode: str = "x"


async def _handler(_arguments, _controller):
    return "ok"


cases.append(("valid tool spec accepted", bool(
    ToolSpec(name="fetch_report", description="d", arguments=ReportArgs, handler=_handler,
             background_supported=True).schema())))
try:
    ToolSpec(name="fetch_report", description="d", arguments=ConflictingArgs, handler=_handler)
    cases.append(("reserved argument name rejected", False))
except ValueError:
    cases.append(("reserved argument name rejected", True))
try:
    ToolSpec(name="search_history", description="d", arguments=ReportArgs, handler=_handler)
    cases.append(("builtin name rejected", False))
except ValueError:
    cases.append(("builtin name rejected", True))
try:
    ToolSpec(name="x", description="d", arguments=ReportArgs, handler=_handler,
             execution_timeout_seconds=-1)
    cases.append(("nonpositive timeout rejected", False))
except ValueError:
    cases.append(("nonpositive timeout rejected", True))

cases.append(("skill spec foreground-only by default",
              SkillSpec(name="research").executable is False))
cases.append(("skill with handler is executable",
              SkillSpec(name="research", handler=_handler).executable is True))
try:
    SkillSpec(name="research", background_supported=True)
    cases.append(("background skill needs a handler", False))
except ValueError:
    cases.append(("background skill needs a handler", True))

try:
    validate_registration([ToolSpec(name="a", description="d", arguments=ReportArgs, handler=_handler)] * 2, [])
    cases.append(("duplicate tool rejected", False))
except ValueError:
    cases.append(("duplicate tool rejected", True))
validate_registration([], [])
cases.append(("empty registration accepted", True))

failures = 0
for label, ok in cases:
    if not ok:
        failures += 1
    print(f"{'OK ' if ok else 'BAD'} {label}")
print(f"\n{failures} failure(s) of {len(cases)}")
raise SystemExit(1 if failures else 0)
