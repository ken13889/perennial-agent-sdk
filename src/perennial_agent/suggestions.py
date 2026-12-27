"""Tools and skills the agent asks for (docs/suggestions.md).

The built-in ``suggest_tool_or_skill`` tool records what the model is missing for its job:
a name, the JSON Schema a call would follow and what the call would do. A suggestion is a
row for people or other agents to read. Nothing here installs a tool or runs suggested
code, and the text is untrusted model output.

An internal tool is re-run after a crash, so a write is idempotent by execution key.
"""
from __future__ import annotations

import hmac
import re
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING
from uuid import uuid4

from sqlalchemy import func, insert, select, tuple_
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from . import schema as s
from .errors import UnknownConversation, UnknownSuggestion
from .types import JSON, Event, ToolContext, ToolResult, json_text

if TYPE_CHECKING:
    from .config import SuggestionConfig
    from .events import EventBus
    from .store import Store

MAX_SCHEMA_CHARS = 50_000
_TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
# What a page leaves out; ``read_tool_suggestion`` returns the whole row.
_LARGE = frozenset({"input_schema", "implementation", "code", "available_tools", "available_skills"})


def schema_problem(schema: JSON) -> str | None:
    """Why a suggested input schema could not be registered as a tool's, or None."""
    from jsonschema import SchemaError
    from jsonschema.validators import validator_for
    if schema.get("type") != "object":
        return 'input_schema must describe an object: {"type": "object", "properties": {...}}'
    try:
        text = json_text(schema)
        text.encode()
    except ValueError:  # a number that overflows, or half of a surrogate pair
        return "input_schema must be plain JSON, with finite numbers and valid Unicode"
    if len(text) > MAX_SCHEMA_CHARS:
        return f"input_schema is longer than {MAX_SCHEMA_CHARS} characters"
    if not isinstance(schema.get("$schema", ""), str):
        return "$schema must be the URI of a JSON Schema dialect"
    try:
        validator_for(schema).check_schema(schema)
    except SchemaError as exc:
        where = "/".join(map(str, exc.absolute_path)) or "the top level"
        return f"input_schema is not a valid JSON Schema at {where}: {exc.message[:300]}"
    return None


def normalize_skill_path(path: str, skills_directory: str) -> str | None:
    """``path`` relative to the skills directory (``.`` is its root), or None if it is not
    a plain path inside it. The model may write the directory's own prefix."""
    root = skills_directory.rstrip("/")
    if root and (path == root or path.startswith(root + "/")):
        path = path[len(root):].lstrip("/")
    path = path.rstrip("/") if path != "/" else path
    if path in {"", "."}:
        return "."
    if (path.startswith("/") or "\\" in path or ":" in path
            or any(ord(ch) < 32 for ch in path)
            or any(part in {"", ".", ".."} for part in path.split("/"))):
        return None
    return path


