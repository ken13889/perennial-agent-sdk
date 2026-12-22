"""The agent's notebook: notes kept across conversations of a project (docs/notebook.md).

Notes are rows in the database, written by the built-in ``memory`` tool or read by the host.
They may cite code inline; a host-supplied resolver fingerprints what each citation points
at when the note is written, and two built-in hooks tell the model when cited code changed.
A fingerprint proves the cited code has not changed since the note was written. It does not
prove the note was right.

Everything the model can do runs inside the tool call, in one transaction, and is
idempotent by execution key: an internal tool is re-run after a crash.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import func, insert, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from . import schema as s
from .async_utils import bounded
from .citations import (
    MAX_RESOLVE_BATCH,
    Citation,
    CitationResolver,
    CitationState,
    ResolveContext,
    citation_status,
    parse_citations,
    render_citation,
)
from .errors import UnknownNote
from .hooks import BoundaryContext, Notice, ToolHook
from .types import JSON, Event, ExecutionIdentity, ToolContext, ToolResult

if TYPE_CHECKING:
    from .config import NotebookConfig
    from .events import EventBus
    from .store import Store

NOTE_ID = re.compile(r"^[0-9a-f]{8,32}$")
# What a note read may add to the body (markers, header, hints) inside the tool budget.
READ_OVERHEAD_CHARS = 3000
STATUS_HINTS = {
    "CHANGED": "CHANGED: the cited code differs from when this note was written; check it, "
               "then edit or delete the note.",
    "MISSING": "MISSING: the cited code no longer exists; check it, then edit or delete the note.",
    "UNVERIFIED": "UNVERIFIED: the citation could not be checked now.",
}


@dataclass(frozen=True, slots=True)
class NoteTitle:
    id: str
    category: str
    title: str


@dataclass(frozen=True, slots=True)
class WatchedCitation:
    """One citation of a note a conversation has used, as it was stored."""

    entry_id: str
    title: str
    revision: int
    ordinal: int
    line: int
    kind: str
    path: str
    target: str | None
    fingerprint: str | None


def scope_for(identity: ExecutionIdentity | None, conversation_id: str) -> str:
    project = identity.project_id if identity else None
    return f"project:{project}" if project else f"conversation:{conversation_id}"


def scope_of(context: ToolContext) -> str:
    """Notes are shared by the conversations of one project; without one, by none."""
    return scope_for(context.identity, context.conversation_id)


def _error(text: str) -> ToolResult:
    return ToolResult(text, True)


def _unknown(note_id: str) -> ToolResult:
    return _error(f"No note with id {note_id}.")


def _date(value: float) -> str:
    return datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%d %H:%M UTC")


class Notebook:
    def __init__(self, store: Store, config: NotebookConfig, events: EventBus,
                 resolver: CitationResolver | None, *, tool_budget_chars: int) -> None:
        self.store = store
        self.config = config
        self.events = events
        self.resolver = resolver
        self.tool_budget_chars = tool_budget_chars
        # A note must always be readable whole inside the tool budget.
        self.body_limit = min(config.max_body_chars,
                              max(200, tool_budget_chars - READ_OVERHEAD_CHARS))

    # ---- resolving ------------------------------------------------------------------- #
    async def resolve(self, citations: Sequence[Any], context: ResolveContext) -> list[CitationState]:
        """One answer per citation. A missing resolver, an exception, a timeout or a
        malformed answer makes every citation of the batch ``unavailable``."""
        wanted = [Citation(c.kind, c.path, c.target, getattr(c, "line", 0)) for c in citations]
        answers: list[CitationState] = []
        for start in range(0, len(wanted), MAX_RESOLVE_BATCH):
            batch = wanted[start:start + MAX_RESOLVE_BATCH]
            answers.extend(await self._resolve_batch(batch, context))
        return answers

    async def _resolve_batch(self, batch: list[Citation], context: ResolveContext) -> list[CitationState]:
        unavailable = [CitationState("unavailable", detail="no answer") for _ in batch]
        if self.resolver is None:
            return unavailable
        try:
            answer = list(await bounded(self.resolver.resolve(batch, context),
                                        self.config.resolve_timeout_seconds))
        except asyncio.CancelledError:
            raise
        except Exception:
            return unavailable
        valid = len(answer) == len(batch) and all(
            isinstance(a, CitationState) and a.state in {"found", "missing", "unavailable"}
            and (a.fingerprint is None or (isinstance(a.fingerprint, str)
                                           and 1 <= len(a.fingerprint) <= 100))
            for a in answer)
        return answer if valid else unavailable

    # ---- rows ------------------------------------------------------------------------ #
    @staticmethod
    def _entry(conn: Connection, owner_id: str, scope: str, note_id: str, *,
               lock: bool = False) -> JSON | None:
        """The active note of this owner and scope. An id may be shortened to a unique prefix
        of at least 8 characters, as the notices show it."""
        if not NOTE_ID.fullmatch(note_id):
            return None
        table = s.notebook_entries
        query = select(table).where(table.c.owner_id == owner_id, table.c.scope == scope,
                                    table.c.state == "active")
        query = query.where(table.c.id == note_id if len(note_id) == 32
                            else table.c.id.like(note_id + "%"))
        if lock:
            query = query.with_for_update()
        rows = conn.execute(query.limit(2)).mappings().all()
        return dict(rows[0]) if len(rows) == 1 else None

    @staticmethod
    def _stored_citations(conn: Connection, entry_id: str, revision: int) -> list[JSON]:
        table = s.notebook_citations
        return [dict(r) for r in conn.execute(select(table).where(
            table.c.entry_id == entry_id, table.c.revision == revision).order_by(
            table.c.ordinal)).mappings()]

    @staticmethod
    def _watch(conn: Connection, store: Store, conversation_id: str, entry_id: str,
               now: float) -> None:
        conn.execute(store._insert_ignore(s.notebook_watch, {
            "conversation_id": conversation_id, "entry_id": entry_id, "seen_at": now}))
        conn.execute(update(s.notebook_watch).where(
            s.notebook_watch.c.conversation_id == conversation_id,
            s.notebook_watch.c.entry_id == entry_id).values(seen_at=now))

    def _saved(self, conn: Connection, entry_id: str, revision: int, action: str) -> ToolResult:
        if action == "delete":
            return ToolResult(f"Deleted note {entry_id} (revision {revision}).")
        rows = self._stored_citations(conn, entry_id, revision)
        verified = sum(1 for r in rows if r["fingerprint"] is not None)
        return ToolResult(f"Saved note {entry_id} (revision {revision}). Citations: "
                          f"{verified} verified, {len(rows) - verified} could not be checked.")

    def _replayed(self, conn: Connection, execution_key: str) -> ToolResult | None:
        table = s.notebook_versions
        row = conn.execute(select(table).where(table.c.execution_key == execution_key)
                           ).mappings().first()
        return self._saved(conn, row["entry_id"], row["revision"], row["action"]) if row else None

    # ---- the tool -------------------------------------------------------------------- #
    async def call(self, context: ToolContext, arguments: JSON) -> ToolResult:
        if not context.owner_id:
            return _error("The notebook needs the conversation's owner.")
        action = arguments["action"]
        if action == "list":
            return await self._list(context, arguments)
        if action == "read":
            return await self._read(context, arguments)
        return await self._change(context, arguments, action)

    async def _list(self, context: ToolContext, arguments: JSON) -> ToolResult:
        owner_id, scope = str(context.owner_id), scope_of(context)
        category = arguments.get("category")
        if category is not None and category not in self.config.categories:
            return _error("Unknown category; use one of: " + ", ".join(self.config.categories))
        table = s.notebook_entries

        def operation(conn: Connection) -> list[JSON]:
            query = select(table).where(table.c.owner_id == owner_id, table.c.scope == scope,
                                        table.c.state == "active")
            if category is not None:
                query = query.where(table.c.category == category)
            return [dict(r) for r in conn.execute(query.order_by(
                table.c.updated_at.desc(), table.c.id).limit(int(arguments.get("limit", 50)))).mappings()]
        rows = await self.store.call(operation, write=False)
        if not rows:
            return ToolResult("The notebook has no notes" + (f" in {category}." if category else "."))
        return ToolResult("\n".join(
            f"{r['id']} · {r['category']} · rev {r['revision']} · {r['title']} · "
            f"updated {_date(r['updated_at'])}" for r in rows))

    async def _read(self, context: ToolContext, arguments: JSON) -> ToolResult:
        owner_id, scope = str(context.owner_id), scope_of(context)
        note_id = str(arguments["id"])

        def operation(conn: Connection) -> tuple[JSON, list[JSON]] | None:
            entry = self._entry(conn, owner_id, scope, note_id)
            if entry is None:
                return None
            self._watch(conn, self.store, context.conversation_id, entry["id"], self.store._now(conn))
            return entry, self._stored_citations(conn, entry["id"], entry["revision"])
        found = await self.store.call(operation)
        if found is None:
            return _unknown(note_id)
        entry, stored = found
        states = await self.resolve(
            [Citation(r["kind"], r["path"], r["target"], r["line"]) for r in stored],
            ResolveContext(owner_id, context.conversation_id, context.identity))
        return ToolResult(self._render(entry, stored, states))

    def _render(self, entry: JSON, stored: list[JSON], states: list[CitationState]) -> str:
        marks: dict[int, list[str]] = {}
        present: list[str] = []
        for row, state in zip(stored, states, strict=True):
            status = citation_status(row["fingerprint"], state)
            if status == "OK":
                continue
            marks.setdefault(int(row["line"]), []).append(
                f"{status} {render_citation(row['kind'], row['path'], row['target'])}")
            if status not in present:
                present.append(status)
        lines = [f"Note {entry['id']} · revision {entry['revision']} · {entry['category']} · "
                 f'"{entry["title"]}"', f"Updated {_date(entry['updated_at'])}", "---"]
        for number, text in enumerate(str(entry["body"]).split("\n"), start=1):
            lines.append(f"{number}  {text}" + (
                "   <-- " + "; ".join(marks[number]) if number in marks else ""))
        lines.append("---")
        lines.extend(STATUS_HINTS[status] for status in ("CHANGED", "MISSING", "UNVERIFIED")
                     if status in present)
        text = "\n".join(lines)
        if len(text) > self.tool_budget_chars:
            text = text[:self.tool_budget_chars - 40] + "\n[truncated to the tool budget]"
        return text

    async def _change(self, context: ToolContext, arguments: JSON, action: str) -> ToolResult:
        owner_id, scope = str(context.owner_id), scope_of(context)
        config = self.config
        category, title, body = arguments.get("category"), arguments.get("title"), arguments.get("body")
        note_id = arguments.get("id")
        if category is not None and category not in config.categories:
            return _error("Unknown category; use one of: " + ", ".join(config.categories))
        citations: list[Citation] = []
        states: list[CitationState] = []
        if body is not None:
            if len(body) > self.body_limit:
                return _error(f"The note is too long ({len(body)} characters; the limit is "
                              f"{self.body_limit}). Shorten it or split it into several notes.")
            citations, problems = parse_citations(body)
            if problems:
                shown = problems[:10] + ([f"... and {len(problems) - 10} more"]
                                         if len(problems) > 10 else [])
                return _error("These citations are not valid:\n" + "\n".join(shown))
            if len(citations) > config.max_citations:
                return _error(f"A note holds at most {config.max_citations} citations.")
            if citations:
                states = await self.resolve(citations, ResolveContext(
                    owner_id, context.conversation_id, context.identity))
                gone = [f"line {c.line} {render_citation(c.kind, c.path, c.target)}"
                        for c, state in zip(citations, states, strict=True) if state.state == "missing"]
                if gone:
                    return _error("These citations point at nothing: " + "; ".join(gone[:10])
                                  + ". Check the path and name, or cite what exists.")

        key = context.execution_key
        entries, versions, cites = s.notebook_entries, s.notebook_versions, s.notebook_citations

        def operation(conn: Connection) -> tuple[ToolResult, list[Event]]:
            replay = self._replayed(conn, key)
            if replay is not None:
                return replay, []
            now = self.store._now(conn)
            if action == "write":
                active = conn.scalar(select(func.count()).select_from(entries).where(
                    entries.c.owner_id == owner_id, entries.c.scope == scope,
                    entries.c.state == "active"))
                if int(active or 0) >= config.max_entries_per_scope:
                    return _error(f"The notebook is full ({config.max_entries_per_scope} notes). "
                                  "Delete or merge notes first."), []
                entry_id, revision = uuid4().hex, 1
                conn.execute(insert(entries).values(
                    id=entry_id, owner_id=owner_id, scope=scope, category=category, title=title,
                    body=body, revision=1, state="active", created_at=now, updated_at=now))
                new = {"category": category, "title": title, "body": body}
            else:
                entry = self._entry(conn, owner_id, scope, str(note_id), lock=True)
                if entry is None:
                    return _unknown(str(note_id)), []
                replay = self._replayed(conn, key)        # another worker finished this call
                if replay is not None:
                    return replay, []
                if entry["revision"] != arguments.get("expected_revision"):
                    return _error(f"This note is at revision {entry['revision']}; read it again "
                                  "before editing."), []
                protected = entry["category"] in config.protected_categories
                if action == "delete" and protected:
                    return _error(f"Notes in {entry['category']} cannot be deleted."), []
                if action == "edit" and protected and category not in {None, entry["category"]}:
                    return _error(f"Notes in {entry['category']} cannot be moved to "
                                  "another category."), []
                entry_id, revision = entry["id"], int(entry["revision"]) + 1
                new = {"category": category or entry["category"], "title": title or entry["title"],
                       "body": body if body is not None else entry["body"]}
                conn.execute(update(entries).where(entries.c.id == entry_id).values(
                    **new, revision=revision, updated_at=now,
                    state="deleted" if action == "delete" else "active"))
            conn.execute(insert(versions).values(
                entry_id=entry_id, revision=revision, action=action, **new, execution_key=key,
                source_conversation=context.conversation_id, source_run=context.run_id,
                created_at=now))
            if action == "delete":
                pass
            elif action == "edit" and body is None:
                for row in self._stored_citations(conn, entry_id, revision - 1):
                    conn.execute(insert(cites).values(**{**row, "revision": revision}))
            else:
                for ordinal, (citation, state) in enumerate(zip(citations, states, strict=False)):
                    conn.execute(insert(cites).values(
                        entry_id=entry_id, revision=revision, ordinal=ordinal, line=citation.line,
                        kind=citation.kind, path=citation.path, target=citation.target,
                        fingerprint=state.fingerprint if state.state == "found" else None))
                if citations and not states:      # defensive: never store a citation unchecked
                    raise RuntimeError("citations were not resolved")
            if action != "delete":
                self._watch(conn, self.store, context.conversation_id, entry_id, now)
            event = self.store._event(conn, context.conversation_id, "notebook.changed", {
                "entry_id": entry_id, "revision": revision, "action": action,
                "category": new["category"]}, context.run_id)
            return self._saved(conn, entry_id, revision, action), [event]
        try:
            result, events = await self.store.call(operation)
        except IntegrityError:
            # Two workers ran the same call at once; the other one committed.
            replay = await self.store.call(lambda conn: self._replayed(conn, key), write=False)
            if replay is None:
                raise
            return replay
        await self.events.publish(events)
        return result

    # ---- what the hooks read ---------------------------------------------------------- #
    async def titles(self, context: BoundaryContext) -> list[NoteTitle]:
        """Newest first, at most ``index_limit``."""
        scope = scope_for(context.identity, context.conversation_id)
        table = s.notebook_entries

        def operation(conn: Connection) -> list[NoteTitle]:
            return [NoteTitle(r["id"], r["category"], r["title"]) for r in conn.execute(select(
                table.c.id, table.c.category, table.c.title).where(
                table.c.owner_id == context.owner_id, table.c.scope == scope,
                table.c.state == "active").order_by(table.c.updated_at.desc(), table.c.id).limit(
                self.config.index_limit)).mappings()]
        return await self.store.call(operation, write=False)

    async def watched_citations(self, context: BoundaryContext) -> list[WatchedCitation]:
        """The stored citations of the notes this conversation used, most recent first."""
        scope = scope_for(context.identity, context.conversation_id)
        entries, watch = s.notebook_entries, s.notebook_watch

        def operation(conn: Connection) -> list[WatchedCitation]:
            watched = conn.execute(select(entries).join(
                watch, watch.c.entry_id == entries.c.id).where(
                watch.c.conversation_id == context.conversation_id,
                entries.c.owner_id == context.owner_id, entries.c.scope == scope,
                entries.c.state == "active").order_by(watch.c.seen_at.desc(), entries.c.id).limit(
                self.config.watch_limit)).mappings().all()
            found: list[WatchedCitation] = []
            for entry in watched:
                for row in self._stored_citations(conn, entry["id"], entry["revision"]):
                    if len(found) >= MAX_RESOLVE_BATCH:
                        return found
                    found.append(WatchedCitation(
                        entry["id"], entry["title"], int(entry["revision"]), int(row["ordinal"]),
                        int(row["line"]), row["kind"], row["path"], row["target"],
                        row["fingerprint"]))
            return found
        return await self.store.call(operation, write=False)

    # ---- the host's view --------------------------------------------------------------- #
    async def list_notes(self, owner_id: str, scope: str, *, category: str | None = None,
                         limit: int = 100) -> list[JSON]:
        table = s.notebook_entries

        def operation(conn: Connection) -> list[JSON]:
            query = select(table).where(table.c.owner_id == owner_id, table.c.scope == scope,
                                        table.c.state == "active")
            if category is not None:
                query = query.where(table.c.category == category)
            return [dict(r) for r in conn.execute(query.order_by(
                table.c.updated_at.desc(), table.c.id).limit(max(1, min(limit, 500)))).mappings()]
        return await self.store.call(operation, write=False)

    @staticmethod
    def _owned(conn: Connection, owner_id: str, note_id: str, *, lock: bool = False) -> JSON:
        query = select(s.notebook_entries).where(s.notebook_entries.c.id == note_id)
        if lock:
            query = query.with_for_update()
        row = conn.execute(query).mappings().first()
        if row is None or not hmac.compare_digest(str(row["owner_id"]).encode(), owner_id.encode()):
            raise UnknownNote(note_id)
        return dict(row)

    async def read_note(self, owner_id: str, note_id: str) -> JSON:
        def operation(conn: Connection) -> JSON:
            entry = self._owned(conn, owner_id, note_id)
            versions = [dict(r) for r in conn.execute(select(s.notebook_versions).where(
                s.notebook_versions.c.entry_id == note_id).order_by(
                s.notebook_versions.c.revision)).mappings()]
            citations = [dict(r) for r in conn.execute(select(s.notebook_citations).where(
                s.notebook_citations.c.entry_id == note_id).order_by(
                s.notebook_citations.c.revision, s.notebook_citations.c.ordinal)).mappings()]
            return {**entry, "versions": versions, "citations": citations}
        return await self.store.call(operation, write=False)

    async def delete_note(self, owner_id: str, note_id: str) -> JSON:
        """The host may delete any note, protected categories included. Every version stays."""
        def operation(conn: Connection) -> JSON:
            entry = self._owned(conn, owner_id, note_id, lock=True)
            if entry["state"] == "deleted":
                return entry
            now, revision = self.store._now(conn), int(entry["revision"]) + 1
            conn.execute(update(s.notebook_entries).where(s.notebook_entries.c.id == note_id).values(
                state="deleted", revision=revision, updated_at=now))
            conn.execute(insert(s.notebook_versions).values(
                entry_id=note_id, revision=revision, action="delete", category=entry["category"],
                title=entry["title"], body=entry["body"], execution_key=None,
                source_conversation=None, source_run=None, created_at=now))
            return {**entry, "state": "deleted", "revision": revision, "updated_at": now}
        return await self.store.call(operation)


def fit_index(rows: Sequence[NoteTitle], limit: int = 2000) -> str:
    """``id category: title`` entries, whole ones only, within a notice's size."""
    parts: list[str] = []
    used = 0
    for row in rows:
        entry = f"{row.id[:8]} {row.category}: {row.title}"
        if parts and used + len(entry) + 2 > limit - 60:
            parts.append(f"... and {len(rows) - len(parts)} more (memory action=list)")
            break
        parts.append(entry[:limit - 60])
        used += len(entry) + 2
    return "; ".join(parts)


