"""Tool steps a user can follow: why the model calls each tool.

With ``AgentConfig.tool_reasons`` (on by default) every tool offered to the model gets one
reserved argument, ``continuum_step_reason``: the end of the sentence "I'm calling
<tool> to ...", written by the model with the call it already makes, so it costs no extra
request. The name is prefixed so that it cannot meet a tool's own argument; a tool that
defines it is refused.

The reason is taken out of the arguments before anything else sees them: the tool, its
argument validation, hooks, authorization requests and the stored arguments of the
execution never hold it. It is cleaned (one line, without control or direction
characters, at most 120 characters) and kept on the execution. A missing or unusable
reason never fails a call.

Hosts see each reason live on the ``tool.requested`` event. When a run's answer becomes a
beat, the steps of the run are written once on it as a ``steps`` data part:
``{"steps": [{"tool": ..., "reason": ... | null, "state": "done" | "failed" | ...}]}``.
How to word and show them is the host's choice. The reason is the model's own claim: it
never describes or authorizes an operation.
"""
from __future__ import annotations

import copy
import json
import re
from typing import Any

from .errors import ConfigurationError

REASON_FIELD = "continuum_step_reason"
MAX_REASON = 120
MAX_STEPS = 40
_CONTROL = re.compile(r"[\x00-\x1f\x7f​-‏‪-‮⁦-⁩]")
_REPEATED = re.compile(r"(?i)i'?m calling .{1,60}? to\s+(.*)")


def with_reason(schemas: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The tool schemas as the model sees them, each with the reserved reason argument."""
    out = []
    for schema in schemas:
        schema = copy.deepcopy(schema)
        function = schema["function"]
        parameters = function.setdefault("parameters", {"type": "object", "properties": {}})
        properties = parameters.setdefault("properties", {})
        if REASON_FIELD in properties:
            raise ConfigurationError(f"Tool {function['name']!r} defines the reserved argument {REASON_FIELD}")
        properties[REASON_FIELD] = {
            "type": "string",
            "description": (f"For the user: finish the sentence \"I'm calling {function['name']} to ...\" with a "
                            "brief reason, in the user's language, under 100 characters. No secrets."),
        }
        parameters["required"] = [*parameters.get("required", []), REASON_FIELD]
        out.append(schema)
    return out


def clean(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(_CONTROL.sub(" ", value).split())
    repeated = _REPEATED.match(text)
    text = re.sub(r"(?i)^to\s+", "", repeated.group(1) if repeated else text).strip()
    if not text:
        return None
    if len(text) > MAX_REASON:
        text = text[:MAX_REASON - 1].rstrip() + "…"
    return text


def take_reason(arguments: str) -> tuple[str, str | None]:
    """The call's own arguments (JSON text) without the reason, and the cleaned reason.
    Arguments that are not a JSON object are returned unchanged."""
    try:
        parsed = json.loads(arguments)
    except (TypeError, ValueError):
        return arguments, None
    if not isinstance(parsed, dict) or REASON_FIELD not in parsed:
        return arguments, None
    reason = clean(parsed.pop(REASON_FIELD))
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":")), reason
