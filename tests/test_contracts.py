"""Frozen integration contracts.

An orchestration platform builds against three things: the public Python surface, the event
catalog, and the Responses endpoint. This module pins all three so a change cannot slip in
unnoticed. When a change is intentional, regenerate the snapshot, review its diff, and update
the docs and the changelog in the same commit:

    UPDATE_CONTRACTS=1 python -m pytest tests/test_contracts.py
"""
from __future__ import annotations

import dataclasses
import enum
import inspect
import json
import os
import re
from pathlib import Path

import perennial_agent
from perennial_agent import responses

ROOT = Path(__file__).resolve().parents[1]
SNAPSHOT = Path(__file__).with_name("contracts") / "public_api.json"


def describe_callable(obj) -> str:
    try:
        return str(inspect.signature(obj))
    except (TypeError, ValueError):  # pragma: no cover - builtins
        return "?"


def describe_class(cls: type) -> dict:
    entry: dict = {"kind": "class"}
    if cls is perennial_agent.AgentSDK:
        entry["constructor"] = describe_callable(cls)
    if dataclasses.is_dataclass(cls):
        entry["fields"] = {f.name: str(f.type) for f in dataclasses.fields(cls)}
    elif hasattr(cls, "model_fields"):
        entry["fields"] = {name: str(field.annotation) for name, field in cls.model_fields.items()}
    if issubclass(cls, enum.Enum):
        entry["members"] = [member.name for member in cls]
    methods = {}
    members = inspect.getmembers(cls) if cls in {perennial_agent.OwnerScope, perennial_agent.SystemScope} else vars(cls).items()
    for name, member in sorted(members):
        if name.startswith("_") and name != "__call__":
            continue
        target = member.__func__ if isinstance(member, (staticmethod, classmethod)) else member
        if inspect.isfunction(target):
            prefix = "async " if inspect.iscoroutinefunction(target) else ""
            methods[name] = prefix + describe_callable(target)
    if methods:
        entry["methods"] = methods
    return entry


def surface(module, names) -> dict:
    out: dict = {}
    for name in sorted(names):
        obj = getattr(module, name)
        if inspect.isclass(obj):
            out[name] = describe_class(obj)
        elif inspect.isfunction(obj):
            out[name] = {"kind": "function", "signature": describe_callable(obj)}
        else:
            out[name] = {"kind": type(obj).__name__}
    return out


def current_contract() -> dict:
    return {
        "package": surface(perennial_agent, perennial_agent.__all__),
        "responses": surface(responses, [
            "ResponsesService", "ResponsesConfig", "ResponsesError", "Principal",
            "Authenticator", "BearerTokenAuthenticator", "create_responses_app"]),
    }


def test_the_public_api_matches_the_frozen_contract():
    current = current_contract()
    if os.environ.get("UPDATE_CONTRACTS"):
        SNAPSHOT.parent.mkdir(exist_ok=True)
        SNAPSHOT.write_text(json.dumps(current, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    frozen = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
    problems = []
    for section in frozen:
        for name in sorted(set(frozen[section]) | set(current[section])):
            if frozen[section].get(name) != current[section].get(name):
                problems.append(f"{section}.{name}")
    assert not problems, (
        "The public integration contract changed: " + ", ".join(problems)
        + ". If intentional: UPDATE_CONTRACTS=1 pytest tests/test_contracts.py, review the "
        "snapshot diff, update docs/ and note the breaking change.")


def test_the_snapshot_covers_the_orchestration_surface():
    sdk_methods = set(dir(perennial_agent.OwnerScope)) | set(dir(perennial_agent.SystemScope))
    assert {"create_conversation", "enqueue", "run", "resume", "suspend", "cancel", "status",
            "read_events", "events", "get_run_result", "submit_tool_result",
            "resolve_authorization", "resolve_tool", "submit_signal", "pending_signals",
            "pending_work", "list_runnable", "list_pending_tools", "list_pending_authorizations",
            "reconcile_pending_tools", "reconfigure_identity",
            "prune_orchestration_records"} <= sdk_methods


# ---- event catalog: documentation and code may not drift --------------------------------- #

def documented_event_kinds() -> set[str]:
    text = (ROOT / "docs" / "events.md").read_text(encoding="utf-8")
    start = text.index("### Catalog")
    table = text[start:text.index("Operational events", start)]
    kinds: set[str] = set()
    for row in table.splitlines():
        if not row.startswith("|") or row.startswith("| ---") or row.startswith("| Family"):
            continue
        prefix = ""
        for token in re.findall(r"`([^`]+)`", row):
            if token.startswith("."):
                kinds.add(prefix + token[1:])
            else:
                kinds.add(token)
                prefix = token.rsplit(".", 1)[0] + "."
    return kinds


def emitted_event_kinds() -> set[str]:
    pattern = re.compile(r"""["']((?:agent\.run|tool|model\.generation|model\.usage|model\.queue|model\.endpoint|history|signal|"""
                         r"""conversation|attachment|hook|notebook)\.[a-z_]+)["']""")
    found: set[str] = set()
    for path in Path(perennial_agent.__file__).parent.glob("*.py"):
        found |= set(pattern.findall(path.read_text(encoding="utf-8")))
    return found


def test_every_documented_event_kind_is_emitted_and_every_emitted_kind_is_documented():
    documented, emitted = documented_event_kinds(), emitted_event_kinds()
    assert len(documented) > 40, "the catalog parser found too little"
    # Kinds assembled from a state name at runtime (agent.run.<state>) are not literals.
    dynamic = {kind for kind in documented if kind.startswith("agent.run.")}
    undocumented = emitted - documented
    never_emitted = documented - emitted - dynamic
    assert not undocumented, f"emitted but not in docs/events.md: {sorted(undocumented)}"
    assert not never_emitted, f"documented but never emitted by the code: {sorted(never_emitted)}"


# ---- the Responses surface ---------------------------------------------------------------- #

def test_the_responses_compatibility_matrix_matches_the_code():
    doc = (ROOT / "docs" / "responses-api.md").read_text(encoding="utf-8")
    for field in responses._SUPPORTED_FIELDS:
        assert f"`{field}" in doc, f"supported field '{field}' is not in the compatibility matrix"
    for field in responses._REFUSED_FEATURES:
        assert field in doc, f"refused field '{field}' is not mentioned in the matrix"
