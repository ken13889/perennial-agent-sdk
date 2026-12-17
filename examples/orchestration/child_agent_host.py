"""Durable host store and reference child-agent adapter.

The SDK core stays backend-neutral: this module implements the host-owned mapping for
a tool that launches another agent. Every logical invocation is a fresh child
conversation/run, keyed by ``(owner_id, parent_execution_key)``. A reservation is
committed before invoking the child route, so a crash before or after child acceptance
is recovered by repeating the same idempotent enqueue or reading its request receipt.

The reference adapter uses ``deduplicated_launch`` and passive observation: starting
it creates or retrieves the short-lived reservation and returns an operational
``awaiting_external`` job without holding a live observer lease.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from perennial_agent import (
    AdapterStatus,
    ExecutionIdentity,
    RemoteOperation,
    ToolAttemptRef,
    ToolContext,
    ToolResult,
)
from perennial_agent.recovery import (
    Attached,
    ConfirmedAbsent,
    Finished,
    RecoveryProbe,
    Unavailable,
    UnknownOutcome,
)


class ChildEnvironmentOffline(Exception):
    """The child environment is currently unreachable; the reservation stays pending."""


class ChildContractViolation(Exception):
    """A duplicate enqueue or binding returned a different run identity."""


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class HostStore:
    """Separate durable host database; it is not part of the SDK schema revision."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _initialize(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS child_links (
                    owner_id TEXT NOT NULL,
                    parent_execution_key TEXT NOT NULL,
                    parent_conversation_id TEXT NOT NULL,
                    parent_run_id TEXT NOT NULL,
                    parent_identity TEXT NOT NULL,
                    child_owner_id TEXT NOT NULL,
                    child_conversation_id TEXT NOT NULL UNIQUE,
                    child_request_id TEXT NOT NULL,
                    child_run_id TEXT,
                    child_identity TEXT NOT NULL,
                    child_route TEXT NOT NULL,
                    operation_name TEXT NOT NULL,
                    request_fingerprint TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    depth INTEGER NOT NULL DEFAULT 0,
                    phase TEXT NOT NULL DEFAULT 'reserved',
                    cancellation_requested_at REAL,
                    cancellation_confirmed_at REAL,
                    delivery_state TEXT NOT NULL DEFAULT 'pending',
                    terminal_state TEXT,
                    terminal_content TEXT,
                    terminal_is_error INTEGER NOT NULL DEFAULT 0,
                    attention TEXT,
                    next_due_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (owner_id, parent_execution_key)
                );
                CREATE INDEX IF NOT EXISTS ix_child_links_run ON child_links(child_run_id);
                CREATE INDEX IF NOT EXISTS ix_child_links_due
                    ON child_links(phase, next_due_at, owner_id);
                CREATE INDEX IF NOT EXISTS ix_child_links_parent
                    ON child_links(owner_id, parent_conversation_id, parent_run_id);
                """
            )
        finally:
            conn.close()

    # -- reservation and binding -----------------------------------------
    async def reserve(self, *, owner_id: str, parent_execution_key: str,
                      parent_conversation_id: str, parent_run_id: str,
                      parent_identity: str, child_owner_id: str,
                      child_identity: str, child_route: str, operation_name: str,
                      request_fingerprint: str, prompt: str, depth: int) -> tuple[dict, bool]:
        def operation() -> tuple[dict, bool]:
            now = time.time()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM child_links WHERE owner_id=? AND parent_execution_key=?",
                    (owner_id, parent_execution_key),
                ).fetchone()
                if row is not None:
                    existing = dict(row)
                    if (existing["request_fingerprint"] != request_fingerprint
                            or existing["child_identity"] != child_identity
                            or existing["child_owner_id"] != child_owner_id
                            or existing["child_route"] != child_route):
                        conn.execute("ROLLBACK")
                        raise ChildContractViolation(
                            "The duplicate reservation's fingerprint or pinned identity differs")
                    conn.execute("COMMIT")
                    return existing, False
                child_conversation_id = "child-" + hashlib.sha256(
                    f"{owner_id}:{parent_execution_key}:conversation".encode()).hexdigest()[:24]
                child_request_id = "child-req-" + hashlib.sha256(
                    f"{owner_id}:{parent_execution_key}:request".encode()).hexdigest()[:24]
                conn.execute(
                    """
                    INSERT INTO child_links (
                        owner_id, parent_execution_key, parent_conversation_id,
                        parent_run_id, parent_identity, child_owner_id,
                        child_conversation_id, child_request_id, child_identity,
                        child_route, operation_name, request_fingerprint, prompt, depth,
                        phase, next_due_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'reserved', ?, ?, ?)
                    """,
                    (owner_id, parent_execution_key, parent_conversation_id,
                     parent_run_id, parent_identity, child_owner_id,
                     child_conversation_id, child_request_id, child_identity,
                     child_route, operation_name, request_fingerprint, prompt, depth,
                     now, now, now),
                )
                created = conn.execute(
                    "SELECT * FROM child_links WHERE owner_id=? AND parent_execution_key=?",
                    (owner_id, parent_execution_key),
                ).fetchone()
                conn.execute("COMMIT")
                return dict(created), True
            finally:
                conn.close()
        return await asyncio.to_thread(operation)

    async def get(self, owner_id: str, parent_execution_key: str) -> dict | None:
        def operation() -> dict | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM child_links WHERE owner_id=? AND parent_execution_key=?",
                    (owner_id, parent_execution_key),
                ).fetchone()
                return dict(row) if row is not None else None
            finally:
                conn.close()
        return await asyncio.to_thread(operation)

    async def get_by_run(self, run_id: str) -> dict | None:
        def operation() -> dict | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT * FROM child_links WHERE child_run_id=? LIMIT 1",
                    (run_id,),
                ).fetchone()
                return dict(row) if row is not None else None
            finally:
                conn.close()
        return await asyncio.to_thread(operation)

    async def bind_child_run(self, owner_id: str, parent_execution_key: str,
                             child_run_id: str) -> dict:
        def operation() -> dict:
            now = time.time()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM child_links WHERE owner_id=? AND parent_execution_key=?",
                    (owner_id, parent_execution_key),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise ChildContractViolation("Reservation disappeared")
                current = dict(row)
                existing = current["child_run_id"]
                if existing is not None and existing != child_run_id:
                    conn.execute("ROLLBACK")
                    raise ChildContractViolation(
                        "A different child run ID was returned for the reserved request")
                conn.execute(
                    """UPDATE child_links
                       SET child_run_id=?, phase=CASE WHEN phase='reserved' THEN 'accepted' ELSE phase END,
                           next_due_at=?, updated_at=?
                       WHERE owner_id=? AND parent_execution_key=?""",
                    (child_run_id, now, now, owner_id, parent_execution_key),
                )
                updated = conn.execute(
                    "SELECT * FROM child_links WHERE owner_id=? AND parent_execution_key=?",
                    (owner_id, parent_execution_key),
                ).fetchone()
                conn.execute("COMMIT")
                return dict(updated)
            finally:
                conn.close()
        return await asyncio.to_thread(operation)

    async def request_cancellation(self, owner_id: str, parent_execution_key: str) -> dict | None:
        def operation() -> dict | None:
            now = time.time()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM child_links WHERE owner_id=? AND parent_execution_key=?",
                    (owner_id, parent_execution_key),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return None
                current = dict(row)
                if current["terminal_state"] is None and current["cancellation_requested_at"] is None:
                    conn.execute(
                        """UPDATE child_links
                           SET cancellation_requested_at=?, next_due_at=?, updated_at=?
                           WHERE owner_id=? AND parent_execution_key=?""",
                        (now, now, now, owner_id, parent_execution_key),
                    )
                conn.execute("COMMIT")
                return await_get(conn, owner_id, parent_execution_key)
            finally:
                conn.close()
        return await asyncio.to_thread(operation)

    async def confirm_cancellation(self, owner_id: str, parent_execution_key: str) -> None:
        def operation() -> None:
            conn = self._connect()
            try:
                conn.execute(
                    """UPDATE child_links SET cancellation_confirmed_at=?, updated_at=?
                       WHERE owner_id=? AND parent_execution_key=?""",
                    (time.time(), time.time(), owner_id, parent_execution_key),
                )
            finally:
                conn.close()
        await asyncio.to_thread(operation)

    async def record_observation(self, owner_id: str, parent_execution_key: str, *,
                                 phase: str | None = None, attention: str | None = None,
                                 next_due_at: float | None = None) -> None:
        def operation() -> None:
            now = time.time()
            conn = self._connect()
            try:
                conn.execute(
                    """UPDATE child_links
                       SET phase=COALESCE(?, phase), attention=?,
                           next_due_at=COALESCE(?, next_due_at), updated_at=?
                       WHERE owner_id=? AND parent_execution_key=?""",
                    (phase, attention, next_due_at, now, owner_id, parent_execution_key),
                )
            finally:
                conn.close()
        await asyncio.to_thread(operation)

    async def record_terminal(self, owner_id: str, parent_execution_key: str, *,
                              child_run_id: str | None, state: str, content: str,
                              is_error: bool) -> dict:
        def operation() -> dict:
            now = time.time()
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM child_links WHERE owner_id=? AND parent_execution_key=?",
                    (owner_id, parent_execution_key),
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    raise ChildContractViolation("Reservation disappeared")
                current = dict(row)
                if child_run_id is not None:
                    existing = current["child_run_id"]
                    if existing is not None and existing != child_run_id:
                        conn.execute("ROLLBACK")
                        raise ChildContractViolation(
                            "Terminal observation names a different child run")
                if current["terminal_state"] is None:
                    conn.execute(
                        """UPDATE child_links
                           SET child_run_id=COALESCE(child_run_id, ?), phase='terminal',
                               delivery_state='pending', terminal_state=?,
                               terminal_content=?, terminal_is_error=?,
                               attention=NULL, next_due_at=0, updated_at=?
                           WHERE owner_id=? AND parent_execution_key=?""",
                        (child_run_id, state, content, int(bool(is_error)), now,
                         owner_id, parent_execution_key),
                    )
                updated = conn.execute(
                    "SELECT * FROM child_links WHERE owner_id=? AND parent_execution_key=?",
                    (owner_id, parent_execution_key),
                ).fetchone()
                conn.execute("COMMIT")
                return dict(updated)
            finally:
                conn.close()
        return await asyncio.to_thread(operation)

    async def mark_delivered(self, owner_id: str, parent_execution_key: str) -> None:
        def operation() -> None:
            conn = self._connect()
            try:
                conn.execute(
                    """UPDATE child_links SET delivery_state='delivered', updated_at=?
                       WHERE owner_id=? AND parent_execution_key=?""",
                    (time.time(), owner_id, parent_execution_key),
                )
            finally:
                conn.close()
        await asyncio.to_thread(operation)

    async def due_links(self, *, owner_id: str | None = None, now: float | None = None,
                        limit: int = 50, after: tuple[float, str, str] | None = None) -> list[dict]:
        """Outstanding host intents, deterministically paged by (next_due_at, owner, key)."""
        cutoff = time.time() if now is None else float(now)

        def operation() -> list[dict]:
            conn = self._connect()
            try:
                query = (
                    "SELECT * FROM child_links WHERE terminal_state IS NULL "
                    "AND next_due_at <= ?"
                )
                params: list[Any] = [cutoff]
                if owner_id is not None:
                    query += " AND owner_id=?"
                    params.append(owner_id)
                if after is not None:
                    t, o, k = after
                    query += (" AND (next_due_at > ? OR (next_due_at = ? AND (owner_id > ? OR "
                              "(owner_id = ? AND parent_execution_key > ?))))")
                    params.extend([t, t, o, o, k])
                query += " ORDER BY next_due_at, owner_id, parent_execution_key LIMIT ?"
                params.append(max(1, min(limit, 500)))
                return [dict(r) for r in conn.execute(query, params).fetchall()]
            finally:
                conn.close()
        return await asyncio.to_thread(operation)

    async def children_of(self, *, owner_id: str, conversation_id: str,
                          limit: int = 50, after: str | None = None) -> list[dict]:
        """One bounded page of direct children for graph visibility (owner isolated)."""
        def operation() -> list[dict]:
            conn = self._connect()
            try:
                params: list[Any] = [owner_id, conversation_id]
                query = ("SELECT * FROM child_links WHERE owner_id=? AND parent_conversation_id=?")
                if after is not None:
                    query += " AND parent_execution_key > ?"
                    params.append(after)
                query += " ORDER BY parent_execution_key LIMIT ?"
                params.append(max(1, min(limit, 500)))
                return [dict(r) for r in conn.execute(query, params).fetchall()]
            finally:
                conn.close()
        return await asyncio.to_thread(operation)

    async def depth_of_conversation(self, owner_id: str, conversation_id: str) -> int:
        link = await self.link_for_child_conversation(owner_id, conversation_id)
        return int(link["depth"]) if link is not None else 0

    async def link_for_child_conversation(self, owner_id: str, conversation_id: str) -> dict | None:
        def operation() -> dict | None:
            conn = self._connect()
            try:
                row = conn.execute(
                    """SELECT * FROM child_links
                       WHERE owner_id=? AND child_conversation_id=? LIMIT 1""",
                    (owner_id, conversation_id),
                ).fetchone()
                return dict(row) if row is not None else None
            finally:
                conn.close()
        return await asyncio.to_thread(operation)

    async def fan_out(self, owner_id: str, parent_conversation_id: str,
                      parent_run_id: str) -> int:
        def operation() -> int:
            conn = self._connect()
            try:
                row = conn.execute(
                    """SELECT COUNT(*) FROM child_links
                       WHERE owner_id=? AND parent_conversation_id=? AND parent_run_id=?""",
                    (owner_id, parent_conversation_id, parent_run_id),
                ).fetchone()
                return int(row[0])
            finally:
                conn.close()
        return await asyncio.to_thread(operation)

    async def descendants(self, *, owner_id: str, conversation_id: str,
                          limit: int = 100) -> list[dict]:
        """Bounded breadth-first traversal with a visited set; never recursive SQL."""
        found: list[dict] = []
        visited = {conversation_id}
        frontier = [conversation_id]
        after: str | None = None
        while frontier and len(found) < limit:
            current = frontier.pop(0)
            after = None
            while len(found) < limit:
                page = await self.children_of(
                    owner_id=owner_id, conversation_id=current,
                    limit=min(50, limit - len(found)), after=after)
                if not page:
                    break
                for link in page:
                    if link["child_conversation_id"] in visited:
                        continue
                    visited.add(link["child_conversation_id"])
                    found.append(link)
                    frontier.append(link["child_conversation_id"])
                if len(page) < 50:
                    break
                after = page[-1]["parent_execution_key"]
        return found


def await_get(conn: sqlite3.Connection, owner_id: str, key: str) -> dict | None:
    """Read a row inside an open transaction before commit."""
    row = conn.execute(
        "SELECT * FROM child_links WHERE owner_id=? AND parent_execution_key=?",
        (owner_id, key),
    ).fetchone()
    return dict(row) if row is not None else None


class SDKChildRoute:
    """An authenticated child SDK route (a separate environment/worker may own it)."""

    def __init__(self, *, operation_name: str, owner_id: str,
                 identity: ExecutionIdentity, sdk_provider,
                 route_key: str | None = None) -> None:
        self.operation_name = operation_name
        self.owner_id = owner_id
        self.identity = identity
        self.route_key = route_key or identity.agent_id or operation_name
        self.sdk_provider = sdk_provider

    async def _sdk(self):
        sdk = self.sdk_provider()
        if asyncio.iscoroutine(sdk):
            sdk = await sdk
        if sdk is None:
            raise ChildEnvironmentOffline("No worker is reachable in this child environment")
        return sdk

    async def accept(self, *, owner_id: str, conversation_id: str, request_id: str,
                     prompt: str, identity: ExecutionIdentity,
                     correlation_id: str | None) -> str:
        sdk = await self._sdk()
        owner = sdk.as_owner(owner_id)
        try:
            existing = await sdk.store.conversation(conversation_id)
        except KeyError:
            existing = None
        if existing is not None:
            stored_identity = ExecutionIdentity.from_json(
                (existing.get("context") or {}).get("identity"))
            if existing["owner_id"] != owner_id or stored_identity != identity:
                raise ChildContractViolation(
                    "The existing child conversation has a different owner or identity")
        else:
            await owner.create_conversation(conversation_id, identity=identity)
        receipt = await owner.enqueue(
            conversation_id, prompt, request_id=request_id, identity=identity,
            when_busy="queue", correlation_id=correlation_id)
        run_id = getattr(receipt, "run_id", None)
        if run_id is None and isinstance(receipt, dict):
            run_id = receipt.get("run_id")
        if not run_id:
            request = await owner.get_queued_request(conversation_id, request_id)
            run_id = request.get("run_id") if isinstance(request, dict) else None
        if not run_id:
            raise ChildContractViolation("Child enqueue returned no run identity")
        return str(run_id)

    async def inspect(self, *, owner_id: str, conversation_id: str,
                      run_id: str) -> dict:
        sdk = await self._sdk()
        owner = sdk.as_owner(owner_id)
        try:
            result = await owner.get_run_result(conversation_id, run_id)
        except Exception as exc:
            if isinstance(exc, KeyError):
                raise
            # Conversation or run not present yet: it may be applying acceptance.
            return {"status": "queued", "content": None, "attention": None}
        status = result.status
        attention = None
        if status in {"waiting_authorization"}:
            attention = "awaiting_authorization"
        elif status in {"needs_recovery", "paused", "suspended"}:
            attention = result.reason or status
        return {
            "status": status,
            "content": result.content,
            "reason": result.reason,
            "attention": attention,
        }

    async def cancel(self, *, owner_id: str, conversation_id: str, run_id: str) -> None:
        sdk = await self._sdk()
        await sdk.as_owner(owner_id).cancel(
            conversation_id, run_id=run_id, reason="parent cancellation")


@dataclass(frozen=True, slots=True)
class ChildRouteConfig:
    route: SDKChildRoute
    prompt_template: str = "Complete the delegated task."
    max_depth: int = 3
    max_children_per_run: int = 8


class ChildAgentAdapter:
    """Reference ``RecoverableExecutionAdapter`` backed by the durable host store."""

    name = "child-agent"
    deduplicates_launch = True
    recovery_policy = "deduplicated_launch"

    def __init__(self, host: HostStore, config: ChildRouteConfig, *,
                 poll_interval_seconds: float = 0.05) -> None:
        self.host = host
        self.config = config
        self.poll_interval_seconds = poll_interval_seconds
        self.route = config.route
        self.name = self.route.operation_name

    def _owner(self, context: ToolContext) -> str:
        return context.owner_id or self.route.owner_id

    def _handle(self, owner_id: str, execution_key: str) -> str:
        return f"child_link:{owner_id}:{execution_key}"

    def _parse_handle(self, operation_id: str) -> tuple[str, str] | None:
        parts = operation_id.split(":", 2)
        if len(parts) != 3 or parts[0] != "child_link":
            return None
        return parts[1], parts[2]

    def _fingerprint(self, *, arguments: dict, context: ToolContext, owner_id: str,
                     depth: int) -> str:
        parent_identity = context.identity.to_json() if context.identity is not None else {}
        payload = {
            "arguments": arguments,
            "operation": self.route.operation_name,
            "parent": {
                "conversation_id": context.conversation_id,
                "run_id": context.run_id,
                "owner_id": owner_id,
                "identity": parent_identity,
            },
            "child": {
                "owner_id": self.route.owner_id,
                "identity": self.route.identity.to_json(),
                "route": self.route.route_key,
            },
            "depth": depth,
        }
        return hashlib.sha256(_canonical(payload).encode()).hexdigest()

    def _prompt(self, arguments: dict) -> str:
        return (self.config.prompt_template + "\n\n" + json.dumps(
            arguments, sort_keys=True, ensure_ascii=False)).strip()

    async def start(self, arguments: dict, controller, *,
                    context: ToolContext) -> RemoteOperation:
        owner_id = self._owner(context)
        existing = await self.host.get(owner_id, context.execution_key)
        if existing is not None:
            # A same-call retry reuses the reservation; budgets applied when it was
            # first created and must not reject the retry at the limit.
            depth = int(existing["depth"])
        else:
            depth = await self.host.depth_of_conversation(owner_id, context.conversation_id) + 1
            if depth > self.config.max_depth:
                raise ValueError("Child invocation depth budget exceeded")
            fan_out = await self.host.fan_out(
                owner_id, context.conversation_id, context.run_id)
            if fan_out >= self.config.max_children_per_run:
                raise ValueError("Child fan-out budget exceeded")
        fingerprint = self._fingerprint(
            arguments=arguments, context=context, owner_id=owner_id, depth=depth)
        link, _created = await self.host.reserve(
            owner_id=owner_id,
            parent_execution_key=context.execution_key,
            parent_conversation_id=context.conversation_id,
            parent_run_id=context.run_id,
            parent_identity=_canonical(
                context.identity.to_json() if context.identity is not None else {}),
            child_owner_id=self.route.owner_id,
            child_identity=_canonical(self.route.identity.to_json()),
            child_route=self.route.route_key,
            operation_name=self.route.operation_name,
            request_fingerprint=fingerprint,
            prompt=self._prompt(arguments),
            depth=depth,
        )
        handle = self._handle(owner_id, context.execution_key)
        # Acceptance is attempted, but a crash or offline environment leaves the
        # reservation as the durable remote operation handle for recovery.
        try:
            await self._ensure_accepted(link, correlation_id=context.correlation_id)
        except ChildEnvironmentOffline:
            await self.host.record_observation(
                owner_id, context.execution_key, phase="reserved",
                attention="child_environment_offline", next_due_at=time.time())
        return RemoteOperation(handle, detail={"phase": link["phase"]})

    async def _ensure_accepted(self, link: dict, *, correlation_id: str | None = None) -> dict:
        if link.get("child_run_id"):
            return link
        identity = ExecutionIdentity.from_json(json.loads(link["child_identity"])) \
            if link["child_identity"] not in ("null", "") else None
        try:
            run_id = await self.route.accept(
                owner_id=link["child_owner_id"],
                conversation_id=link["child_conversation_id"],
                request_id=link["child_request_id"],
                prompt=link["prompt"],
                identity=identity,
                correlation_id=correlation_id,
            )
        except (ChildEnvironmentOffline, ConnectionError, OSError, TimeoutError):
            raise ChildEnvironmentOffline("Child environment is offline")
        return await self.host.bind_child_run(
            link["owner_id"], link["parent_execution_key"], run_id)

    async def _observation(self, link: dict) -> AdapterStatus:
        owner_id, key = link["owner_id"], link["parent_execution_key"]
        if link["terminal_state"] is not None:
            state = link["terminal_state"]
            return AdapterStatus(
                state, link["terminal_content"],
                bool(link["terminal_is_error"]),
                {"failure": True} if state != "completed" else {},
            )
        cancellation = link["cancellation_requested_at"] is not None
        # Retry pending acceptance when the route has become reachable.
        try:
            link = await self._ensure_accepted(link)
        except ChildEnvironmentOffline:
            await self.host.record_observation(
                owner_id, key, attention="child_environment_offline",
                next_due_at=time.time())
            return AdapterStatus(
                "awaiting_external", None, False,
                {"offline": True, "phase": link["phase"],
                 "cancellation_pending": cancellation})
        run_id = link["child_run_id"]
        if not run_id:
            return AdapterStatus("awaiting_external", None, False,
                                 {"phase": "acceptance_pending",
                                  "cancellation_pending": cancellation})
        if cancellation and link["cancellation_confirmed_at"] is None:
            try:
                await self.route.cancel(
                    owner_id=link["child_owner_id"],
                    conversation_id=link["child_conversation_id"],
                    run_id=run_id)
            except (ChildEnvironmentOffline, ConnectionError, OSError, TimeoutError):
                await self.host.record_observation(
                    owner_id, key, attention="cancellation_pending",
                    next_due_at=time.time())
                return AdapterStatus(
                    "awaiting_external", None, False,
                    {"offline": True, "cancellation_pending": True})
        try:
            observed = await self.route.inspect(
                owner_id=link["child_owner_id"],
                conversation_id=link["child_conversation_id"],
                run_id=run_id)
        except (ChildEnvironmentOffline, ConnectionError, OSError, TimeoutError):
            await self.host.record_observation(
                owner_id, key, attention="child_environment_offline",
                next_due_at=time.time())
            return AdapterStatus("awaiting_external", None, False, {"offline": True})
        status = observed.get("status")
        if status == "completed":
            content = observed.get("content") or ""
            terminal = await self.host.record_terminal(
                owner_id, key, child_run_id=run_id, state="completed",
                content=content, is_error=False)
            return AdapterStatus(
                "completed", terminal["terminal_content"], False, {})
        if status == "cancelled":
            content = observed.get("content") or ""
            await self.host.confirm_cancellation(owner_id, key)
            terminal = await self.host.record_terminal(
                owner_id, key, child_run_id=run_id, state="cancelled",
                content=content or "Child run was cancelled.", is_error=True)
            return AdapterStatus(
                "cancelled", terminal["terminal_content"], True,
                {"confirmed": True})
        if status == "failed":
            content = observed.get("content") or observed.get("reason") or ""
            terminal = await self.host.record_terminal(
                owner_id, key, child_run_id=run_id, state="failed",
                content=content or "Child run failed.", is_error=True)
            return AdapterStatus("failed", terminal["terminal_content"], True, {})
        # Non-terminal or host attention: preserve the child's recoverable state.
        attention = observed.get("attention")
        await self.host.record_observation(
            owner_id, key, phase="accepted", attention=attention,
            next_due_at=time.time() + self.poll_interval_seconds)
        detail: dict[str, Any] = {"child_state": status,
                                  "cancellation_pending": cancellation}
        if attention:
            detail["attention"] = attention
        return AdapterStatus("awaiting_external", None, False, detail)

    async def status(self, operation: RemoteOperation) -> AdapterStatus:
        parsed = self._parse_handle(operation.operation_id)
        if parsed is None:
            return AdapterStatus("uncertain", "Unrecognized child reservation handle", True)
        owner_id, key = parsed
        link = await self.host.get(owner_id, key)
        if link is None:
            return AdapterStatus("uncertain", "Child reservation is missing", True)
        return await self._observation(link)

    async def cancel(self, operation: RemoteOperation) -> AdapterStatus:
        parsed = self._parse_handle(operation.operation_id)
        if parsed is None:
            return AdapterStatus("uncertain", "Unrecognized child reservation handle", True)
        owner_id, key = parsed
        link = await self.host.get(owner_id, key)
        if link is None:
            return AdapterStatus("uncertain", "Child reservation is missing", True)
        if link["terminal_state"] is not None:
            # The child finished before cancellation took effect; report its real outcome.
            return await self._observation(link)
        link = await self.host.request_cancellation(owner_id, key) or link
        status = await self._observation(link)
        if status.state == "cancelled":
            return status
        if status.state in {"completed", "failed"}:
            return status
        return AdapterStatus(
            "awaiting_external", None, False,
            {**dict(status.detail or {}), "cancellation_pending": True,
             "confirmed": False})

    async def recover(self, attempt: ToolAttemptRef) -> RecoveryProbe:
        try:
            owner_id = self.route.owner_id
            # The handle encodes the namespace when present; execution key alone is the
            # lookup key within the configured child owner's host store.
            if attempt.remote_operation_id:
                parsed = self._parse_handle(attempt.remote_operation_id)
                if parsed is not None:
                    owner_id = parsed[0]
            link = await self.host.get(owner_id, attempt.execution_key)
        except Exception:
            return Unavailable()
        if link is None:
            return ConfirmedAbsent()
        return Attached(RemoteOperation(
            self._handle(link["owner_id"], link["parent_execution_key"]),
            detail={"phase": link["phase"]}))

    async def mark_delivered(self, owner_id: str, parent_execution_key: str) -> None:
        await self.host.mark_delivered(owner_id, parent_execution_key)