class Suggestions:
    def __init__(self, store: Store, config: SuggestionConfig, events: EventBus, *,
                 skills: Sequence[str], skills_installed: bool, skills_directory: str,
                 available_tools: Callable[[str], Sequence[str]]) -> None:
        self.store = store
        self.config = config
        self.events = events
        self.skills = tuple(sorted(skills))
        self.skills_installed = skills_installed
        self.skills_directory = skills_directory
        self.available_tools = available_tools

    # ---- the tool -------------------------------------------------------------------- #
    def _problem(self, arguments: JSON, available: Sequence[str]) -> tuple[str | None, str | None]:
        """What is wrong with a call, and the normalized skill path when nothing is."""
        kind, name, path = arguments["kind"], arguments["name"], arguments.get("skill_path")
        if kind == "tool" and not _TOOL_NAME.fullmatch(name):
            return "A tool name uses only letters, digits, _ and - (at most 64).", None
        taken = available if kind == "tool" else self.skills
        if name in taken:
            return f"You already have a {kind} named {name!r}. Use it, or suggest another name.", None
        if not (arguments.get("implementation") or arguments.get("code")):
            return "Describe what the call does in implementation, code or both.", None
        if arguments.get("code_language") and not arguments.get("code"):
            return "code_language needs code.", None
        if any(isinstance(v, str) and "\0" in v for v in arguments.values()):
            return "Remove the NUL characters.", None
        problem = schema_problem(arguments["input_schema"])
        if problem:
            return problem, None
        if kind == "tool":
            return ("skill_path is only for a skill; leave it null." if path is not None else None), None
        groups = self.config.skill_groups
        hint = f" Use one of these groups or a path inside one: {', '.join(groups)}." if groups else ""
        if path is None:
            if self.skills_installed:
                return ("Skills are installed: say in skill_path which group or path this one "
                        "belongs to." + hint), None
            return None, None
        normalized = normalize_skill_path(path, self.skills_directory)
        if normalized is None:
            return "skill_path must be a path inside the skills directory, without '..'." + hint, None
        if groups and not any(normalized == g or normalized.startswith(g + "/") for g in groups):
            return f"There is no skill group {normalized!r}." + hint, None
        return None, normalized

    @staticmethod
    def _saved(row_id: str) -> ToolResult:
        return ToolResult(f"Recorded suggestion {row_id}. It is not available now: continue with "
                          "the tools you have, and do not suggest it again.")

    @staticmethod
    def _replayed(conn: Connection, key: str) -> str | None:
        return conn.scalar(select(s.tool_suggestions.c.id).where(
            s.tool_suggestions.c.execution_key == key))

    async def call(self, context: ToolContext, arguments: JSON) -> ToolResult:
        if not context.owner_id:
            return ToolResult("A suggestion needs the conversation's owner.", True)
        available = sorted(self.available_tools(context.conversation_id))
        problem, path = self._problem(arguments, available)
        if problem:
            return ToolResult(problem, True)
        table, key, identity = s.tool_suggestions, context.execution_key, context.identity

        def operation(conn: Connection) -> tuple[ToolResult, list[Event]]:
            replay = self._replayed(conn, key)
            if replay is not None:
                return self._saved(replay), []
            made = conn.scalar(select(func.count()).select_from(table).where(
                table.c.conversation_id == context.conversation_id, table.c.run_id == context.run_id))
            if int(made or 0) >= self.config.max_per_run:
                return ToolResult(f"This run already made {self.config.max_per_run} suggestions, "
                                  "the most allowed. Continue with the tools you have.", True), []
            row_id = uuid4().hex
            conn.execute(insert(table).values(
                id=row_id, owner_id=context.owner_id, conversation_id=context.conversation_id,
                run_id=context.run_id, execution_key=key, kind=arguments["kind"],
                name=arguments["name"], description=arguments["description"],
                problem=arguments["problem"], input_schema=arguments["input_schema"],
                implementation=arguments.get("implementation"), code=arguments.get("code"),
                code_language=arguments.get("code_language"), skill_path=path,
                agent_id=identity.agent_id if identity else None,
                agent_profile_revision=identity.agent_profile_revision if identity else None,
                project_id=identity.project_id if identity else None,
                partition=self.store.partition, profile_fingerprint=self.store.profile_fingerprint,
                available_tools=available, available_skills=list(self.skills),
                created_at=self.store._now(conn)))
            event = self.store._event(conn, context.conversation_id, "tool.suggested", {
                "suggestion_id": row_id, "kind": arguments["kind"]}, context.run_id)
            return self._saved(row_id), [event]
        try:
            result, events = await self.store.call(operation)
        except IntegrityError:
            # Two workers ran the same call at once; the other one committed.
            replay = await self.store.call(lambda conn: self._replayed(conn, key), write=False)
            if replay is None:
                raise
            return self._saved(replay)
        await self.events.publish(events)
        return result

    # ---- the host's view --------------------------------------------------------------- #
    async def page(self, owner_id: str, *, filters: JSON, after: str | None, limit: int) -> list[JSON]:
        """Newest first, across every agent profile of the owner."""
        table = s.tool_suggestions

        def operation(conn: Connection) -> list[JSON]:
            conversation_id = filters.get("conversation_id")
            if conversation_id is not None and conn.scalar(select(s.conversations.c.id).where(
                    s.conversations.c.id == conversation_id,
                    s.conversations.c.owner_id == owner_id)) is None:
                raise UnknownConversation(conversation_id)
            query = select(*(c for c in table.c if c.name not in _LARGE | {"execution_key"})).where(
                table.c.owner_id == owner_id)
            for name, value in filters.items():
                if value is not None:
                    query = query.where(table.c[name] == value)
            if after is not None:
                cursor = self._owned(conn, owner_id, after)
                query = query.where(tuple_(table.c.created_at, table.c.id)
                                    < tuple_(cursor["created_at"], cursor["id"]))
            return [dict(r) for r in conn.execute(query.order_by(
                table.c.created_at.desc(), table.c.id.desc()).limit(max(1, min(limit, 500)))).mappings()]
        return await self.store.call(operation, write=False)

    @staticmethod
    def _owned(conn: Connection, owner_id: str, suggestion_id: str) -> JSON:
        row = conn.execute(select(s.tool_suggestions).where(
            s.tool_suggestions.c.id == suggestion_id)).mappings().first()
        if row is None or not hmac.compare_digest(str(row["owner_id"]).encode(), owner_id.encode()):
            raise UnknownSuggestion(suggestion_id)
        return {k: v for k, v in row.items() if k != "execution_key"}

    async def read(self, owner_id: str, suggestion_id: str) -> JSON:
        return await self.store.call(
            lambda conn: self._owned(conn, owner_id, suggestion_id), write=False)