def _key(text: str) -> str:
    """A notice key within 200 characters: a long one keeps its start and a hash of all."""
    return text if len(text) <= 200 else text[:150] + hashlib.sha256(text.encode()).hexdigest()[:16]


class NotebookIndexHook(ToolHook):
    """Shows the titles of the notes at the start of a run, and again after compaction."""

    id = "perennial.notebook.index"

    def __init__(self, notebook: Notebook) -> None:
        self.notebook = notebook

    async def boundary(self, context: BoundaryContext) -> Sequence[Notice]:
        if not context.first_of_run or self.notebook.config.index_limit == 0:
            return ()
        rows = await self.notebook.titles(context)
        if not rows:
            return ()
        text = fit_index(rows)
        digest = hashlib.sha256(text.encode()).hexdigest()[:16]
        # Shown again after compaction (the summary changes) or when the titles change.
        return (Notice(key=f"notebook-index:{context.summary_id or '-'}:{digest}",
                       heading="Your notebook (read a note with memory action=read):",
                       text=text),)


class NotebookStalenessHook(ToolHook):
    """Tells the model when code cited by a note it used has changed or disappeared."""

    id = "perennial.notebook.staleness"

    def __init__(self, notebook: Notebook) -> None:
        self.notebook = notebook
        self.timeout_seconds = notebook.config.resolve_timeout_seconds + 5

    async def boundary(self, context: BoundaryContext) -> Sequence[Notice]:
        # Built-in tools cannot change files: only an executor tool can make a note stale.
        changed_files = any(ran.family == "executor" for ran in context.tools_ran)
        if not (context.first_of_run or changed_files):
            return ()
        checks = await self.notebook.watched_citations(context)
        if not checks:
            return ()
        states = await self.notebook.resolve(checks, ResolveContext(
            context.owner_id, context.conversation_id, context.identity))
        notices: list[Notice] = []
        for item, state in zip(checks, states, strict=True):
            status = citation_status(item.fingerprint, state)
            if status not in {"CHANGED", "MISSING"}:
                continue                                         # never notify UNVERIFIED
            current = state.fingerprint or "-"
            notices.append(Notice(
                key=_key(f"notebook:{item.entry_id}:{item.revision}:{item.ordinal}:{status}:{current}"),
                heading=("Code cited by notes you used has changed. Read the note, check the "
                         "code, then edit or delete the note:"),
                text=f'"{item.title[:100]}" ({item.entry_id[:8]}, rev {item.revision}) '
                     f"line {item.line}: {status} "
                     f"{render_citation(item.kind, item.path[:300], (item.target or '')[:300] or None)}"))
        return notices
