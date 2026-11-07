from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Callable
from typing import Any, TypeVar
from uuid import uuid4

from sqlalchemy import and_, create_engine, delete, event, func, insert, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection

from . import schema as s
from .config import DatabaseConfig
from .errors import ConfigurationError, LeaseLost, PendingRun, ProtocolError
from .types import Chunk, Completion, Event, JSON, Lease, Message, ToolResult, json_text
from .types import TERMINAL_JOB_STATES

T = TypeVar("T")
SCHEMA_VERSION = 2


class Store:
    """Short transactions offloaded to bounded database threads.

    The async public API never performs blocking DB I/O on the event loop. PostgreSQL
    uses independent pooled connections; SQLite uses WAL + BEGIN IMMEDIATE. This
    intentionally uses the same transactional implementation for both engines.
    """

    def __init__(self, config: DatabaseConfig) -> None:
        self.config = config
        self.sqlite = config.url.startswith("sqlite:")
        if not self.sqlite and not config.url.startswith("postgresql+psycopg:"):
            raise ConfigurationError("Use postgresql+psycopg:// or file-backed sqlite:/// URLs")
        if self.sqlite and (":memory:" in config.url or config.url.rstrip("/") == "sqlite:"):
            raise ConfigurationError("Use file-backed SQLite, not a shared in-memory connection")
        options: JSON = {"pool_pre_ping": True, "pool_size": config.workers, "max_overflow": 0}
        if self.sqlite:
            options["connect_args"] = {"check_same_thread": False, "timeout": 30}
        self.engine = create_engine(config.url, **options)
        if self.sqlite:
            @event.listens_for(self.engine, "connect")
            def configure_sqlite(dbapi_connection: Any, _: Any) -> None:
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=30000")
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=FULL")
                cursor.close()
        self._slots = asyncio.Semaphore(config.workers)
        self._inflight: set[asyncio.Task[Any]] = set()

    async def call(self, fn: Callable[[Connection], T], *, write: bool = True) -> T:
        async with self._slots:
            task = asyncio.create_task(asyncio.to_thread(self._transaction, fn, write))
            self._inflight.add(task)
            task.add_done_callback(self._inflight.discard)
            try:
                # Python cannot cancel a database thread. Wait for the short transaction
                # before releasing the concurrency slot, even when the caller is cancelled.
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                try:
                    await task
                except Exception:
                    pass
                raise

    def _transaction(self, fn: Callable[[Connection], T], write: bool) -> T:
        with self.engine.connect() as conn:
            if self.sqlite and write:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                conn.begin()
            try:
                result = fn(conn)
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise

    def _insert_ignore(self, table: Any, values: JSON) -> Any:
        constructor = sqlite_insert if self.sqlite else pg_insert
        return constructor(table).values(**values).on_conflict_do_nothing()

    def _now(self, conn: Connection) -> float:
        expr = (func.julianday("now") - 2440587.5) * 86400 if self.sqlite else func.extract("epoch", func.clock_timestamp())
        return float(conn.scalar(select(expr)))

    async def migrate(self) -> None:
        def operation(conn: Connection) -> None:
            if not self.sqlite:
                conn.exec_driver_sql("SELECT pg_advisory_xact_lock(478614837)")
            s.versions.create(conn, checkfirst=True)
            current = conn.scalar(select(func.max(s.versions.c.version))) or 0
            if current > SCHEMA_VERSION:
                raise ConfigurationError("Database schema is newer than this SDK")
            if current == 0:
                s.metadata.create_all(conn)
                conn.execute(insert(s.versions).values(version=SCHEMA_VERSION))
                return
            # v1 -> v2 is additive: only new tables. `create_all` with checkfirst is
            # idempotent, so an interrupted migration is safe to re-run.
            if current < 2:
                s.metadata.create_all(conn, checkfirst=True)
                conn.execute(insert(s.versions).values(version=2))
        await self.call(operation)

    async def check_schema(self) -> None:
        try:
            version = await self.call(lambda c: c.scalar(select(func.max(s.versions.c.version))), write=False)
        except Exception as exc:
            raise ConfigurationError("Database is not initialized. Run python -m continuum_agent.manage migrate") from exc
        if version != SCHEMA_VERSION:
            raise ConfigurationError("Database schema version mismatch; run the migration command")

    async def close(self) -> None:
        if self._inflight:
            await asyncio.gather(*tuple(self._inflight), return_exceptions=True)
        await asyncio.to_thread(self.engine.dispose)

    async def acquire(self, resource: str, ttl: float) -> Lease | None:
        owner = str(uuid4())
        def operation(conn: Connection) -> Lease | None:
            now = self._now(conn)
            stmt = (sqlite_insert if self.sqlite else pg_insert)(s.leases).values(
                resource=resource, owner=owner, fence=1, expires_at=now + ttl,
            ).on_conflict_do_update(
                index_elements=[s.leases.c.resource],
                set_={"owner": owner, "fence": s.leases.c.fence + 1, "expires_at": now + ttl},
                where=s.leases.c.expires_at <= now,
            ).returning(s.leases.c.fence)
            fence = conn.scalar(stmt)
            return Lease(resource, owner, int(fence), ttl) if fence is not None else None
        return await self.call(operation)

    def _assert_lease(self, conn: Connection, lease: Lease) -> None:
        row = conn.execute(select(s.leases).where(s.leases.c.resource == lease.resource).with_for_update()).mappings().first()
        if row is None or row["owner"] != lease.owner or row["fence"] != lease.fence or row["expires_at"] <= self._now(conn):
            raise LeaseLost("Lease expired or was replaced by another owner")

    def _assert_scope(self, conn: Connection, lease: Lease, conversation_id: str, kind: str = "run") -> None:
        self._assert_lease(conn, lease)
        if lease.resource != kind + ":" + conversation_id:
            raise LeaseLost("Lease belongs to a different resource")

    async def renew(self, lease: Lease) -> bool:
        def operation(conn: Connection) -> bool:
            now = self._now(conn)
            return bool(conn.execute(update(s.leases).where(
                s.leases.c.resource == lease.resource, s.leases.c.owner == lease.owner,
                s.leases.c.fence == lease.fence, s.leases.c.expires_at > now,
            ).values(expires_at=now + lease.ttl)).rowcount)
        return await self.call(operation)

    async def release(self, lease: Lease) -> None:
        # Keep the fencing counter: deleting this row would allow ABA token reuse.
        await self.call(lambda c: c.execute(update(s.leases).where(
            s.leases.c.resource == lease.resource, s.leases.c.owner == lease.owner,
            s.leases.c.fence == lease.fence,
        ).values(expires_at=0)))

    async def lease_status(self, resource: str) -> JSON:
        def operation(conn: Connection) -> JSON:
            row = conn.execute(select(s.leases).where(s.leases.c.resource == resource)).mappings().first()
            return {"live": bool(row and row["expires_at"] > self._now(conn)),
                    "expires_at": row["expires_at"] if row else None,
                    "fence": row["fence"] if row else None}
        return await self.call(operation, write=False)

    async def create_conversation(self, conversation_id: str, system_prompt: str) -> None:
        if not conversation_id or len(conversation_id) > 128:
            raise ValueError("conversation_id must contain 1..128 characters")
        def operation(conn: Connection) -> None:
            conn.execute(self._insert_ignore(s.conversations, {
                "id": conversation_id, "system_prompt": system_prompt, "next_message_id": 1,
                "next_event_id": 1, "summary_until": 0, "status": "idle", "created_at": self._now(conn),
            }))
            existing = conn.scalar(select(s.conversations.c.system_prompt).where(s.conversations.c.id == conversation_id))
            if existing != system_prompt:
                raise ConfigurationError("A conversation's persisted system prompt cannot change implicitly")
        await self.call(operation)

    async def conversation(self, conversation_id: str) -> JSON:
        def operation(conn: Connection) -> JSON:
            row = conn.execute(select(s.conversations).where(s.conversations.c.id == conversation_id)).mappings().first()
            if row is None:
                raise KeyError("Unknown conversation")
            return dict(row)
        return await self.call(operation, write=False)

    def _append(self, conn: Connection, conversation_id: str, *, role: str, content: str = "", reasoning: str = "", tool_calls: list[JSON] | None = None,
                tool_call_id: str | None = None, name: str | None = None, raw: JSON | None = None, run_id: str | None = None, finish_reason: str | None = None) -> Message:
        next_id = conn.scalar(update(s.conversations).where(s.conversations.c.id == conversation_id).values(
            next_message_id=s.conversations.c.next_message_id + 1,
        ).returning(s.conversations.c.next_message_id))
        if next_id is None:
            raise KeyError("Unknown conversation")
        values = dict(conversation_id=conversation_id, id=int(next_id) - 1, role=role, content=content,
                      reasoning=reasoning, tool_calls=tool_calls or [], tool_call_id=tool_call_id,
                      name=name, raw=raw or {}, created_at=self._now(conn), run_id=run_id, finish_reason=finish_reason)
        conn.execute(insert(s.messages).values(**values))
        return Message(**values)

    async def append_message(self, lease: Lease, conversation_id: str, **fields: Any) -> Message:
        def operation(conn: Connection) -> Message:
            self._assert_lease(conn, lease)
            if lease.resource != "run:" + conversation_id:
                raise LeaseLost("Wrong conversation lease")
            return self._append(conn, conversation_id, **fields)
        return await self.call(operation)

    async def read_messages(self, conversation_id: str, start_id: int = 1, end_id: int | None = None) -> list[Message]:
        def operation(conn: Connection) -> list[Message]:
            query = select(s.messages).where(s.messages.c.conversation_id == conversation_id, s.messages.c.id >= start_id)
            if end_id is not None:
                query = query.where(s.messages.c.id <= end_id)
            return [Message(**dict(row)) for row in conn.execute(query.order_by(s.messages.c.id)).mappings()]
        return await self.call(operation, write=False)

    async def get_summary(self, summary_id: str | None) -> JSON | None:
        if summary_id is None:
            return None
        def operation(conn: Connection) -> JSON | None:
            row = conn.execute(select(s.summaries).where(s.summaries.c.id == summary_id)).mappings().first()
            return dict(row) if row else None
        return await self.call(operation, write=False)

    def _event(self, conn: Connection, conversation_id: str, kind: str, data: JSON, run_id: str | None, status: str | None = None) -> Event:
        changes: JSON = {"next_event_id": s.conversations.c.next_event_id + 1}
        if status:
            changes["status"] = status
        next_id = conn.scalar(update(s.conversations).where(s.conversations.c.id == conversation_id).values(**changes).returning(s.conversations.c.next_event_id))
        if next_id is None:
            raise KeyError("Unknown conversation")
        values = dict(conversation_id=conversation_id, id=int(next_id) - 1, kind=kind,
                      data=data, run_id=run_id, created_at=self._now(conn))
        conn.execute(insert(s.events).values(**values))
        return Event(**values)

    async def emit(self, conversation_id: str, kind: str, data: JSON | None = None, run_id: str | None = None,
                   *, lease: Lease | None = None, status: str | None = None) -> Event:
        def operation(conn: Connection) -> Event:
            if lease:
                self._assert_lease(conn, lease)
            if status and (lease is None or lease.resource != "run:" + conversation_id):
                raise LeaseLost("Only the owning runner may change conversation status")
            return self._event(conn, conversation_id, kind, data or {}, run_id, status)
        return await self.call(operation)

    async def list_events(self, conversation_id: str, after: int = 0, limit: int = 200) -> list[Event]:
        return await self.call(lambda c: [Event(**dict(r)) for r in c.execute(select(s.events).where(
            s.events.c.conversation_id == conversation_id, s.events.c.id > after,
        ).order_by(s.events.c.id).limit(limit)).mappings()], write=False)

    async def start_run(self, lease: Lease, conversation_id: str, text: str, request_id: str) -> JSON:
        if not request_id or len(request_id) > 128:
            raise ValueError("request_id must contain 1..128 characters")
        input_hash = hashlib.sha256(text.encode()).hexdigest()
        def operation(conn: Connection) -> JSON:
            self._assert_scope(conn, lease, conversation_id)
            previous = conn.execute(select(s.runs).where(s.runs.c.conversation_id == conversation_id, s.runs.c.request_id == request_id)).mappings().first()
            if previous:
                if previous["input_hash"] != input_hash:
                    raise ProtocolError("request_id was already used for different input")
                return dict(previous)
            conversation = conn.execute(select(s.conversations).where(s.conversations.c.id == conversation_id)).mappings().one()
            if conversation["active_run_id"]:
                raise PendingRun("An unfinished run exists; call resume() before submitting another request")
            run_id = str(uuid4())
            values = dict(id=run_id, conversation_id=conversation_id, request_id=request_id,
                          input_hash=input_hash, status="running", steps=0, created_at=self._now(conn))
            conn.execute(insert(s.runs).values(**values))
            message = self._append(conn, conversation_id, role="user", content=text, run_id=run_id)
            conn.execute(update(s.runs).where(s.runs.c.id == run_id).values(input_message_id=message.id))
            conn.execute(update(s.conversations).where(s.conversations.c.id == conversation_id).values(active_run_id=run_id, status="running"))
            return {**values, "input_message_id": message.id, "final_message_id": None, "reason": None}
        return await self.call(operation)

    async def get_run(self, run_id: str) -> JSON:
        return await self.call(lambda c: dict(c.execute(select(s.runs).where(s.runs.c.id == run_id)).mappings().one()), write=False)

    async def record_completion(self, lease: Lease, conversation_id: str, run_id: str, completion: Completion) -> Message:
        def operation(conn: Connection) -> Message:
            self._assert_scope(conn, lease, conversation_id)
            run_conversation = conn.scalar(select(s.runs.c.conversation_id).where(s.runs.c.id == run_id))
            if run_conversation != conversation_id:
                raise ProtocolError("Run belongs to a different conversation")
            message = self._append(conn, conversation_id, role="assistant", content=completion.content,
                                   reasoning=completion.reasoning, tool_calls=completion.tool_calls, raw=completion.raw, run_id=run_id, finish_reason=completion.finish_reason)
            for ordinal, call in enumerate(completion.tool_calls):
                key = hashlib.sha256(f"{conversation_id}\0{message.id}\0{call['id']}".encode()).hexdigest()
                conn.execute(insert(s.tool_executions).values(
                    key=key, conversation_id=conversation_id, run_id=run_id, assistant_message_id=message.id,
                    ordinal=ordinal, call_id=call["id"], name=call["function"]["name"],
                    arguments=call["function"]["arguments"], status="prepared", attempts=0,
                ))
            conn.execute(update(s.runs).where(s.runs.c.id == run_id).values(steps=s.runs.c.steps + 1))
            return message
        return await self.call(operation)

    async def pending_tools(self, run_id: str) -> list[JSON]:
        return await self.call(lambda c: [dict(r) for r in c.execute(select(s.tool_executions).where(
            s.tool_executions.c.run_id == run_id, s.tool_executions.c.status != "completed",
        ).order_by(s.tool_executions.c.assistant_message_id, s.tool_executions.c.ordinal)).mappings()], write=False)

    async def tool_execution(self, key: str) -> JSON:
        return await self.call(lambda c: dict(c.execute(select(s.tool_executions).where(s.tool_executions.c.key == key)).mappings().one()), write=False)

    async def mark_tool_running(self, lease: Lease, key: str) -> None:
        def operation(conn: Connection) -> None:
            tool = conn.execute(select(s.tool_executions).where(s.tool_executions.c.key == key)).mappings().one()
            self._assert_scope(conn, lease, tool["conversation_id"])
            conn.execute(update(s.tool_executions).where(s.tool_executions.c.key == key, s.tool_executions.c.status != "completed").values(
                status="running", attempts=s.tool_executions.c.attempts + 1,
            ))
        await self.call(operation)

    async def mark_tool_uncertain(self, lease: Lease, key: str, error_type: str) -> None:
        def operation(conn: Connection) -> None:
            tool = conn.execute(select(s.tool_executions).where(s.tool_executions.c.key == key)).mappings().one()
            self._assert_scope(conn, lease, tool["conversation_id"])
            conn.execute(update(s.tool_executions).where(s.tool_executions.c.key == key, s.tool_executions.c.status != "completed").values(
                status="uncertain", error_type=error_type[:100],
            ))
        await self.call(operation)

    async def finish_tool(self, lease: Lease, key: str, result: ToolResult) -> Message:
        def operation(conn: Connection) -> Message:
            self._assert_lease(conn, lease)
            tool = conn.execute(select(s.tool_executions).where(s.tool_executions.c.key == key)).mappings().one()
            if lease.resource != "run:" + tool["conversation_id"]:
                raise LeaseLost("Wrong tool's conversation lease")
            if tool["status"] == "completed":
                row = conn.execute(select(s.messages).where(s.messages.c.conversation_id == tool["conversation_id"], s.messages.c.id == tool["result_message_id"])).mappings().one()
                return Message(**dict(row))
            pending_before = conn.scalar(select(func.count()).select_from(s.tool_executions).where(
                s.tool_executions.c.run_id == tool["run_id"], s.tool_executions.c.status != "completed",
                or_(s.tool_executions.c.assistant_message_id < tool["assistant_message_id"], and_(
                    s.tool_executions.c.assistant_message_id == tool["assistant_message_id"],
                    s.tool_executions.c.ordinal < tool["ordinal"],
                )),
            ))
            if pending_before:
                raise ProtocolError("Resolve tool executions in their original order")
            message = self._append(conn, tool["conversation_id"], role="tool", content=result.content,
                                   tool_call_id=tool["call_id"], name=tool["name"], raw={"is_error": result.is_error}, run_id=tool["run_id"])
            conn.execute(update(s.tool_executions).where(s.tool_executions.c.key == key).values(status="completed", result_message_id=message.id))
            return message
        return await self.call(operation)

    async def set_run_status(self, lease: Lease, run_id: str, status: str, *, reason: str | None = None, final_message_id: int | None = None) -> None:
        def operation(conn: Connection) -> None:
            self._assert_lease(conn, lease)
            run = conn.execute(select(s.runs).where(s.runs.c.id == run_id)).mappings().one()
            self._assert_scope(conn, lease, run["conversation_id"])
            conn.execute(update(s.runs).where(s.runs.c.id == run_id).values(status=status, reason=reason, final_message_id=final_message_id))
            changes: JSON = {"status": status}
            if status == "completed":
                changes["active_run_id"] = None
            conn.execute(update(s.conversations).where(s.conversations.c.id == run["conversation_id"]).values(**changes))
        await self.call(operation)

    async def record_summary_attempt(self, lease: Lease, conversation_id: str, run_id: str, through_id: int,
                                     mode: str, raw: JSON, error: str | None, elapsed_ms: int) -> str:
        attempt_id = str(uuid4())
        def operation(conn: Connection) -> None:
            self._assert_scope(conn, lease, conversation_id)
            conn.execute(insert(s.summary_attempts).values(id=attempt_id, conversation_id=conversation_id, run_id=run_id,
                through_id=through_id, mode=mode, raw=raw, error=error, elapsed_ms=elapsed_ms, created_at=self._now(conn)))
        await self.call(operation)
        return attempt_id

    async def commit_summary(self, lease: Lease, conversation_id: str, through_id: int, text: str,
                             attempt_id: str, previous_id: str | None) -> str:
        summary_id = str(uuid4())
        def operation(conn: Connection) -> None:
            self._assert_scope(conn, lease, conversation_id)
            conversation = conn.execute(select(s.conversations).where(s.conversations.c.id == conversation_id)).mappings().one()
            if conversation["summary_id"] != previous_id or through_id <= conversation["summary_until"]:
                raise ProtocolError("Stale compaction boundary")
            if through_id >= conversation["next_message_id"]:
                raise ProtocolError("Compaction boundary is outside the transcript")
            conn.execute(insert(s.summaries).values(id=summary_id, conversation_id=conversation_id, through_id=through_id,
                previous_id=previous_id, attempt_id=attempt_id, text=text, created_at=self._now(conn)))
            conn.execute(update(s.conversations).where(s.conversations.c.id == conversation_id).values(summary_id=summary_id, summary_until=through_id))
        await self.call(operation)
        return summary_id

    async def stage_chunks(self, lease: Lease, conversation_id: str, items: list[Chunk], retain: int) -> None:
        def operation(conn: Connection) -> None:
            self._assert_lease(conn, lease)
            if lease.resource != "memory:" + conversation_id:
                raise LeaseLost("Wrong memory lease")
            for chunk in items:
                if chunk.conversation_id != conversation_id:
                    raise ProtocolError("Cross-conversation chunk rejected")
                conn.execute(self._insert_ignore(s.chunks, {"id": chunk.id, **{k: v for k, v in chunk.payload().items() if k != "schema_version"}, "active": True, "lexical_ready": False, "dense_ready": False}))
                conn.execute(self._insert_ignore(s.embedding_jobs, {"chunk_id": chunk.id, "state": "pending", "generation": 0, "attempts": 0, "lease_until": 0, "retry_at": 0}))
            evicted = list(conn.scalars(select(s.chunks.c.id).where(s.chunks.c.conversation_id == conversation_id, s.chunks.c.active.is_(True)).order_by(
                s.chunks.c.message_id.desc(), s.chunks.c.ordinal.desc(), s.chunks.c.id.desc(),
            ).offset(retain)))
            if evicted:
                # Batch updates avoid SQLite parameter limits for exceptionally large messages.
                for offset in range(0, len(evicted), 400):
                    ids = evicted[offset:offset + 400]
                    conn.execute(update(s.chunks).where(s.chunks.c.id.in_(ids)).values(active=False))
                    conn.execute(update(s.embedding_jobs).where(s.embedding_jobs.c.chunk_id.in_(ids)).values(state="obsolete"))
        await self.call(operation)

    async def chunks_to_sync(self, conversation_id: str) -> tuple[list[JSON], list[str]]:
        def operation(conn: Connection) -> tuple[list[JSON], list[str]]:
            rows = conn.execute(select(s.chunks).where(s.chunks.c.conversation_id == conversation_id)).mappings().all()
            return ([dict(r) for r in rows if r["active"] and not r["lexical_ready"]], [r["id"] for r in rows if not r["active"]])
        return await self.call(operation, write=False)

    async def mark_lexical_ready(self, lease: Lease, ids: list[str]) -> None:
        def operation(conn: Connection) -> None:
            self._assert_lease(conn, lease)
            conn.execute(update(s.chunks).where(s.chunks.c.id.in_(ids), s.chunks.c.conversation_id == lease.resource.removeprefix("memory:"), s.chunks.c.active.is_(True)).values(lexical_ready=True))
        if ids:
            await self.call(operation)

    async def purge_evicted(self, lease: Lease, ids: list[str]) -> None:
        def operation(conn: Connection) -> None:
            self._assert_lease(conn, lease)
            conn.execute(delete(s.chunks).where(s.chunks.c.id.in_(ids), s.chunks.c.conversation_id == lease.resource.removeprefix("memory:"), s.chunks.c.active.is_(False)))
        if ids:
            await self.call(operation)

    async def ready_dense_count(self, conversation_id: str) -> int:
        return int(await self.call(lambda c: c.scalar(select(func.count()).select_from(s.chunks).where(
            s.chunks.c.conversation_id == conversation_id, s.chunks.c.active.is_(True), s.chunks.c.dense_ready.is_(True),
        )), write=False) or 0)

    async def claim_jobs(self, batch_size: int, ttl: float, max_attempts: int) -> list[JSON]:
        owner = str(uuid4())
        def operation(conn: Connection) -> list[JSON]:
            now = self._now(conn)
            query = select(s.embedding_jobs).join(s.chunks, s.chunks.c.id == s.embedding_jobs.c.chunk_id).where(
                s.chunks.c.active.is_(True), s.chunks.c.lexical_ready.is_(True),
                s.embedding_jobs.c.attempts < max_attempts,
                or_(and_(s.embedding_jobs.c.state == "pending", s.embedding_jobs.c.retry_at <= now),
                    and_(s.embedding_jobs.c.state == "running", s.embedding_jobs.c.lease_until <= now)),
            ).order_by(s.chunks.c.message_id).limit(batch_size).with_for_update(skip_locked=True, of=s.embedding_jobs)
            jobs = [dict(r) for r in conn.execute(query).mappings()]
            for job in jobs:
                job.update(owner=owner, generation=job["generation"] + 1, attempts=job["attempts"] + 1, state="running", lease_until=now + ttl)
                conn.execute(update(s.embedding_jobs).where(s.embedding_jobs.c.chunk_id == job["chunk_id"]).values(
                    owner=owner, generation=job["generation"], attempts=job["attempts"], state="running", lease_until=now + ttl,
                ))
                chunk = conn.execute(select(s.chunks).where(s.chunks.c.id == job["chunk_id"])).mappings().one()
                job.update(conversation_id=chunk["conversation_id"], text=chunk["text"])
            # Expired final attempts become visible dead letters instead of remaining stuck.
            conn.execute(update(s.embedding_jobs).where(s.embedding_jobs.c.state == "running",
                s.embedding_jobs.c.lease_until <= now, s.embedding_jobs.c.attempts >= max_attempts).values(state="failed", last_error="WorkerLeaseExpired"))
            return jobs
        return await self.call(operation)

    async def job_is_current(self, job: JSON) -> bool:
        def operation(conn: Connection) -> bool:
            return conn.scalar(select(s.embedding_jobs.c.chunk_id).join(s.chunks, s.chunks.c.id == s.embedding_jobs.c.chunk_id).where(
                s.embedding_jobs.c.chunk_id == job["chunk_id"], s.embedding_jobs.c.owner == job["owner"],
                s.embedding_jobs.c.generation == job["generation"], s.embedding_jobs.c.state == "running",
                s.embedding_jobs.c.lease_until > self._now(conn), s.chunks.c.active.is_(True), s.chunks.c.lexical_ready.is_(True),
            )) is not None
        return await self.call(operation, write=False)

    async def finish_embedding(self, lease: Lease, job: JSON) -> bool:
        def operation(conn: Connection) -> bool:
            self._assert_lease(conn, lease)
            result = conn.execute(update(s.embedding_jobs).where(
                s.embedding_jobs.c.chunk_id == job["chunk_id"], s.embedding_jobs.c.owner == job["owner"],
                s.embedding_jobs.c.generation == job["generation"], s.embedding_jobs.c.state == "running",
            ).values(state="done", lease_until=0, last_error=None))
            if result.rowcount:
                conn.execute(update(s.chunks).where(s.chunks.c.id == job["chunk_id"], s.chunks.c.active.is_(True)).values(dense_ready=True))
            return bool(result.rowcount)
        return await self.call(operation)

    async def fail_jobs(self, jobs: list[JSON], error_type: str, max_attempts: int, retry_base: float) -> None:
        def operation(conn: Connection) -> None:
            now = self._now(conn)
            for job in jobs:
                state = "failed" if job["attempts"] >= max_attempts else "pending"
                conn.execute(update(s.embedding_jobs).where(
                    s.embedding_jobs.c.chunk_id == job["chunk_id"], s.embedding_jobs.c.owner == job["owner"],
                    s.embedding_jobs.c.generation == job["generation"], s.embedding_jobs.c.state == "running",
                ).values(state=state, lease_until=0, last_error=error_type[:100], retry_at=now + min(300, retry_base * 2**(job["attempts"] - 1))))
        await self.call(operation)

    async def retry_failed_embeddings(self, conversation_id: str) -> int:
        def operation(conn: Connection) -> int:
            return int(conn.execute(update(s.embedding_jobs).where(
                s.embedding_jobs.c.state == "failed", s.embedding_jobs.c.chunk_id.in_(select(s.chunks.c.id).where(
                    s.chunks.c.conversation_id == conversation_id, s.chunks.c.active.is_(True),
                )),
            ).values(state="pending", attempts=0, retry_at=0, lease_until=0, last_error=None)).rowcount)
        return await self.call(operation)

    async def memory_stats(self, conversation_id: str) -> JSON:
        def operation(conn: Connection) -> JSON:
            result: JSON = {"chunks": 0, "lexical_ready": 0, "dense_ready": 0, "jobs": {}}
            row = conn.execute(select(func.count(), func.sum(s.chunks.c.lexical_ready.cast(s.Integer)), func.sum(s.chunks.c.dense_ready.cast(s.Integer))).where(
                s.chunks.c.conversation_id == conversation_id, s.chunks.c.active.is_(True),
            )).one()
            result.update(chunks=int(row[0]), lexical_ready=int(row[1] or 0), dense_ready=int(row[2] or 0))
            query = select(s.embedding_jobs.c.state, func.count()).join(s.chunks, s.chunks.c.id == s.embedding_jobs.c.chunk_id).where(
                s.chunks.c.conversation_id == conversation_id, s.chunks.c.active.is_(True),
            ).group_by(s.embedding_jobs.c.state)
            result["jobs"] = {r[0]: r[1] for r in conn.execute(query)}
            return result
        return await self.call(operation, write=False)

    async def register_index_profile(self, collection: str, fingerprint: str) -> None:
        def operation(conn: Connection) -> None:
            # This SDK has one derived collection per authoritative database. The job
            # queue is shared across conversations, not across independent collections.
            if not self.sqlite:
                conn.exec_driver_sql("SELECT pg_advisory_xact_lock(478614838)")
            existing = list(conn.scalars(select(s.index_profiles.c.collection)))
            if existing and existing != [collection]:
                raise ConfigurationError("One SQL database must use one Qdrant collection; a collection change requires an explicit migration")
            conn.execute(self._insert_ignore(s.index_profiles, {"collection": collection, "fingerprint": fingerprint}))
            stored = conn.scalar(select(s.index_profiles.c.fingerprint).where(s.index_profiles.c.collection == collection))
            if stored != fingerprint:
                raise ConfigurationError("All workers sharing a collection must use the same embedding/chunking/retention profile")
        await self.call(operation)

    async def active_chunk_ids(self, conversation_id: str) -> set[str]:
        return set(await self.call(lambda c: list(c.scalars(select(s.chunks.c.id).where(
            s.chunks.c.conversation_id == conversation_id, s.chunks.c.active.is_(True),
        ))), write=False))

    async def reset_missing_chunks(self, lease: Lease, ids: list[str]) -> None:
        def operation(conn: Connection) -> None:
            self._assert_lease(conn, lease)
            for offset in range(0, len(ids), 400):
                batch = ids[offset:offset + 400]
                conn.execute(update(s.chunks).where(s.chunks.c.id.in_(batch)).values(lexical_ready=False, dense_ready=False))
                conn.execute(update(s.embedding_jobs).where(s.embedding_jobs.c.chunk_id.in_(batch)).values(
                    state="pending", owner=None, generation=s.embedding_jobs.c.generation + 1,
                    attempts=0, retry_at=0, lease_until=0, last_error=None,
                ))
        if ids:
            await self.call(operation)

    # ------------------------------------------------------------------ #
    # supervised execution (schema v2)
    # ------------------------------------------------------------------ #
    # These primitives are deliberately transaction-shaped: outcome + outbox +
    # pending work commit together, so a crash can never lose a wakeup or replay a
    # side effect. Job workers never touch the transcript or the conversation run
    # status; only the run lease holder appends messages.

    def _bump_work(self, conn: Connection, conversation_id: str, *, run_id: str | None,
                   now: float) -> int:
        """Coalesced wakeup intent. Revisions only ever increase."""
        row = conn.execute(select(s.conversation_work).where(
            s.conversation_work.c.conversation_id == conversation_id)).mappings().first()
        if row is None:
            conn.execute(insert(s.conversation_work).values(
                conversation_id=conversation_id, pending_revision=1, handled_revision=0,
                eligible_run_id=run_id, claim_generation=0, claim_until=0, attempts=0,
                retry_at=0, updated_at=now,
            ))
            return 1
        revision = int(row["pending_revision"]) + 1
        # Clearing retry_at matters: a deferral recorded for an older revision must not
        # hide this new intent. Without it, a completion that lands while the run is
        # still live is deferred for a full retry interval and then never re-examined
        # until the timer expires, which is indistinguishable from a lost wakeup.
        conn.execute(update(s.conversation_work).where(
            s.conversation_work.c.conversation_id == conversation_id,
        ).values(pending_revision=revision, retry_at=0,
                 eligible_run_id=run_id or row["eligible_run_id"], updated_at=now))
        return revision

    async def register_execution(
        self,
        lease: Lease,
        conversation_id: str,
        *,
        run_id: str,
        execution_key: str,
        tool_name: str,
        arguments: JSON,
        requested_mode: str,
        skill_name: str | None = None,
        backend: str = "inprocess",
        handler_version: str = "1",
        background_visible: bool = False,
        deadline_seconds: float | None = None,
    ) -> JSON:
        """Create (or locate) the execution record before any side effect."""
        def operation(conn: Connection) -> JSON:
            self._assert_scope(conn, lease, conversation_id)
            now = self._now(conn)
            existing = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.execution_key == execution_key,
            )).mappings().first()
            if existing is not None:
                return dict(existing)
            job_id = str(uuid4())
            values = dict(
                id=job_id, conversation_id=conversation_id, run_id=run_id,
                execution_key=execution_key, tool_name=tool_name, skill_name=skill_name,
                backend=backend, handler_version=handler_version, arguments=arguments,
                requested_mode=requested_mode, background_visible=background_visible,
                background_reason="requested" if requested_mode == "background" else None,
                state="queued", state_revision=1, generation=1, owner=None,
                lease_until=0, heartbeat_at=0, attempts=0,
                deadline_at=(now + deadline_seconds) if deadline_seconds else None,
                created_at=now, progress={}, progress_revision=0,
                side_effects_certain=True, result_bytes=0, result_revision=0,
                is_error=False, retrieved_revision=0,
            )
            conn.execute(insert(s.async_jobs).values(**values))
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
        return await self.call(operation)

    async def claim_job(self, job_id: str, owner: str, ttl: float) -> JSON | None:
        """Start a queued job, or take over an expired never-started attempt.

        An expired attempt that already started is never restarted: it may have had
        side effects, so the caller must mark it uncertain instead.
        """
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            row = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id)).mappings().one()
            started = row["started_at"] is not None
            claimable = row["state"] == "queued" or (
                row["state"] in {"running", "awaiting_external"}
                and not started and float(row["lease_until"] or 0) <= now
            )
            if not claimable:
                return None
            conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job_id).values(
                state="running", owner=owner, lease_until=now + ttl, heartbeat_at=now,
                attempts=s.async_jobs.c.attempts + 1, started_at=now,
                state_revision=s.async_jobs.c.state_revision + 1,
            ))
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
        return await self.call(operation)

    async def job_heartbeat(self, job_id: str, owner: str, ttl: float) -> bool:
        def operation(conn: Connection) -> bool:
            now = self._now(conn)
            result = conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id, s.async_jobs.c.owner == owner,
                s.async_jobs.c.state.in_(["running", "awaiting_external"]),
            ).values(lease_until=now + ttl, heartbeat_at=now))
            return bool(result.rowcount)
        return await self.call(operation)

    async def report_job_progress(self, job_id: str, owner: str, *, message: str | None,
                                  fraction: float | None, max_bytes: int = 4096) -> int:
        def operation(conn: Connection) -> int:
            row = conn.execute(select(s.async_jobs.c.progress, s.async_jobs.c.progress_revision,
                                      s.async_jobs.c.owner).where(
                s.async_jobs.c.id == job_id)).mappings().first()
            if row is None or row["owner"] != owner:
                return -1
            payload = dict(row["progress"] or {})
            if message is not None:
                payload["message"] = message[:500]
            if fraction is not None:
                payload["fraction"] = round(float(fraction), 4)
            if len(json_text(payload)) > max_bytes:
                payload.pop("message", None)
            revision = int(row["progress_revision"]) + 1
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id, s.async_jobs.c.owner == owner,
            ).values(progress=payload, progress_revision=revision))
            return revision
        return await self.call(operation)

    def _job_outbox(self, conn: Connection, job: JSON, kind: str, payload: JSON,
                    revision: int, now: float) -> None:
        conn.execute(self._insert_ignore(s.async_job_outbox, {
            "id": str(uuid4()), "conversation_id": job["conversation_id"],
            "job_id": job["id"], "revision": revision, "event_kind": kind,
            "payload": payload, "claim_generation": 0, "attempts": 0, "retry_at": 0,
            "published_at": None, "created_at": now,
        }))

    async def complete_job(self, job_id: str, owner: str, *, result: str, is_error: bool,
                           transcript_message_id: int | None = None,
                           notify: bool = True) -> JSON | None:
        """Commit an outcome, its outbox event, and pending work atomically.

        Returns the updated row, or ``None`` when the caller no longer owns the job
        (a stale generation cannot overwrite a newer attempt or a host resolution).
        ``notify=False`` is used for a foreground result that was already returned in
        its own tool reply: no wakeup is owed for a call the model has already read.
        """
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id)).mappings().first()
            if job is None:
                return None
            if job["state"] in TERMINAL_JOB_STATES or job["state"] == "uncertain":
                # Idempotent replay: a duplicate or late completion returns the committed
                # outcome instead of overwriting it.
                return dict(job)
            if job["owner"] != owner:
                return None
            revision = int(job["result_revision"]) + 1
            state = "failed" if is_error else "completed"
            payload = {"job_id": job_id, "state": state, "is_error": bool(is_error),
                       "result_revision": revision, "result_bytes": len(result.encode())}
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id, s.async_jobs.c.owner == owner,
            ).values(state=state, result=result, result_bytes=len(result.encode()),
                     result_revision=revision, is_error=bool(is_error),
                     result_digest=hashlib.sha256(result.encode()).hexdigest(),
                     transcript_message_id=transcript_message_id,
                     finished_at=now, owner=None, lease_until=0,
                     state_revision=s.async_jobs.c.state_revision + 1))
            self._job_outbox(conn, job, "job_completed", payload, revision, now)
            if notify:
                self._bump_work(conn, job["conversation_id"], run_id=job["run_id"], now=now)
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
        return await self.call(operation)

    async def promote_to_background(self, job_id: str, owner: str, *, reason: str) -> JSON | None:
        """Make a running foreground job background-visible at the handoff threshold."""
        def operation(conn: Connection) -> JSON | None:
            job = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id)).mappings().first()
            if job is None:
                return None
            if job["state"] in TERMINAL_JOB_STATES or job["state"] == "uncertain":
                return dict(job)
            if job["owner"] != owner:
                return None
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id, s.async_jobs.c.owner == owner,
            ).values(background_visible=True, background_reason=reason[:48],
                     state_revision=s.async_jobs.c.state_revision + 1))
            conn.execute(update(s.tool_executions).where(
                s.tool_executions.c.conversation_id == job["conversation_id"],
                s.tool_executions.c.key == job["execution_key"],
            ).values(status="background"))
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
        return await self.call(operation)

    async def trim_job_result(self, job_id: str, max_bytes: int, *, marker: str) -> None:
        """Bound operational storage; the transcript keeps the authoritative copy."""
        def operation(conn: Connection) -> None:
            row = conn.execute(select(s.async_jobs.c.result).where(
                s.async_jobs.c.id == job_id)).mappings().first()
            if row is None or row["result"] is None:
                return
            text = str(row["result"])
            budget = max(0, max_bytes - len(marker.encode()))
            trimmed = text.encode()[:budget].decode("utf-8", "ignore") + marker
            conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job_id).values(
                result=trimmed, result_bytes=len(trimmed.encode()),
                result_digest=hashlib.sha256(text.encode()).hexdigest(),
            ))
        await self.call(operation)

    async def fail_job(self, job_id: str, owner: str, *, error_type: str,
                       side_effects_certain: bool = True) -> JSON | None:
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id)).mappings().first()
            if job is None or job["owner"] != owner:
                return None
            if job["state"] in TERMINAL_JOB_STATES or job["state"] == "uncertain":
                return dict(job)
            state = "failed" if side_effects_certain else "uncertain"
            revision = int(job["result_revision"]) + 1
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id, s.async_jobs.c.owner == owner,
            ).values(state=state, error_type=error_type[:100],
                     side_effects_certain=side_effects_certain, finished_at=now,
                     owner=None, lease_until=0,
                     state_revision=s.async_jobs.c.state_revision + 1))
            payload = {"job_id": job_id, "state": state, "error_type": error_type[:100],
                       "side_effects_certain": side_effects_certain}
            self._job_outbox(conn, job, "job_failed", payload, revision, now)
            self._bump_work(conn, job["conversation_id"], run_id=job["run_id"], now=now)
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
        return await self.call(operation)

    async def mark_job_uncertain(self, job_id: str, owner: str | None, error_type: str) -> JSON | None:
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id)).mappings().first()
            if job is None:
                return None
            if owner is not None and job["owner"] not in {None, owner}:
                return None
            if job["state"] in TERMINAL_JOB_STATES or job["state"] == "uncertain":
                return dict(job)
            conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job_id).values(
                state="uncertain", error_type=error_type[:100], side_effects_certain=False,
                finished_at=now, owner=None, lease_until=0,
                state_revision=s.async_jobs.c.state_revision + 1,
            ))
            self._job_outbox(conn, job, "job_uncertain",
                             {"job_id": job_id, "error_type": error_type[:100]}, 0, now)
            self._bump_work(conn, job["conversation_id"], run_id=job["run_id"], now=now)
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
        return await self.call(operation)

    async def request_job_cancel(self, job_id: str, reason: str | None) -> JSON:
        """Durable cancellation request; also revokes dispatch for a queued job."""
        def operation(conn: Connection) -> JSON:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id)).mappings().one()
            if job["state"] in TERMINAL_JOB_STATES or job["state"] == "uncertain":
                return dict(job)
            if job["state"] == "queued":
                # Never dispatched, so cancellation is immediate and certain.
                conn.execute(update(s.async_jobs).where(
                    s.async_jobs.c.id == job_id, s.async_jobs.c.state == "queued",
                ).values(state="cancelled", cancel_requested_at=now,
                         cancel_confirmed_at=now, cancel_reason=(reason or "requested")[:200],
                         finished_at=now, side_effects_certain=True,
                         state_revision=s.async_jobs.c.state_revision + 1))
                payload = {"job_id": job_id, "state": "cancelled", "confirmed": True}
                self._job_outbox(conn, job, "job_cancelled", payload, 0, now)
                self._bump_work(conn, job["conversation_id"], run_id=job["run_id"], now=now)
            else:
                conn.execute(update(s.async_jobs).where(
                    s.async_jobs.c.id == job_id,
                ).values(cancel_requested_at=now,
                         cancel_reason=(reason or "requested")[:200],
                         state_revision=s.async_jobs.c.state_revision + 1))
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
        return await self.call(operation)

    async def confirm_job_cancelled(self, job_id: str, owner: str, *, certain: bool) -> JSON | None:
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id)).mappings().first()
            if job is None or job["owner"] != owner:
                return None
            if job["state"] in TERMINAL_JOB_STATES:
                return dict(job)
            state = "cancelled" if certain else "uncertain"
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id, s.async_jobs.c.owner == owner,
            ).values(state=state, cancel_confirmed_at=now if certain else None,
                     side_effects_certain=certain, finished_at=now, owner=None,
                     lease_until=0, state_revision=s.async_jobs.c.state_revision + 1))
            self._job_outbox(conn, job, "job_cancelled",
                             {"job_id": job_id, "state": state, "confirmed": certain}, 0, now)
            self._bump_work(conn, job["conversation_id"], run_id=job["run_id"], now=now)
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
        return await self.call(operation)

    async def resolve_uncertain_job(self, conversation_id: str, job_id: str, *,
                                    result: str, is_error: bool) -> JSON | None:
        """Host-supplied authoritative outcome for work whose effects were unknown."""
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.conversation_id == conversation_id,
            )).mappings().first()
            if job is None or job["state"] != "uncertain":
                return None
            revision = int(job["result_revision"]) + 1
            state = "failed" if is_error else "completed"
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id, s.async_jobs.c.state == "uncertain",
            ).values(state=state, result=result, result_bytes=len(result.encode()),
                     result_revision=revision, is_error=bool(is_error),
                     result_digest=hashlib.sha256(result.encode()).hexdigest(),
                     side_effects_certain=True, finished_at=now,
                     state_revision=s.async_jobs.c.state_revision + 1))
            self._job_outbox(conn, job, "job_reconciled",
                             {"job_id": job_id, "state": state}, revision, now)
            self._bump_work(conn, conversation_id, run_id=job["run_id"], now=now)
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
        return await self.call(operation)

    async def get_job(self, conversation_id: str, job_id: str) -> JSON | None:
        row = await self.call(lambda c: c.execute(select(s.async_jobs).where(
            s.async_jobs.c.id == job_id,
            s.async_jobs.c.conversation_id == conversation_id,
        )).mappings().first(), write=False)
        return dict(row) if row else None

    async def get_job_by_execution_key(self, conversation_id: str, execution_key: str) -> JSON | None:
        row = await self.call(lambda c: c.execute(select(s.async_jobs).where(
            s.async_jobs.c.conversation_id == conversation_id,
            s.async_jobs.c.execution_key == execution_key,
        )).mappings().first(), write=False)
        return dict(row) if row else None

    async def running_job_counts(self, conversation_id: str) -> JSON:
        def operation(conn: Connection) -> JSON:
            global_running = conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.state.in_(["running", "awaiting_external"]))) or 0
            conversation_running = conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.state.in_(["running", "awaiting_external"]))) or 0
            queued = conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.state == "queued")) or 0
            return {"running": int(global_running),
                    "conversation_running": int(conversation_running),
                    "queued": int(queued)}
        return await self.call(operation, write=False)

    async def list_jobs(self, conversation_id: str, *, view: str = "active",
                        cursor: tuple[float, str] | None = None,
                        limit: int = 50) -> tuple[list[JSON], tuple[float, str] | None]:
        """Keyset pagination ordered by (created_at, id) — stable under concurrent writes."""
        def operation(conn: Connection) -> tuple[list[JSON], tuple[float, str] | None]:
            query = select(s.async_jobs).where(s.async_jobs.c.conversation_id == conversation_id)
            if view == "active":
                query = query.where(s.async_jobs.c.archived_at.is_(None)).where(
                    or_(s.async_jobs.c.state.notin_(list(TERMINAL_JOB_STATES)),
                        s.async_jobs.c.retrieved_at.is_(None)))
            elif view == "terminal":
                query = query.where(s.async_jobs.c.archived_at.is_(None)).where(
                    s.async_jobs.c.state.in_(list(TERMINAL_JOB_STATES)))
            elif view == "uncertain":
                query = query.where(s.async_jobs.c.state == "uncertain")
            elif view == "unretrieved":
                query = query.where(s.async_jobs.c.retrieved_at.is_(None))
            elif view == "archived":
                query = query.where(s.async_jobs.c.archived_at.is_not(None))
            if cursor is not None:
                created, identifier = cursor
                query = query.where(or_(
                    s.async_jobs.c.created_at > created,
                    and_(s.async_jobs.c.created_at == created, s.async_jobs.c.id > identifier),
                ))
            rows = [dict(r) for r in conn.execute(
                query.order_by(s.async_jobs.c.created_at, s.async_jobs.c.id).limit(limit + 1)
            ).mappings()]
            next_cursor = None
            if len(rows) > limit:
                rows = rows[:limit]
                next_cursor = (float(rows[-1]["created_at"]), rows[-1]["id"])
            return rows, next_cursor
        return await self.call(operation, write=False)

    async def append_delivery_message(
        self, lease: Lease, conversation_id: str, *, run_id: str, content: str, raw: JSON,
        deliveries: list[JSON],
    ) -> Message:
        """Append an SDK data message and its delivery links in one transaction.

        PLAN §6.2 requires materialization and its job-to-delivery links to commit
        together. Two independent store calls leave a window where the transcript
        shows a result while no delivery row exists — a reader can therefore see a
        payload that is not yet accounted for, and recovery cannot tell whether it was
        already materialized.
        """
        def operation(conn: Connection) -> Message:
            self._assert_lease(conn, lease)
            if lease.resource != "run:" + conversation_id:
                raise LeaseLost("Wrong conversation lease for delivery materialization")
            message = self._append(conn, conversation_id, role="user", content=content,
                                   raw=raw, run_id=run_id)
            now = self._now(conn)
            for entry in deliveries:
                existing = conn.scalar(select(s.async_job_deliveries.c.id).where(
                    s.async_job_deliveries.c.job_id == entry["job_id"],
                    s.async_job_deliveries.c.delivery_key == entry["delivery_key"],
                ))
                if existing:
                    conn.execute(update(s.async_job_deliveries).where(
                        s.async_job_deliveries.c.id == existing,
                    ).values(message_id=message.id, materialized_at=now))
                    continue
                conn.execute(insert(s.async_job_deliveries).values(
                    id=str(uuid4()), conversation_id=conversation_id,
                    job_id=entry["job_id"],
                    result_revision=entry["result_revision"], kind=entry["kind"],
                    start_char=entry["start_char"], end_char=entry["end_char"],
                    delivery_key=entry["delivery_key"], message_id=message.id,
                    materialized_at=now, retrieved_at=None,
                    model_request_message_id=None,
                ))
            return message
        return await self.call(operation)

    async def recorded_deliveries(self, conversation_id: str, job_id: str) -> list[JSON]:
        """Existing delivery records for a job, used to avoid repeating a notice."""
        return await self.call(lambda c: [dict(r) for r in c.execute(
            select(s.async_job_deliveries).where(
                s.async_job_deliveries.c.job_id == job_id,
                s.async_job_deliveries.c.conversation_id == conversation_id,
        )).mappings()], write=False)

    async def record_delivery(self, conversation_id: str, job_id: str, *, delivery_key: str,
                              kind: str, result_revision: int, start_char: int, end_char: int,
                              message_id: int | None, now: float | None = None) -> str:
        """Idempotent materialization record; returns the delivery ID."""
        def operation(conn: Connection) -> str:
            stamp = now if now is not None else self._now(conn)
            existing = conn.scalar(select(s.async_job_deliveries.c.id).where(
                s.async_job_deliveries.c.job_id == job_id,
                s.async_job_deliveries.c.delivery_key == delivery_key,
            ))
            if existing:
                return str(existing)
            delivery_id = str(uuid4())
            conn.execute(insert(s.async_job_deliveries).values(
                id=delivery_id, conversation_id=conversation_id, job_id=job_id,
                result_revision=result_revision, kind=kind, start_char=start_char,
                end_char=end_char, delivery_key=delivery_key, message_id=message_id,
                materialized_at=stamp, retrieved_at=None, model_request_message_id=None,
            ))
            return delivery_id
        return await self.call(operation)

    async def acknowledge_retrieval(self, conversation_id: str, job_id: str, *,
                                    start_char: int, end_char: int,
                                    model_message_id: int | None,
                                    kind: str = "tool_result") -> JSON:
        """Record the delivered range and mark it retrieved in one transaction.

        A range is acknowledged only after the durable thing that carried it — a tool
        reply or a model response — has been committed by the caller. Creating the
        delivery row here keeps a foreground result (whose channel is its own tool
        reply) in the same accounting as a background batch.
        """
        def operation(conn: Connection) -> JSON:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.conversation_id == conversation_id,
            )).mappings().one()
            revision = int(job["result_revision"])
            key = hashlib.sha256(
                f"{job_id}:{revision}:{kind}:{start_char}:{end_char}".encode()).hexdigest()[:64]
            existing = conn.scalar(select(s.async_job_deliveries.c.id).where(
                s.async_job_deliveries.c.job_id == job_id,
                s.async_job_deliveries.c.delivery_key == key,
            ))
            if existing is None:
                conn.execute(insert(s.async_job_deliveries).values(
                    id=str(uuid4()), conversation_id=conversation_id, job_id=job_id,
                    result_revision=revision, kind=kind, start_char=start_char,
                    end_char=end_char, delivery_key=key, message_id=None,
                    materialized_at=now, retrieved_at=None, model_request_message_id=None,
                ))
            conn.execute(update(s.async_job_deliveries).where(
                s.async_job_deliveries.c.job_id == job_id,
                s.async_job_deliveries.c.delivery_key == key,
            ).values(retrieved_at=now, model_request_message_id=model_message_id))
            covered = conn.execute(select(
                func.min(s.async_job_deliveries.c.start_char),
                func.max(s.async_job_deliveries.c.end_char),
            ).where(s.async_job_deliveries.c.job_id == job_id,
                    s.async_job_deliveries.c.retrieved_at.is_not(None))).one()
            # Delivery ranges are *character* offsets, so coverage must be compared with
            # the character length, not with UTF-8 bytes. Mixing them silently left any
            # result containing multi-byte characters permanently "unretrieved".
            total = len(str(job["result"] or ""))
            complete = total == 0 or (covered[0] == 0 and covered[1] is not None
                                      and int(covered[1]) >= total)
            if complete and job["state"] in TERMINAL_JOB_STATES:
                conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job_id).values(
                    retrieved_at=now, retrieved_revision=int(job["result_revision"])))
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
        return await self.call(operation)

    async def archive_jobs(self, conversation_id: str, job_ids: list[str],
                           *, batch_size: int = 100) -> JSON:
        def operation(conn: Connection) -> JSON:
            now = self._now(conn)
            archived: list[str] = []
            skipped: list[JSON] = []
            for job_id in job_ids[:batch_size]:
                job = conn.execute(select(s.async_jobs).where(
                    s.async_jobs.c.id == job_id,
                    s.async_jobs.c.conversation_id == conversation_id,
                )).mappings().first()
                if job is None:
                    skipped.append({"job_id": job_id, "reason": "not_found"})
                    continue
                reason = self._archive_blocker(job)
                if reason:
                    skipped.append({"job_id": job_id, "reason": reason})
                    continue
                conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job_id).values(
                    archived_at=now,
                ))
                archived.append(job_id)
            return {"archived": archived, "skipped": skipped}
        return await self.call(operation)

    async def archive_eligible_jobs(self, conversation_id: str, *, older_than_seconds: float,
                                    batch_size: int = 100) -> JSON:
        def operation(conn: Connection) -> JSON:
            now = self._now(conn)
            cutoff = now - older_than_seconds
            rows = [dict(r) for r in conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.archived_at.is_(None),
                s.async_jobs.c.state.in_(list(TERMINAL_JOB_STATES)),
                s.async_jobs.c.retrieved_at.is_not(None),
                s.async_jobs.c.retrieved_at <= cutoff,
            ).order_by(s.async_jobs.c.retrieved_at).limit(batch_size)).mappings()]
            archived: list[str] = []
            for job in rows:
                if self._archive_blocker(job):
                    continue
                conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job["id"]).values(
                    archived_at=now))
                archived.append(job["id"])
            return {"archived": archived, "count": len(archived)}
        return await self.call(operation)

    @staticmethod
    def _archive_blocker(job: JSON) -> str | None:
        if job["archived_at"] is not None:
            return "already_archived"
        if job["state"] not in TERMINAL_JOB_STATES:
            return f"state_{job['state']}"
        if job["retrieved_at"] is None:
            return "not_retrieved"
        if job["cancel_requested_at"] is not None and job["cancel_confirmed_at"] is None \
                and job["state"] != "cancelled":
            return "cancel_unresolved"
        return None

    async def pending_work(self, conversation_id: str) -> JSON | None:
        row = await self.call(lambda c: c.execute(select(s.conversation_work).where(
            s.conversation_work.c.conversation_id == conversation_id)).mappings().first(), write=False)
        return dict(row) if row else None

    async def pending_work_conversations(self, limit: int = 50) -> list[JSON]:
        # The clock expression must be built first and then compared: writing
        # `retry_at <= X if sqlite else Y` makes Python choose between a comparison
        # and a bare numeric expression, which Postgres rejects as a non-boolean AND
        # argument. That bug only appeared against real PostgreSQL.
        now_expr = (
            (func.julianday("now") - 2440587.5) * 86400
            if self.sqlite else func.extract("epoch", func.clock_timestamp())
        )
        return await self.call(lambda c: [dict(r) for r in c.execute(
            select(s.conversation_work).where(
                s.conversation_work.c.pending_revision > s.conversation_work.c.handled_revision,
                s.conversation_work.c.retry_at <= now_expr,
            ).order_by(s.conversation_work.c.updated_at).limit(limit)
        ).mappings()], write=False)

    async def claim_work(self, conversation_id: str, *, generation_window: float,
                         revision: int) -> bool:
        """Take the wakeup for exactly one revision, without clearing newer arrivals."""
        def operation(conn: Connection) -> bool:
            now = self._now(conn)
            row = conn.execute(select(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id)).mappings().first()
            if row is None or int(row["pending_revision"]) <= int(row["handled_revision"]):
                return False
            result = conn.execute(update(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id,
                s.conversation_work.c.claim_until <= now,
            ).values(claim_generation=s.conversation_work.c.claim_generation + 1,
                     claim_until=now + generation_window,
                     attempts=s.conversation_work.c.attempts + 1))
            return bool(result.rowcount)
        return await self.call(operation)

    async def ack_work(self, conversation_id: str, revision: int) -> None:
        def operation(conn: Connection) -> None:
            conn.execute(update(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id,
                s.conversation_work.c.handled_revision < revision,
            ).values(handled_revision=revision, claim_until=0, attempts=0))
        await self.call(operation)

    async def defer_work(self, conversation_id: str, *, retry_in: float) -> None:
        def operation(conn: Connection) -> None:
            now = self._now(conn)
            conn.execute(update(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id,
            ).values(retry_at=now + retry_in, claim_until=0))
        await self.call(operation)

    async def rearm_work(self, conversation_id: str) -> int:
        """Clear a pending deferral so the scheduler re-examines this conversation now.

        `defer_work` exists to stop the scheduler spinning while a live run collects
        its own results. Once that run pauses it can no longer collect anything, so the
        remaining deferral is stale: leaving it in place stalls the resume by a full
        retry interval even though the completion has already been observed.
        """
        def operation(conn: Connection) -> int:
            now = self._now(conn)
            row = conn.execute(select(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id)).mappings().first()
            if row is None:
                return self._bump_work(conn, conversation_id, run_id=None, now=now)
            conn.execute(update(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id,
            ).values(retry_at=0, updated_at=now))
            return int(row["pending_revision"])
        return await self.call(operation)

    async def set_run_waiting(self, lease: Lease, run_id: str, *, reason: str | None,
                              required_jobs: list[str], draft_message_id: int | None = None) -> None:
        def operation(conn: Connection) -> None:
            self._assert_lease(conn, lease)
            now = self._now(conn)
            existing = conn.execute(select(s.run_async_state).where(
                s.run_async_state.c.run_id == run_id)).mappings().first()
            if existing is None:
                conn.execute(insert(s.run_async_state).values(
                    run_id=run_id, waiting_reason=reason, draft_message_id=draft_message_id,
                    required_jobs=required_jobs, created_at=now, updated_at=now,
                ))
            else:
                conn.execute(update(s.run_async_state).where(
                    s.run_async_state.c.run_id == run_id,
                ).values(waiting_reason=reason, draft_message_id=draft_message_id,
                         required_jobs=required_jobs, updated_at=now))
        await self.call(operation)

    async def consume_run_draft(self, lease: Lease, run_id: str) -> None:
        """Clear the pause draft marker without touching the dependency list.

        A draft is an assistant message written while the run waited. It is not a final
        answer, so once the run is resumed the marker must be dropped or recovery would
        keep treating that message as the run's result.
        """
        def operation(conn: Connection) -> None:
            self._assert_lease(conn, lease)
            # The run is no longer waiting, so the reason goes too; the dependency list
            # stays because it is still the record of what this run owes.
            conn.execute(update(s.run_async_state).where(
                s.run_async_state.c.run_id == run_id,
            ).values(draft_message_id=None, waiting_reason=None, updated_at=self._now(conn)))
        await self.call(operation)

    async def run_async_state(self, run_id: str) -> JSON | None:
        row = await self.call(lambda c: c.execute(select(s.run_async_state).where(
            s.run_async_state.c.run_id == run_id)).mappings().first(), write=False)
        return dict(row) if row else None

    async def conversations_with_terminal_jobs(self, limit: int = 100) -> list[str]:
        """Conversations that still hold unarchived terminal job records."""
        return await self.call(lambda c: list(c.scalars(
            select(s.async_jobs.c.conversation_id).where(
                s.async_jobs.c.archived_at.is_(None),
                s.async_jobs.c.state.in_(list(TERMINAL_JOB_STATES)),
            ).distinct().limit(limit)
        )), write=False)

    async def retained_job_count(self, conversation_id: str) -> int:
        def operation(conn: Connection) -> int:
            return int(conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.archived_at.is_(None),
            )) or 0)
        return await self.call(operation, write=False)

    async def purge_archived_jobs(self, *, older_than_seconds: float,
                                  batch_size: int = 100) -> JSON:
        """Physically remove archived rows whose retention window has elapsed.

        The permanent transcript keeps the result, and `tool_executions` keeps the
        authoritative dedup anchor, so a late callback can never recreate a job or
        re-dispatch its side effect.
        """
        def operation(conn: Connection) -> JSON:
            now = self._now(conn)
            cutoff = now - older_than_seconds
            rows = [dict(r) for r in conn.execute(select(s.async_jobs.c.id).where(
                s.async_jobs.c.archived_at.is_not(None),
                s.async_jobs.c.archived_at <= cutoff,
            ).order_by(s.async_jobs.c.archived_at).limit(batch_size)).mappings()]
            if not rows:
                return {"purged": [], "count": 0}
            ids = [row["id"] for row in rows]
            conn.execute(delete(s.async_job_deliveries).where(
                s.async_job_deliveries.c.job_id.in_(ids)))
            conn.execute(delete(s.async_job_outbox).where(
                s.async_job_outbox.c.job_id.in_(ids)))
            conn.execute(delete(s.async_jobs).where(s.async_jobs.c.id.in_(ids)))
            return {"purged": ids, "count": len(ids)}
        return await self.call(operation)

    async def job_stats(self, conversation_id: str) -> JSON:
        def operation(conn: Connection) -> JSON:
            now = self._now(conn)
            rows = conn.execute(select(s.async_jobs.c.state, func.count()).where(
                s.async_jobs.c.conversation_id == conversation_id,
            ).group_by(s.async_jobs.c.state))
            by_state = {row[0]: int(row[1]) for row in rows}
            oldest = conn.scalar(select(func.min(s.async_jobs.c.started_at)).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.state.in_(["running", "awaiting_external"]),
            ))
            unretrieved = conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.state.in_(list(TERMINAL_JOB_STATES)),
                s.async_jobs.c.retrieved_at.is_(None),
            )) or 0
            bytes_retained = conn.scalar(select(func.sum(s.async_jobs.c.result_bytes)).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.archived_at.is_(None),
            )) or 0
            work = conn.execute(select(s.conversation_work.c.updated_at,
                                       s.conversation_work.c.pending_revision,
                                       s.conversation_work.c.handled_revision).where(
                s.conversation_work.c.conversation_id == conversation_id)).mappings().first()
            wakeup_age = None
            if work is not None and int(work["pending_revision"]) > int(work["handled_revision"]):
                wakeup_age = round(now - float(work["updated_at"] or now), 1)
            cancel_age = conn.scalar(select(func.min(s.async_jobs.c.cancel_requested_at)).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.cancel_requested_at.is_not(None),
                s.async_jobs.c.cancel_confirmed_at.is_(None),
            ))
            retained = conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.archived_at.is_(None),
            )) or 0
            cleanup_backlog = conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.archived_at.is_(None),
                s.async_jobs.c.state.in_(list(TERMINAL_JOB_STATES)),
                s.async_jobs.c.retrieved_at.is_not(None),
            )) or 0
            return {
                "by_state": by_state,
                "active": sum(count for state, count in by_state.items()
                              if state not in TERMINAL_JOB_STATES and state != "uncertain"),
                "uncertain": by_state.get("uncertain", 0),
                "unretrieved": int(unretrieved),
                "retained_result_bytes": int(bytes_retained),
                "retained_jobs": int(retained),
                "cleanup_backlog": int(cleanup_backlog),
                "oldest_running_age_seconds": round(now - float(oldest), 1) if oldest else None,
                "pending_wakeup_age_seconds": wakeup_age,
                "oldest_cancel_age_seconds": round(now - float(cancel_age), 1) if cancel_age else None,
            }
        return await self.call(operation, write=False)

    async def claim_next_queued(self, owner: str, ttl: float, *, conversation_id: str | None = None,
                                deadline: float | None = None) -> JSON | None:
        """Pick up a registered-but-never-dispatched job (crash recovery)."""
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            query = select(s.async_jobs).where(s.async_jobs.c.state == "queued")
            if conversation_id:
                query = query.where(s.async_jobs.c.conversation_id == conversation_id)
            row = conn.execute(query.order_by(s.async_jobs.c.created_at).limit(1)).mappings().first()
            if row is None:
                return None
            conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == row["id"]).values(
                state="running", owner=owner, lease_until=now + ttl, heartbeat_at=now,
                attempts=s.async_jobs.c.attempts + 1, started_at=now,
                state_revision=s.async_jobs.c.state_revision + 1,
            ))
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == row["id"])).mappings().one())
        return await self.call(operation)

    async def expired_jobs(self, *, limit: int = 50) -> list[JSON]:
        def operation(conn: Connection) -> list[JSON]:
            now = self._now(conn)
            return [dict(r) for r in conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.state.in_(["running", "awaiting_external"]),
                s.async_jobs.c.lease_until <= now,
            ).order_by(s.async_jobs.c.lease_until).limit(limit)).mappings()]
        return await self.call(operation, write=False)
