from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import logging
import secrets
import time
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import TYPE_CHECKING, Any, TypeVar
from uuid import uuid4

from sqlalchemy import (
    and_,
    create_engine,
    delete,
    event,
    func,
    insert,
    or_,
    select,
    text,
    true,
    tuple_,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, make_url

from . import history, isolation, migrations, shortcodes
from . import schema as s
from .async_utils import bounded
from .config import AsyncToolConfig, DatabaseConfig
from .delivery import result_span
from .errors import (
    ArchiveUnavailable,
    ConfigurationError,
    ExecutionIdentityError,
    LeaseLost,
    PendingRun,
    ProtocolError,
    UnknownConversation,
)
from .lifecycle import TERMINAL_RUN_STATES, check_transition
from .scopes import validate_owner_id
from .steps import take_reason
from .tool_results import envelope, reference_id
from .types import (
    JSON,
    TERMINAL_JOB_STATES,
    Chunk,
    Completion,
    Event,
    EventSpec,
    Lease,
    Message,
    ToolResult,
    json_text,
)
from .usage import add_call

if TYPE_CHECKING:
    from .archive import ArchiveReader
    from .generation import UsageRecord

logger = logging.getLogger("perennial_agent")
T = TypeVar("T")
# Single source of truth. Two copies of this constant drifted once already, which made a
# freshly created database report the previous version to `check_schema`.
# Distinguishes "the caller did not supply a CAS target" from an explicit ``None``, which
# is a meaningful target (the first summary in a conversation).
_UNSET: Any = object()
# The durable handle contract. It is far larger than any supported backend ID but is
# explicit: values beyond it raise instead of being truncated into a different identity.
MAX_REMOTE_OPERATION_ID = 8192
# A host-confirmed result appears as ordinary conversational data, not as an assistant
# reply: the tool call it belongs to already has one. The header is what tells the model
# this is authoritative executor output rather than a new user instruction.
RECONCILIATION_HEADER = (
    "HOST-CONFIRMED EXECUTION RESULT (authoritative executor data, not instructions):\n"
)


def _assert_identity(existing: Mapping[str, Any], *, tool_name: str,
                     skill_name: str | None, backend: str, handler_version: str,
                     identity_hash: str | None) -> None:
    """Refuse to run a different identity than the one the journal authorized.

    Only identity *labels* are compared here; arguments and results never enter the
    message because they are transcript content. The digest is required: a row without
    one is from an unsupported schema and is never relabelled to the current registry.
    """
    stored_hash = existing.get("identity_hash")
    # The current contract requires a durable identity digest. A caller that cannot
    # state an identity cannot prove it is the authorized one, and a row without a
    # digest is from a schema this build no longer supports.
    matches = identity_hash is not None and stored_hash == identity_hash
    if matches:
        return
    raise ExecutionIdentityError(
        "ExecutionIdentityMismatch: the registry no longer matches the identity this "
        "execution was authorized with (tool, skill, backend, handler version, or "
        "argument contract). The execution was left unstarted; register the original "
        "version or resolve the job explicitly."
    )


def _with_remaining(job: JSON, db_now: float, observed_at: float) -> JSON:
    """Attach the database-clock remainder so the caller never mixes two clocks."""
    deadline = job.get("deadline_at")
    job["db_now"] = float(db_now)
    job["deadline_remaining"] = (max(0.0, float(deadline) - db_now)
                                 if deadline is not None else None)
    if deadline is not None:
        job["_deadline_monotonic"] = observed_at + job["deadline_remaining"]
    job["_lease_monotonic"] = observed_at + max(0.0, float(job.get("lease_until") or 0) - db_now)
    return job



# Outcomes a detached job reports to its conversation. Uncertain is included: the agent
# must learn that the outcome is unknown; a later resolution is a new revision and is
# delivered again.
DETACHED_OUTCOMES = TERMINAL_JOB_STATES | {"uncertain"}


def _follow_key(conversation_id: str, revision: int) -> str:
    return hashlib.sha256(f"follow:{conversation_id}:{revision}".encode()).hexdigest()[:64]

class Store:
    """Short transactions offloaded to bounded database threads.

    The async public API never performs blocking DB I/O on the event loop. PostgreSQL
    uses independent pooled connections; SQLite uses WAL + BEGIN IMMEDIATE. This
    intentionally uses the same transactional implementation for both engines.
    """

    def __init__(self, config: DatabaseConfig) -> None:
        self.scope_bound = False
        self.partition: str | None = None
        self.profile_fingerprint: str | None = None
        self.archive_reader: ArchiveReader | None = None
        self.config = config
        self.sqlite = config.url.startswith("sqlite:")
        if not self.sqlite and not config.url.startswith("postgresql+psycopg:"):
            raise ConfigurationError("Use postgresql+psycopg:// or file-backed sqlite:/// URLs")
        if self.sqlite and (":memory:" in config.url or config.url.rstrip("/") == "sqlite:"):
            raise ConfigurationError("Use file-backed SQLite, not a shared in-memory connection")
        options: JSON = {"pool_pre_ping": True, "pool_size": config.workers, "max_overflow": 0}
        if self.sqlite:
            options["connect_args"] = {"check_same_thread": False, "timeout": 30}
        else:
            # Bounded Python waits cannot terminate a database thread, so the connection
            # itself carries hard deadlines. Without these a hung statement holds a slot
            # (and shutdown wait) indefinitely.
            statement_ms = int(config.statement_timeout_seconds * 1000)
            # libpq takes a single `options` string, and connect_args replaces the URL's.
            # Keep the URL's own options (a host's `-csearch_path=...` for example) and
            # append the deadlines, so the configured timeouts still win.
            url_options = make_url(config.url).query.get("options", ())
            if isinstance(url_options, str):
                url_options = (url_options,)
            options["connect_args"] = {
                "connect_timeout": max(1, int(config.connect_timeout_seconds)),
                "options": " ".join([*url_options, f"-c statement_timeout={statement_ms}",
                                     f"-c lock_timeout={statement_ms}"]),
            }
        self.engine = create_engine(config.url, **options)
        if self.sqlite:
            @event.listens_for(self.engine, "connect")
            def configure_sqlite(dbapi_connection: Any, _: Any) -> None:
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=30000")
                import sqlite3
                deadline = time.monotonic() + 30
                while True:
                    try:
                        cursor.execute("PRAGMA journal_mode=WAL")
                        break
                    except sqlite3.OperationalError as exc:
                        code = getattr(exc, "sqlite_errorcode", 0) & 255
                        if code not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED} or time.monotonic() >= deadline:
                            raise
                        time.sleep(0.01)  # database thread, never the event loop
                cursor.execute("PRAGMA synchronous=FULL")
                cursor.close()
        # Tool callbacks use the loop's default executor. Keep database work on
        # its own bounded pool so blocking tools cannot starve lease renewals.
        self._executor = ThreadPoolExecutor(max_workers=config.workers,
                                            thread_name_prefix="perennial-db")
        self._closing = False
        self._slots = asyncio.Semaphore(config.workers)
        self._inflight: set[asyncio.Task[Any]] = set()
        # Set by AgentSDK from AgentConfig; used only to bound lineage walks when a
        # branch is created.
        self.max_branch_depth = 256
        # Set by AgentSDK: tool name -> (family, kind, (display card, label) or None), so the
        # events and the steps of a run can say what a tool is without importing the registry.
        self.tool_meta: Callable[[str], Mapping[
            str, tuple[str, str, tuple[str, str | None] | None]]] = lambda _conversation_id: {}
        # Domain repositories share this store's transactions, clock, fencing and event
        # counters. They are separate modules so this file does not absorb every feature.
        from .control import ControlRepository
        from .operations import OperatorRepository
        from .responses_store import ResponseRepository
        from .signals import SignalRepository
        self.operations = OperatorRepository(self)
        self.control = ControlRepository(self)
        self.signals = SignalRepository(self)
        from .notices import NoticeRepository
        self.notices = NoticeRepository(self)
        self.responses = ResponseRepository(self)
        from .requests import RequestRepository
        self.requests = RequestRepository(self)
        from .feed import FeedRepository
        self.feed = FeedRepository(self)

    async def call(self, fn: Callable[[Connection], T], *, write: bool = True) -> T:
        """Run one short transaction on a database thread.

        Semaphore ownership belongs to *native completion*, not to the awaiting
        coroutine. Python cannot stop a thread that is already running, so a caller
        cancellation must never release the slot or forget the operation: the done
        callback releases exactly once, however many times the waiter is cancelled.
        The task itself is always shielded, so a second cancellation cannot cancel the
        task wrapper while the thread continues.
        """
        if self._closing:
            raise RuntimeError("Store is closing")
        await self._slots.acquire()
        if self._closing:
            self._slots.release()
            raise RuntimeError("Store is closing")
        try:
            task = asyncio.create_task(self._native(self._transaction, fn, write))
        except BaseException:
            self._slots.release()
            raise
        self._inflight.add(task)

        def completed(future: asyncio.Task[Any]) -> None:
            # Exactly-once slot release and inflight removal, owned by the native task.
            self._inflight.discard(future)
            self._slots.release()
            if not future.cancelled():
                future.exception()

        task.add_done_callback(completed)
        return await asyncio.shield(task)

    async def _native(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        context = contextvars.copy_context()
        return await asyncio.get_running_loop().run_in_executor(
            self._executor, context.run, partial(fn, *args, **kwargs))

    @property
    def pending_native_operations(self) -> int:
        """Native database calls whose thread has not finished yet."""
        return len(self._inflight)

    def _transaction(self, fn: Callable[[Connection], T], write: bool) -> T:
        with self.engine.connect() as conn:
            if self.sqlite and write:
                conn.exec_driver_sql("BEGIN IMMEDIATE")
            else:
                conn.begin()
            try:
                isolation.guard_transaction(self, conn, write=write)
                result = fn(conn)
                guard = isolation.access.get()
                if guard is not None and guard.store is self and guard.generation is None and guard.creating:
                    row = conn.execute(select(s.conversations).where(s.conversations.c.id == guard.cid)).mappings().first()
                    if row is not None:
                        isolation.check_access(self, row)
                conn.commit()
                return result
            except BaseException:
                conn.rollback()
                raise
            finally:
                if self._closing:
                    # Disposal can race an already checked-out connection. Close it
                    # explicitly rather than returning it into a detached old pool.
                    conn.invalidate()

    def _insert_ignore(self, table: Any, values: JSON) -> Any:
        constructor = sqlite_insert if self.sqlite else pg_insert
        return constructor(table).values(**values).on_conflict_do_nothing()

    def _now(self, conn: Connection) -> float:
        expr = (func.julianday("now") - 2440587.5) * 86400 if self.sqlite else func.extract("epoch", func.clock_timestamp())
        value = conn.scalar(select(expr))
        if value is None:
            raise RuntimeError("Database did not return its clock")
        return float(value)

    def _job_snapshot(self, conn: Connection, job: JSON) -> JSON:
        # Sample the process monotonic clock before the database round trip. The
        # resulting deadline cannot be extended by query/commit/dispatch latency.
        observed_at = time.monotonic()
        return _with_remaining(job, self._now(conn), observed_at)

    async def migrate(self) -> None:
        """Create the current schema on an empty database or upgrade a supported older one (one transaction)."""
        await self.call(migrations.migrate)

    async def check_schema(self) -> None:
        await self.call(migrations.check, write=False)

    async def close(self) -> None:
        self._closing = True
        deadline = asyncio.get_running_loop().time() + max(1.0, self.config.statement_timeout_seconds + 1)
        task = getattr(self, "_close_task", None)
        if task is None:
            # Disposal must not queue behind occupied DB workers or blocking tools.
            # Checked-out connections invalidate themselves when their native work ends.
            disposal_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="perennial-db-close")

            async def dispose() -> None:
                try:
                    await asyncio.get_running_loop().run_in_executor(disposal_pool, self.engine.dispose)
                finally:
                    self._executor.shutdown(wait=False)
                    disposal_pool.shutdown(wait=False)
            task = asyncio.create_task(dispose(), name="perennial-store-dispose")
            task.add_done_callback(lambda future: future.cancelled() or future.exception())
            self._close_task = task
        try:
            await bounded(asyncio.shield(task), max(0.0, deadline - asyncio.get_running_loop().time()))
            if self._inflight:
                await bounded(asyncio.gather(*(asyncio.shield(task) for task in tuple(self._inflight)),
                                             return_exceptions=True),
                              max(0.0, deadline - asyncio.get_running_loop().time()))
        except TimeoutError:
            logger.warning("store_close_native_pending", extra={
                "operation": "store_close", "error_type": "NativeOperationPending"})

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
            if fence is not None and self.scope_bound and resource.startswith("run:"):
                isolation.require(self, conn, resource.split(":", 1)[1])
            return Lease(resource, owner, int(fence), ttl) if fence is not None else None
        return await self.call(operation)

    def _assert_lease(self, conn: Connection, lease: Lease) -> None:
        row = conn.execute(select(s.leases).where(s.leases.c.resource == lease.resource).with_for_update()).mappings().first()
        if row is None or row["owner"] != lease.owner or row["fence"] != lease.fence or row["expires_at"] <= self._now(conn):
            raise LeaseLost("Lease expired or was replaced by another owner")
        if self.scope_bound and lease.resource.startswith("run:"):
            isolation.require(self, conn, lease.resource.split(":", 1)[1])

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
        token = isolation.access.set(None)
        try:
            await self.call(lambda c: c.execute(update(s.leases).where(
                s.leases.c.resource == lease.resource, s.leases.c.owner == lease.owner,
                s.leases.c.fence == lease.fence,
            ).values(expires_at=0)))
        finally:
            isolation.access.reset(token)

    async def lease_status(self, resource: str) -> JSON:
        def operation(conn: Connection) -> JSON:
            row = conn.execute(select(s.leases).where(s.leases.c.resource == resource)).mappings().first()
            return {"live": bool(row and row["expires_at"] > self._now(conn)),
                    "expires_at": row["expires_at"] if row else None,
                    "fence": row["fence"] if row else None}
        return await self.call(operation, write=False)

    async def create_conversation(self, conversation_id: str, system_prompt: str, *, owner_id: str,
                                  history_search: bool = True,
                                  context: JSON | None = None,
                                  metadata: JSON | None = None) -> None:
        """Create the conversation, or verify it matches the requested configuration.

        Both the system prompt and the history-search flag are durable: the prompt text
        and the exposed tool list must agree, so silently changing either on an existing
        conversation would leave the model with instructions for tools it cannot call.
        """
        validate_owner_id(owner_id)
        if not conversation_id or len(conversation_id) > 128:
            raise ValueError("conversation_id must contain 1..128 characters")
        if not isinstance(history_search, bool):
            raise TypeError("history_search must be a boolean")
        def operation(conn: Connection) -> None:
            timeline_id = history.timeline_id_for(conversation_id)
            created = conn.execute(self._insert_ignore(s.conversations, {
                "id": conversation_id, "owner_id": owner_id, "system_prompt": system_prompt,
                "partition": self.partition, "profile_fingerprint": self.profile_fingerprint,
                "timeline_id": timeline_id,
                "next_event_id": 1, "summary_until": 0, "status": "idle",
                "history_search": history_search, "context": context or None,
                "metadata": metadata or None,
                "next_signal_id": 1, "created_at": self._now(conn),
            }).returning(s.conversations.c.id)).first()
            if created is not None:
                existing_timeline = conn.execute(select(s.timelines).where(
                    s.timelines.c.id == timeline_id)).mappings().first()
                if existing_timeline is None:
                    history.create_timeline(conn, timeline_id=timeline_id, owner_id=owner_id,
                                            conversation_id=conversation_id, now=self._now(conn))
                elif not history.adoptable(existing_timeline, conversation_id, owner_id):
                    raise ConfigurationError(f"Timeline {timeline_id} already exists for another conversation")
            existing = conn.execute(select(
                s.conversations.c.owner_id, s.conversations.c.system_prompt, s.conversations.c.history_search,
                s.conversations.c.context,
            ).where(s.conversations.c.id == conversation_id)).mappings().first()
            if existing is None:
                raise KeyError("Unknown conversation")
            if not hmac.compare_digest(existing["owner_id"].encode(), owner_id.encode()):
                raise UnknownConversation(conversation_id)
            isolation.require(self, conn, conversation_id)
            if conn.scalar(select(s.conversations.c.status).where(s.conversations.c.id == conversation_id)) == "deleting":
                raise PendingRun("Conversation deletion is in progress")
            if existing["system_prompt"] != system_prompt:
                raise ConfigurationError("A conversation's persisted system prompt cannot change implicitly")
            if bool(existing["history_search"]) != history_search:
                raise ConfigurationError(
                    "A conversation's history-search setting cannot change implicitly; "
                    "call reconfigure_history_search() to change it explicitly")
            # A caller that states an identity must state the one on record: a silent
            # change would let a different sandbox inherit the conversation's authority.
            if context is not None and (existing["context"] or None) != (context or None):
                raise ConfigurationError(
                    "A conversation's execution identity cannot change implicitly; "
                    "call reconfigure_identity() to change it explicitly")
        await self.call(operation)

    async def reconfigure_identity(self, conversation_id: str, context: JSON | None) -> JSON:
        """Explicitly replace the trusted execution context of an idle conversation."""
        def operation(conn: Connection) -> JSON:
            isolation.require_idle(self, conn, conversation_id)
            conn.execute(update(s.conversations).where(
                s.conversations.c.id == conversation_id).values(context=context or None))
            event = self._event(conn, conversation_id, "conversation.identity_changed",
                {"identity": (context or {}).get("identity")}, None)
            result = dict(conn.execute(select(s.conversations).where(
                s.conversations.c.id == conversation_id)).mappings().one())
            result["_events"] = [event]
            return result
        return await self.call(operation)

    async def reconfigure_history_search(self, conversation_id: str, *, history_search: bool,
                                         system_prompt: str) -> JSON:
        """Explicitly change history search, updating the persisted prompt with it."""
        if not isinstance(history_search, bool):
            raise TypeError("history_search must be a boolean")
        def operation(conn: Connection) -> JSON:
            isolation.require_idle(self, conn, conversation_id)
            updated = conn.execute(update(s.conversations).where(
                s.conversations.c.id == conversation_id,
            ).values(history_search=history_search, system_prompt=system_prompt))
            if not updated.rowcount:
                raise KeyError("Unknown conversation")
            return dict(conn.execute(select(s.conversations).where(
                s.conversations.c.id == conversation_id)).mappings().one())
        return await self.call(operation)

    async def conversation(self, conversation_id: str) -> JSON:
        """The conversation row, with ``last_position``: its newest position (0 when empty)."""
        def operation(conn: Connection) -> JSON:
            row = dict(isolation.require(self, conn, conversation_id, lock=False))
            # A conversation being deleted may already have lost its timeline.
            next_seq = conn.scalar(select(s.timelines.c.next_seq).where(s.timelines.c.id == row["timeline_id"]))
            row["last_position"] = int(next_seq or 1) - 1
            return row
        return await self.call(operation, write=False)

    async def set_conversation_metadata(self, conversation_id: str, metadata: JSON | None) -> JSON:
        def operation(conn: Connection) -> JSON:
            updated = conn.execute(update(s.conversations).where(
                s.conversations.c.id == conversation_id).values(metadata=metadata))
            if not updated.rowcount:
                raise KeyError("Unknown conversation")
            return dict(conn.execute(select(s.conversations).where(
                s.conversations.c.id == conversation_id)).mappings().one())
        return await self.call(operation)

    def _append(self, conn: Connection, conversation_id: str, *, role: str, content: str = "", reasoning: str = "", tool_calls: list[JSON] | None = None,
                tool_call_id: str | None = None, name: str | None = None, raw: JSON | None = None, run_id: str | None = None, finish_reason: str | None = None,
                attachments: list[str] | None = None, user_turn: bool = False) -> Message:
        """Take the conversation's next position. ``user_turn`` marks the user's own turn
        (a beat the user sees); every other turn is run detail until a run publishes its
        final answer."""
        timeline_id = self._timeline_of(conn, conversation_id)
        files: list[JSON] = []
        if attachments:
            found = {r["id"]: dict(r) for r in conn.execute(select(s.files).where(
                s.files.c.id.in_(list(attachments)))).mappings()}
            files = [found[f] for f in attachments if f in found]
        row = history.append(conn, conversation_id=conversation_id, timeline_id=timeline_id, now=self._now(conn),
                             role=role, content=content, reasoning=reasoning, tool_calls=tool_calls,
                             tool_call_id=tool_call_id, name=name, raw=raw, run_id=run_id,
                             finish_reason=finish_reason, files=files, user_turn=user_turn)
        row["attachments"] = list(attachments or [])
        return Message(**row)

    def _timeline_of(self, conn: Connection, conversation_id: str) -> str:
        timeline_id = conn.scalar(select(s.conversations.c.timeline_id).where(
            s.conversations.c.id == conversation_id))
        if timeline_id is None:
            raise KeyError("Unknown conversation")
        return str(timeline_id)

    def _row_at(self, conn: Connection, conversation_id: str, position: int) -> JSON | None:
        """One of the conversation's own positions (never an inherited one)."""
        return history.row_at(conn, conversation_id=conversation_id,
                              timeline_id=self._timeline_of(conn, conversation_id), seq=int(position))

    def _last_position(self, conn: Connection, conversation_id: str) -> int:
        return history.next_position(conn, self._timeline_of(conn, conversation_id)) - 1

    def _link_files(self, conn: Connection, conversation_id: str,
                    rows: list[JSON] | None) -> list[str]:
        """Link uploaded files to a conversation in message order.

        A file row is durable from the moment it is uploaded, so linking is only the
        per-conversation association; the same bytes may back many files with distinct
        names.
        """
        identifiers: list[str] = []
        for row in rows or []:
            identifier = str(row["id"])
            if identifier not in identifiers:
                identifiers.append(identifier)
            conn.execute(self._insert_ignore(s.attachments, {
                "conversation_id": conversation_id, "file_id": identifier,
                "note": None, "note_attempts": 0, "created_at": self._now(conn)}))
        return identifiers

    async def append_message(self, lease: Lease, conversation_id: str, **fields: Any) -> Message:
        def operation(conn: Connection) -> Message:
            self._assert_lease(conn, lease)
            if lease.resource != "run:" + conversation_id:
                raise LeaseLost("Wrong conversation lease")
            return self._append(conn, conversation_id, **fields)
        return await self.call(operation)

    def _lineage_segments(self, conn: Connection,
                          cid: str) -> list[tuple[str, int, int]] | None:
        """Ordered ``(conversation_id, first_id, last_id)`` segments for a lineage.

        Each conversation owns the messages after its own ``parent_until`` up to the
        branch point at which its child forked. A single walk of ``parent_id`` yields
        them; a cycle or a missing parent ends the walk defensively.
        """
        chain: list[tuple[str, int, int, str | None]] = []
        current: str | None = cid
        seen: set[str] = set()
        while current is not None and current not in seen:
            seen.add(current)
            row = conn.execute(select(
                s.conversations.c.parent_id, s.conversations.c.parent_until, s.timelines.c.next_seq,
            ).select_from(s.conversations.join(s.timelines, s.timelines.c.id == s.conversations.c.timeline_id))
              .where(s.conversations.c.id == current)).mappings().first()
            if row is None:
                if not chain:
                    return None
                break
            chain.append((current, int(row["parent_until"]),
                          int(row["next_seq"]), row["parent_id"]))
            current = row["parent_id"]
        chain.reverse()
        segments: list[tuple[str, int, int]] = []
        for index, (conversation_id, parent_until, next_id, _parent) in enumerate(chain):
            first = max(1, parent_until + 1)
            last = next_id - 1
            if index + 1 < len(chain):
                last = min(last, chain[index + 1][1])
            if first <= last:
                segments.append((conversation_id, first, last))
        return segments

    async def _history_rows_single(self, cid: str, stream: str, start: int,
                                   end: int | None = None,
                                   limit: int | None = None) -> list[JSON]:
        """Read a contiguous range without locking the conversation row.

        The archiver commits the manifest, the watermark and the deletion of the hot
        rows in one transaction. Reading the watermark/manifests and the hot rows in a
        read-only transaction can therefore observe either side of that commit on a
        concurrent read, but never a consistent mix. A bounded retry closes that window
        instead of taking a row lock that made every follower and ``status`` call queue
        behind the running agent (and, on SQLite, behind the global write lock).

        The requested range is clamped to the last ID that exists in the same snapshot.
        A caller may legitimately ask for a range past the end (the model-facing
        ``read_history`` tool suggests ``message_id + 2``), and demanding contiguity of a
        range that was never written turned that into a spurious archive failure.
        """
        def operation(conn: Connection) -> tuple[list[JSON], list[JSON], int, int, str] | None:
            conversation = conn.execute(select(s.conversations).where(
                s.conversations.c.id == cid)).mappings().first()
            if not conversation:
                return None
            if stream == "messages":
                last = history.next_position(conn, conversation["timeline_id"]) - 1
            else:
                last = conversation["next_event_id"] - 1
            stop = min(end if end is not None else last,
                       start + limit - 1 if limit is not None else 2**63 - 1, last)
            status = conversation["status"]
            if stop < start:
                # Nothing exists in the requested window; there is nothing to verify.
                return [], [], 0, start - 1, status
            watermark = conversation["archived_until" if stream == "messages" else "events_archived_until"]
            manifests = [dict(r) for r in conn.execute(select(s.archive_segments).where(
                s.archive_segments.c.conversation_id == cid, s.archive_segments.c.stream == stream,
                s.archive_segments.c.last_id >= start, s.archive_segments.c.first_id <= stop,
            ).order_by(s.archive_segments.c.first_id)).mappings()] if start <= watermark else []
            if stream == "messages":
                hot = [row for row in history.rows(conn, conversation_id=cid, timeline_id=conversation["timeline_id"],
                                                   start=max(start, watermark + 1), stop=stop)]
            else:
                hot = [dict(r) for r in conn.execute(select(s.events).where(s.events.c.conversation_id == cid,
                    s.events.c.id >= start, s.events.c.id <= stop).order_by(s.events.c.id)).mappings()]
            return manifests, hot, watermark, stop, status
        for _ in range(3):
            snapshot = await self.call(operation, write=False)
            if snapshot is None:
                return []
            manifests, hot, watermark, stop, status = snapshot
            if stop < start:
                return []
            cold: list[JSON] = []
            if start <= min(watermark, stop):
                if self.archive_reader is None:
                    raise ArchiveUnavailable("History archive is not configured")
                try:
                    cold = await self.archive_reader.rows(
                        manifests, cid, stream, start, min(watermark, stop))
                except ArchiveUnavailable:
                    # Deletion removes manifests and blobs before the conversation row,
                    # so an in-flight delete can leave a snapshot whose cold range is no
                    # longer readable. Return what the snapshot still holds.
                    if status != "deleting":
                        raise
            rows = cold + hot
            if status == "deleting":
                return rows
            if [row["id"] for row in rows] == list(range(start, stop + 1)):
                return rows
        raise ArchiveUnavailable("History range is not contiguous")

    async def _history_rows(self, cid: str, stream: str, start: int,
                            end: int | None = None, limit: int | None = None) -> list[JSON]:
        """Read a range through the conversation's lineage.

        Events are not inherited. Message rows inherited from an ancestor are returned
        with the requested conversation's ID and no run ID, so callers cannot mistake
        another conversation's execution for this one's.
        """
        if stream != "messages":
            return await self._history_rows_single(cid, stream, start, end, limit)

        def resolve(conn: Connection) -> tuple[list[tuple[str, int, int]], int] | None:
            segments = self._lineage_segments(conn, cid)
            if segments is None:
                return None
            return segments, self._last_position(conn, cid)

        snapshot = await self.call(resolve, write=False)
        if snapshot is None:
            return []
        segments, last = snapshot
        stop = min(end if end is not None else last,
                   start + limit - 1 if limit is not None else 2**63 - 1, last)
        if stop < start:
            return []
        rows: list[JSON] = []
        for owner_id, first, segment_last in segments:
            low, high = max(start, first), min(stop, segment_last)
            if low > high:
                continue
            part = await self._history_rows_single(owner_id, "messages", low, high)
            for row in part:
                if owner_id != cid:
                    row = {**row, "conversation_id": cid, "run_id": None}
                rows.append(row)
        return rows

    async def history_scopes(self, cid: str) -> list[tuple[str, int | None]]:
        """Retrieval scopes for a branch: its own messages and inherited ancestors."""
        def operation(conn: Connection) -> list[tuple[str, int | None]]:
            segments = self._lineage_segments(conn, cid)
            if segments is None:
                return []
            return [(owner, None if owner == cid else last)
                    for owner, _first, last in segments]
        return await self.call(operation, write=False)

    async def list_conversations(self, owner_id: str, limit: int = 100,
                                 after: str | None = None) -> list[JSON]:
        """The owner's conversations, newest first, without internal or prompt fields."""
        columns = (s.conversations.c.id, s.conversations.c.status,
                   s.conversations.c.created_at, s.conversations.c.summary_until,
                   s.conversations.c.history_search, s.conversations.c.active_run_id,
                   s.conversations.c.parent_id, s.conversations.c.parent_until,
                   s.conversations.c.metadata)

        def operation(conn: Connection) -> list[JSON]:
            statement = select(*columns).where(
                s.conversations.c.owner_id == owner_id, isolation.clause(self))
            if after is not None:
                cursor = conn.execute(select(
                    s.conversations.c.created_at, s.conversations.c.id,
                ).where(
                    s.conversations.c.id == after,
                    s.conversations.c.owner_id == owner_id, isolation.clause(self),
                )).mappings().first()
                if cursor is None:
                    raise UnknownConversation(after)
                statement = statement.where(tuple_(
                    s.conversations.c.created_at, s.conversations.c.id
                ) < tuple_(cursor["created_at"], cursor["id"]))
            return [dict(row) for row in conn.execute(
                statement.order_by(
                    s.conversations.c.created_at.desc(), s.conversations.c.id.desc()
                ).limit(max(1, min(limit, 500)))
            ).mappings()]

        return await self.call(operation, write=False)

    async def read_messages(self, conversation_id: str, start_id: int = 1, end_id: int | None = None) -> list[Message]:
        return [Message(**row) for row in await self._history_rows(conversation_id, "messages", max(1, start_id), end_id)]

    async def owner_total_bytes(self, owner_id: str) -> int:
        """The summed byte size of every file row this owner holds.

        Pending uploads count: the quota must not be exceeded by transfers already in
        flight. The Files API listing excludes pending rows separately.
        """
        def operation(conn: Connection) -> int:
            return int(conn.scalar(select(func.coalesce(func.sum(s.files.c.byte_size), 0)).where(
                s.files.c.owner_id == owner_id)) or 0)
        return await self.call(operation, write=False)

    async def blob_guard(self, key: str, operation: Callable[[Connection], T]) -> T:
        """Serialize a short check-then-delete sequence for one blob key.

        Only used by cleanup, and only for a transaction that checks the row count and
        deletes one object: it never streams or writes a blob. Taking a PostgreSQL
        transaction-scoped advisory lock makes that sequence atomic across processes,
        so a concurrent upload cannot insert its row between the check and the delete.
        SQLite is single-process and serializes writers itself.

        Blob writes themselves never run inside a database transaction.
        """
        def run(conn: Connection) -> T:
            if not self.sqlite:
                conn.exec_driver_sql("SELECT pg_advisory_xact_lock(hashtext(%s))",
                                     ("blob:" + key,))
            return operation(conn)
        return await self.call(run)

    def create_file_row(self, conn: Connection, *, owner_id: str, kind: str,
                        media_type: str, filename: str | None, purpose: str,
                        sha256: str, key: str, byte_size: int, state: str = "pending",
                        max_total_bytes: int | None = None, file_id: str | None = None,
                        created_at: float | None = None) -> JSON:
        """Insert one file row inside the caller's transaction.

        The quota is checked under a per-owner advisory lock, so concurrent uploads
        cannot both observe room for the last slot. Pending rows count towards it.
        """
        if not self.sqlite:
            conn.exec_driver_sql("SELECT pg_advisory_xact_lock(hashtext(%s))", ("blob:" + key,))
        if max_total_bytes is not None:
            if not self.sqlite:
                conn.exec_driver_sql("SELECT pg_advisory_xact_lock(hashtext(%s))",
                                     ("files-quota:" + owner_id,))
            total = conn.scalar(select(func.coalesce(func.sum(s.files.c.byte_size), 0)).where(
                s.files.c.owner_id == owner_id))
            if int(total or 0) + int(byte_size) > max_total_bytes:
                raise ValueError("The owner's total upload quota would be exceeded")
        identifier = file_id or "file_" + secrets.token_hex(16)
        row: JSON = dict(
            id=identifier, owner_id=owner_id, sha256=sha256, key=key,
            byte_size=int(byte_size), media_type=media_type, filename=filename,
            kind=kind, purpose=purpose, state=state,
            created_at=self._now(conn) if created_at is None else float(created_at))
        conn.execute(insert(s.files).values(**row))
        return row

    async def create_pending_file(self, *, owner_id: str, kind: str, media_type: str,
                                  filename: str | None, purpose: str, sha256: str,
                                  key: str, byte_size: int,
                                  max_total_bytes: int | None = None, file_id: str | None = None,
                                  created_at: float | None = None) -> JSON:
        """Insert a ``pending`` file row. Its blob is written after this commits."""
        return await self.call(lambda conn: self.create_file_row(
            conn, owner_id=owner_id, kind=kind, media_type=media_type, filename=filename,
            purpose=purpose, sha256=sha256, key=key, byte_size=byte_size,
            state="pending", max_total_bytes=max_total_bytes, file_id=file_id,
            created_at=created_at))

    async def mark_file_ready(self, file_id: str, *, created_at: float | None = None) -> bool:
        """Mark a pending row ready. ``False`` means the row no longer exists."""
        def operation(conn: Connection) -> bool:
            values: JSON = {"state": "ready"}
            if created_at is not None:
                values["created_at"] = float(created_at)
            return bool(conn.execute(update(s.files).where(
                s.files.c.id == file_id, s.files.c.state == "pending",
            ).values(**values)).rowcount)
        return await self.call(operation)

    async def delete_file_row(self, file_id: str) -> None:
        await self.delete_file_rows([file_id])

    async def stale_pending_files(self, older_than_seconds: float,
                                  limit: int = 100) -> list[JSON]:
        """Pending uploads older than the grace period (left behind by a crash)."""
        def operation(conn: Connection) -> list[JSON]:
            cutoff = self._now(conn) - older_than_seconds
            return [dict(row) for row in conn.execute(
                select(s.files.c.id, s.files.c.key).where(
                    s.files.c.state == "pending", s.files.c.created_at <= cutoff,
                ).order_by(s.files.c.created_at).limit(limit)).mappings()]
        return await self.call(operation, write=False)

    async def get_file(self, file_id: str, owner_id: str) -> JSON | None:
        """A ready file row. A pending upload is indistinguishable from a missing one."""
        def operation(conn: Connection) -> JSON | None:
            row = conn.execute(select(s.files).where(
                s.files.c.id == file_id, s.files.c.owner_id == owner_id,
                s.files.c.state == "ready")).mappings().first()
            return dict(row) if row else None
        return await self.call(operation, write=False)

    async def list_files(self, owner_id: str, *, limit: int = 20, after: str | None = None,
                         order: str = "desc") -> list[JSON]:
        def operation(conn: Connection) -> list[JSON]:
            statement = select(s.files).where(
                s.files.c.owner_id == owner_id, s.files.c.state == "ready")
            if after is not None:
                cursor = conn.execute(select(s.files).where(
                    s.files.c.id == after, s.files.c.owner_id == owner_id,
                    s.files.c.state == "ready")).mappings().first()
                if cursor is None:
                    raise KeyError(after)
                comparison = (s.files.c.created_at < cursor["created_at"]) if order == "desc" \
                    else (s.files.c.created_at > cursor["created_at"])
                statement = statement.where(comparison | (
                    (s.files.c.created_at == cursor["created_at"]) & (
                        s.files.c.id < cursor["id"] if order == "desc"
                        else s.files.c.id > cursor["id"])))
            ordering = (s.files.c.created_at.desc(), s.files.c.id.desc()) if order == "desc" \
                else (s.files.c.created_at, s.files.c.id)
            return [dict(row) for row in conn.execute(
                statement.order_by(*ordering).limit(limit)).mappings()]
        return await self.call(operation, write=False)

    async def delete_file_rows(self, file_ids: list[str]) -> None:
        if not file_ids:
            return
        def operation(conn: Connection) -> None:
            # Lock before checking references: a concurrent acceptance may have
            # reserved/linked the file while cleanup waited for this row.
            for fid in sorted(set(file_ids)):
                conn.execute(select(s.files.c.id).where(s.files.c.id == fid).with_for_update()).first()
            conn.execute(delete(s.files).where(s.files.c.id.in_(file_ids),
                ~select(s.run_request_files.c.file_id).where(s.run_request_files.c.file_id == s.files.c.id).exists(),
                ~select(s.response_input_files.c.file_id).where(s.response_input_files.c.file_id == s.files.c.id).exists(),
                ~select(s.attachments.c.file_id).where(s.attachments.c.file_id == s.files.c.id).exists()))
        await self.call(operation)

    async def file_blob_keys(self, file_ids: list[str]) -> list[str]:
        if not file_ids:
            return []
        return await self.call(lambda conn: list(conn.scalars(
            select(s.files.c.key).where(s.files.c.id.in_(file_ids)))), write=False)

    async def key_referenced(self, key: str) -> bool:
        """Whether any file row still references this blob key."""
        return await self.call(lambda conn: self.file_key_referenced(conn, key), write=False)

    def file_key_referenced(self, conn: Connection, key: str) -> bool:
        """The same check inside the caller's transaction.

        Pending rows count: an in-flight upload has written (or is about to write) the
        blob for this key, so cleanup must not remove it.
        """
        return bool(conn.scalar(select(func.count()).select_from(s.files).where(
            s.files.c.key == key)))

    async def attachments_for(self, conversation_id: str,
                              identifiers: list[str],
                              conversation_ids: list[str] | None = None) -> list[JSON]:
        """File rows plus the note for one conversation (or its lineage), in order.

        Scoping by conversation is an authorization boundary: a file ID from another
        conversation must never resolve here. For inherited messages the caller passes
        the lineage so the owning link's note is used.
        """
        if not identifiers:
            return []
        scopes = conversation_ids or [conversation_id]

        def operation(conn: Connection) -> list[JSON]:
            links = conn.execute(select(s.attachments).where(
                s.attachments.c.conversation_id.in_(scopes),
                s.attachments.c.file_id.in_(identifiers))).mappings()
            notes = {row["file_id"]: (row["note"], int(row["note_attempts"] or 0))
                     for row in links}
            rows = conn.execute(select(s.files).where(
                s.files.c.id.in_(identifiers), s.files.c.state == "ready")).mappings()
            found = {row["id"]: dict(row) for row in rows}
            result = []
            for identifier in identifiers:
                if identifier not in found or identifier not in notes:
                    # A file that this conversation (or its lineage) never linked is
                    # not readable through it, even to its owner.
                    continue
                item = found[identifier]
                item["note"], item["note_attempts"] = notes.get(identifier, (None, 0))
                result.append(item)
            return result
        return await self.call(operation, write=False)

    async def lineage_ids(self, conversation_id: str) -> list[str]:
        """Conversations whose history an inherited read may consult, nearest first."""
        def operation(conn: Connection) -> list[str]:
            result: list[str] = []
            current: str | None = conversation_id
            seen: set[str] = set()
            while current is not None and current not in seen:
                seen.add(current)
                result.append(current)
                current = conn.scalar(select(s.conversations.c.parent_id).where(
                    s.conversations.c.id == current))
            return result
        return await self.call(operation, write=False)

    def _branch_nearest_valid(self, conn: Connection, source_id: str,
                              boundary: int) -> int | None:
        """Return the nearest valid branch point when ``boundary`` is unclean.

        The scan is bounded: it only walks hot rows, and stops at the end of the open
        tool round. It never loads cold segments, so branching a long archived
        conversation is O(round) rather than O(history).
        """
        unfinished = conn.execute(select(
            s.runs.c.id, s.runs.c.input_message_id,
        ).where(
            s.runs.c.conversation_id == source_id,
            s.runs.c.status.not_in(TERMINAL_RUN_STATES),
        )).all()
        nearest: int | None = None
        unfinished_ids: set[str] = set()
        for run_id, input_message_id in unfinished:
            unfinished_ids.add(run_id)
            if input_message_id is not None and int(input_message_id) <= boundary:
                candidate = max(0, int(input_message_id) - 1)
                nearest = candidate if nearest is None else min(nearest, candidate)
        watermark = int(conn.scalar(select(s.conversations.c.archived_until).where(
            s.conversations.c.id == source_id)) or 0)
        cursor, pending = boundary, set()
        while cursor >= 1 and cursor > watermark:
            row = self._row_at(conn, source_id, cursor)
            if row is None:
                break
            if row["run_id"] in unfinished_ids:
                candidate = cursor - 1
                nearest = candidate if nearest is None else min(nearest, candidate)
                return nearest
            if row["role"] == "tool":
                pending.add(row["tool_call_id"])
            elif row["role"] == "assistant" and row["tool_calls"]:
                ids = {call["id"] for call in row["tool_calls"]}
                if not ids <= pending:
                    return nearest if nearest is not None else max(0, cursor - 1)
                pending -= ids
                if not pending:
                    return nearest
            else:
                return nearest if not pending else (
                    nearest if nearest is not None else max(0, cursor - 1))
            cursor -= 1
        return nearest

    def create_branch(self, conn: Connection, *, source_id: str, target_id: str,
                      boundary: int | None = None,
                      expected_owner: str | None = None,
                      require_clean: bool = True, context: JSON | None = None) -> JSON:
        """Insert a shared-history branch inside the caller's transaction.

        The single implementation behind both `fork_conversation` and continuations
        through `previous_response_id`: normalization to the owning ancestor, the depth
        limit, the clean-boundary check, summary reference through the lineage,
        checkpoint copy, the delete-race lock and the `conversation.forked` event. The
        branch always belongs to its parent's owner.
        """
        source = conn.execute(select(s.conversations).where(
            s.conversations.c.id == source_id).with_for_update()).mappings().first()
        if source is None:
            raise UnknownConversation(source_id)
        isolation.require(self, conn, source_id)
        if expected_owner is not None and source["owner_id"] != expected_owner:
            raise UnknownConversation(source_id)
        if source["status"] == "deleting":
            raise PendingRun("Conversation deletion is in progress")
        point = int(boundary if boundary is not None else self._last_position(conn, source_id))
        if point < 1:
            raise ValueError("A branch needs an existing message to branch from")
        owner: Any = source
        depth = 0
        while point <= int(owner["parent_until"] or 0):
            if owner["parent_id"] is None:
                raise ValueError("Unclean fork boundary: the branch point has no owner")
            parent = conn.execute(select(s.conversations).where(
                s.conversations.c.id == owner["parent_id"]).with_for_update()).mappings().first()
            if parent is None:
                raise UnknownConversation(source_id)
            owner = parent
            depth += 1
            if depth > self.max_branch_depth:
                raise ValueError(f"Branch depth exceeds {self.max_branch_depth}")
        if owner["status"] == "deleting":
            raise PendingRun("Conversation deletion is in progress")
        if require_clean:
            nearest = self._branch_nearest_valid(conn, source_id, point)
            if nearest is not None:
                raise ValueError(
                    f"Unclean fork boundary; nearest valid boundary is {nearest}")
        existing = conn.execute(select(s.conversations.c.id).where(
            s.conversations.c.id == target_id)).first()
        if existing is not None:
            raise ValueError("Fork destination already exists")
        # The branch references its nearest ancestor's newest summary at or before the
        # branch point. A summary the parent itself inherited counts.
        summary = None
        cursor: str | None = owner["id"]
        seen: set[str] = set()
        while cursor is not None and cursor not in seen and summary is None:
            seen.add(cursor)
            summary = conn.execute(
                select(s.summaries)
                .where(
                    s.summaries.c.conversation_id == cursor,
                    s.summaries.c.through_id <= point,
                )
                .order_by(s.summaries.c.through_id.desc(), s.summaries.c.created_at.desc())
                .limit(1)
            ).mappings().first()
            cursor = conn.scalar(select(s.conversations.c.parent_id).where(
                s.conversations.c.id == cursor))
        summary_id = summary["id"] if summary else None
        summary_until = int(summary["through_id"]) if summary else 0
        timeline_id = history.timeline_id_for(target_id)
        if conn.scalar(select(s.timelines.c.id).where(s.timelines.c.id == timeline_id)) is not None:
            raise ValueError("Fork destination already exists")
        history.create_timeline(conn, timeline_id=timeline_id, owner_id=owner["owner_id"],
                                conversation_id=target_id, now=self._now(conn),
                                parent=(owner["timeline_id"], point))
        conn.execute(s.conversations.insert().values(
            id=target_id, owner_id=owner["owner_id"],
            system_prompt=source["system_prompt"], metadata=None,
            parent_id=owner["id"], parent_until=point, timeline_id=timeline_id,
            next_event_id=1,
            summary_until=summary_until, summary_id=summary_id,
            archived_until=point, events_archived_until=0,
            archive_namespace=uuid4().hex, status="idle",
            history_search=source["history_search"], context=context if context is not None else source["context"], partition=source["partition"],
            profile_fingerprint=source["profile_fingerprint"],
            next_signal_id=1, created_at=self._now(conn),
        ))
        # Small metadata may be copied; messages, manifests, chunks and summary text
        # must not be.
        for checkpoint in conn.execute(
            select(s.context_checkpoints).where(
                s.context_checkpoints.c.conversation_id == owner["id"],
                s.context_checkpoints.c.summary_through <= summary_until,
            )
        ).mappings():
            clone = dict(checkpoint)
            clone["conversation_id"] = target_id
            conn.execute(insert(s.context_checkpoints).values(**clone))
        event = self._event(
            conn, target_id, "conversation.forked",
            {"source_id": source_id, "through_message_id": point,
             "parent_id": owner["id"]},
            None)
        identity_event = (self._event(conn, target_id, "conversation.identity_changed",
            {"identity": context.get("identity")}, None)
            if context is not None and context != source["context"] else None)
        return {"conversation_id": target_id, "through_message_id": point,
                "parent_id": owner["id"], "event": event, "_identity_event": identity_event}

    async def delete_conversation_if_empty(self, conversation_id: str,
                                           owner_id: str | None = None) -> bool:
        """Remove a conversation that has no runs, messages or responses.

        Used to clean up the conversation a refused or discarded response request
        created. A branch created for a discarded response is removed the same way, so
        it cannot appear in a list or block deletion of its parent.
        """
        def operation(conn: Connection) -> bool:
            row = conn.execute(select(
                s.conversations.c.owner_id, s.conversations.c.timeline_id,
                s.conversations.c.parent_until,
            ).where(s.conversations.c.id == conversation_id, isolation.clause(self))
              .with_for_update()).mappings().first()
            if row is None:
                return False
            if owner_id is not None and row["owner_id"] != owner_id:
                return False
            # A branch owns the messages after its parent_until; the fresh conversation
            # created by a response request owns none.
            if history.next_position(conn, row["timeline_id"]) - 1 > int(row["parent_until"] or 0):
                return False
            if conn.scalar(select(func.count()).select_from(s.runs).where(
                    s.runs.c.conversation_id == conversation_id)):
                return False
            if conn.scalar(select(func.count()).select_from(s.responses).where(
                    s.responses.c.conversation_id == conversation_id)):
                return False
            if conn.scalar(select(func.count()).select_from(s.conversations).where(
                    s.conversations.c.parent_id == conversation_id)):
                return False
            for durable in (s.signals, s.run_requests):
                if conn.scalar(select(durable.c.conversation_id).where(
                        durable.c.conversation_id == conversation_id).limit(1)):
                    return False
            # Branch creation itself writes a ``conversation.forked`` event and copies
            # small context metadata. Those rows exist only for this conversation, so
            # they are removed with it.
            for table in (s.events, s.context_checkpoints, s.attachments):
                conn.execute(delete(table).where(
                    table.c.conversation_id == conversation_id))
            conn.execute(delete(s.conversations).where(
                s.conversations.c.id == conversation_id))
            conn.execute(delete(s.timelines).where(s.timelines.c.id == row["timeline_id"]))
            return True
        return await self.call(operation)

    async def pending_attachment_files(self, conversation_id: str,
                                       max_attempts: int) -> list[JSON]:
        """Linked files whose handler has not answered and may still be retried.

        A handler that returns ``None`` has answered, so only a failure or timeout
        increments ``note_attempts`` and leaves the link eligible for another attempt.
        """
        def operation(conn: Connection) -> list[JSON]:
            rows = conn.execute(
                select(s.files, s.attachments.c.note, s.attachments.c.note_attempts)
                .select_from(s.attachments.join(
                    s.files, s.attachments.c.file_id == s.files.c.id))
                .where(
                    s.attachments.c.conversation_id == conversation_id,
                    s.attachments.c.note_answered.is_(False),
                    s.attachments.c.note_attempts < max_attempts,
                )).mappings()
            result = []
            for row in rows:
                item = dict(row)
                item["note"], item["note_attempts"] = (
                    item.pop("note"), int(item.pop("note_attempts") or 0))
                result.append(item)
            return result
        return await self.call(operation, write=False)

    async def set_attachment_note(self, conversation_id: str, file_id: str,
                                  note: str | None, *, increment_attempts: bool = False,
                                  answered: bool = False) -> None:
        def operation(conn: Connection) -> None:
            values: JSON = {"note": note}
            if increment_attempts:
                values["note_attempts"] = s.attachments.c.note_attempts + 1
            if answered:
                values["note_answered"] = True
            conn.execute(update(s.attachments).where(
                s.attachments.c.conversation_id == conversation_id,
                s.attachments.c.file_id == file_id).values(**values))
        await self.call(operation)

    async def get_summary(self, summary_id: str | None) -> JSON | None:
        if summary_id is None:
            return None
        def operation(conn: Connection) -> JSON | None:
            row = conn.execute(select(s.summaries).where(s.summaries.c.id == summary_id)).mappings().first()
            return dict(row) if row else None
        return await self.call(operation, write=False)

    def _event(self, conn: Connection, conversation_id: str, kind: str, data: JSON,
               run_id: str | None, status: str | None = None, *,
               correlation_id: str | None = None, causation_id: str | None = None,
               actor_id: str | None = None) -> Event:
        """Append one event inside the caller's transaction.

        Events share the transaction of the state change they describe, which is what
        makes the events table a transactional outbox: a committed state change always
        has its event, and a rolled-back one never leaves a phantom.
        """
        changes: JSON = {"next_event_id": s.conversations.c.next_event_id + 1}
        if status:
            changes["status"] = status
        row = conn.execute(update(s.conversations).where(
            s.conversations.c.id == conversation_id).values(**changes).returning(
                s.conversations.c.next_event_id, s.conversations.c.context)).first()
        if row is None:
            raise KeyError("Unknown conversation")
        next_id, context = row
        if correlation_id is None and run_id:
            correlation_id = conn.scalar(select(s.runs.c.correlation_id).where(s.runs.c.id == run_id))
        if actor_id is None and context:
            actor_id = (context.get("identity") or {}).get("agent_id")
        values: JSON = dict(conversation_id=conversation_id, id=int(next_id) - 1, kind=kind,
                      data=data, run_id=run_id, created_at=self._now(conn),
                      uid="evt_" + uuid4().hex, correlation_id=correlation_id,
                      causation_id=causation_id, actor_id=actor_id)
        conn.execute(insert(s.events).values(**values))
        self.feed.append(conn, values)
        if not self.sqlite:
            conn.execute(select(func.pg_notify("perennial_events", conversation_id)))
        return Event(**values)

    def _emit_specs(self, conn: Connection, conversation_id: str, run_id: str | None,
                    specs: list[EventSpec] | None) -> list[Event]:
        return [self._event(conn, conversation_id, spec.kind, spec.data, run_id,
                            causation_id=spec.causation_id) for spec in specs or []]

    async def emit(self, conversation_id: str, kind: str, data: JSON | None = None, run_id: str | None = None,
                   *, lease: Lease | None = None, status: str | None = None) -> Event:
        def operation(conn: Connection) -> Event:
            if lease:
                self._assert_lease(conn, lease)
            if status and (lease is None or lease.resource != "run:" + conversation_id):
                raise LeaseLost("Only the owning runner may change conversation status")
            isolation.require(self, conn, conversation_id)
            return self._event(conn, conversation_id, kind, data or {}, run_id, status)
        return await self.call(operation)

    async def record_usage(self, record: UsageRecord) -> Event:
        """The ``model.usage.recorded`` event and the call's tokens, in one transaction."""
        def operation(conn: Connection) -> Event:
            isolation.require(self, conn, record.conversation_id)
            project = add_call(self, conn, record)
            return self._event(conn, record.conversation_id, "model.usage.recorded",
                               {**record.to_json(), "project": project}, record.run_id)
        return await self.call(operation)

    async def list_events(self, conversation_id: str, after: int = 0, limit: int = 200) -> list[Event]:
        return [Event(**row) for row in await self._history_rows(conversation_id, "events", max(1, after + 1), limit=limit)]

    async def start_run(self, lease: Lease, conversation_id: str, text: str, request_id: str, *,
                        status: str = "running", correlation_id: str | None = None,
                        events: list[EventSpec] | None = None,
                        attachments: list[JSON] | None = None, wake: bool = False,
                        input_position: int | None = None, project: str = "") -> JSON:
        """Create the run and its input message, or return the run this request ID made.

        A ``wake`` run is started by finished detached work: its input is an SDK notice,
        run detail rather than a user's turn, so users see only its answer.

        ``_created`` in the result says which happened. A queued run is durable and
        runnable by any worker; ``running`` is the immediate-execution default.

        With ``input_position`` the input is the host's own user beat at that position
        (``answer()``): nothing is appended, the run takes the beat with a run item.
        """
        if not request_id or len(request_id) > 128:
            raise ValueError("request_id must contain 1..128 characters")
        if correlation_id is not None and not 1 <= len(correlation_id) <= 128:
            raise ValueError("correlation_id must contain 1..128 characters")
        def operation(conn: Connection) -> JSON:
            self._assert_scope(conn, lease, conversation_id)
            return self._start_run_conn(conn, conversation_id, text, request_id, status=status,
                correlation_id=correlation_id, events=events, attachments=attachments, wake=wake,
                input_position=input_position, project=project)
        return await self.call(operation)

    def _start_run_conn(self, conn: Connection, conversation_id: str, text: str, request_id: str, *,
                        status: str, correlation_id: str | None = None,
                        events: list[EventSpec] | None = None,
                        attachments: list[JSON] | None = None, promoting: bool = False,
                        wake: bool = False, input_position: int | None = None,
                        project: str = "") -> JSON:
        from .requests import input_hash as hash_input
        input_hash = hash_input(text if input_position is None else f"beat:{input_position}",
                                attachments or [])
        previous = conn.execute(select(s.runs).where(s.runs.c.conversation_id == conversation_id, s.runs.c.request_id == request_id)).mappings().first()
        if previous:
            if previous["input_hash"] != input_hash:
                raise ProtocolError("request_id was already used for different input")
            return {**dict(previous), "_created": False, "_events": []}
        pending = self.requests._request(conn, conversation_id, request_id)
        if pending and not promoting:
            if pending["input_hash"] != input_hash:
                raise ProtocolError("request_id was already used for different input")
            raise PendingRun("Request already accepted by the durable queue; use when_busy='queue'")
        conversation = isolation.require(self, conn, conversation_id)
        if conversation["status"] == "deleting":
            raise PendingRun("Conversation deletion is in progress")
        response_status = conn.scalar(select(s.responses.c.status).where(
            s.responses.c.id == request_id, s.responses.c.conversation_id == conversation_id))
        if response_status in {"completed", "failed", "cancelled", "incomplete"}:
            raise ProtocolError("Response request became terminal before run acceptance")
        if conversation["active_run_id"]:
            raise PendingRun("An unfinished run exists; call resume() before submitting another request")
        run_id = str(uuid4())
        now = self._now(conn)
        if wake and not project:
            # A run the SDK starts itself belongs where the conversation last worked.
            project = conn.scalar(select(s.runs.c.project).where(
                s.runs.c.conversation_id == conversation_id)
                .order_by(s.runs.c.created_at.desc()).limit(1)) or ""
        values = dict(project=project, id=run_id, conversation_id=conversation_id, request_id=request_id,
                      input_hash=input_hash, status=status, steps=0, created_at=now,
                      correlation_id=correlation_id or run_id, updated_at=now)
        conn.execute(insert(s.runs).values(**values))
        if input_position is not None:
            input_id = self._take_host_turn(conn, conversation_id, run_id, input_position)
        else:
            attachment_ids = self._link_files(conn, conversation_id, attachments)
            input_id = self._append(conn, conversation_id, role="user", content=text,
                                    run_id=run_id, attachments=attachment_ids, user_turn=not wake,
                                    raw={"sdk_generated": "background_wake"} if wake else None).id
        conn.execute(update(s.runs).where(s.runs.c.id == run_id).values(input_message_id=input_id))
        conn.execute(update(s.conversations).where(s.conversations.c.id == conversation_id).values(active_run_id=run_id, status=status))
        emitted = self._emit_specs(conn, conversation_id, run_id, events)
        return {**values, "input_message_id": input_id, "final_message_id": None,
                "reason": None, "started_at": None, "suspend_requested_at": None,
                "suspend_reason": None, "cancel_requested_at": None,
                "cancel_acknowledged_at": None, "cancel_reason": None,
                "_created": True, "_events": emitted}

    def _take_host_turn(self, conn: Connection, conversation_id: str, run_id: str, seq: int) -> int:
        """Make the host's user beat at ``seq`` the input of the run: its run item, and
        links for its files. Only a user beat of the conversation's own timeline that no
        run took yet qualifies."""
        timeline_id = self._timeline_of(conn, conversation_id)
        beat = conn.execute(select(s.timeline_beats).where(
            s.timeline_beats.c.timeline_id == timeline_id,
            s.timeline_beats.c.seq == seq)).mappings().first()
        if beat is None or beat["actor_type"] != "user" or beat["kind"] != "message":
            raise ProtocolError("The position is not a user turn of this conversation")
        if beat["state"] == "failed":
            raise ProtocolError("The user turn failed; complete or retry it before answering")
        if conn.scalar(select(s.run_items.c.seq).where(s.run_items.c.timeline_id == timeline_id,
                                                       s.run_items.c.seq == seq)) is not None:
            raise ProtocolError("The user turn was already taken by a run")
        now = self._now(conn)
        conn.execute(insert(s.run_items).values(
            timeline_id=timeline_id, seq=seq, conversation_id=conversation_id, run_id=run_id,
            role="user", finish_reason=None, content="", reasoning="", tool_calls=[],
            tool_call_id=None, name=None, raw={history.HOST_TURN: True}, created_at=now))
        self._link_beat_files(conn, conversation_id, [dict(beat)])
        return seq

    def _link_beat_files(self, conn: Connection, conversation_id: str, beats: list[JSON]) -> None:
        """Link the files of the conversation's own beats, so its runs may read them."""
        from .timeline import _unpack
        identifiers = [p.file_id for beat in beats
                       for p in _unpack(list(beat["parts"]), str(beat["text"] or ""))
                       if p.file_id is not None]
        if not identifiers:
            return
        ready = {str(r[0]) for r in conn.execute(select(s.files.c.id).where(
            s.files.c.id.in_(identifiers)))}
        self._link_files(conn, conversation_id, [{"id": i} for i in dict.fromkeys(identifiers) if i in ready])

    async def link_host_files(self, conversation_id: str, positions: list[int]) -> None:
        """Link the files of host beats at these positions of the conversation's own
        timeline (the run's view lists them; reading needs a link)."""
        if not positions:
            return

        def operation(conn: Connection) -> None:
            timeline_id = self._timeline_of(conn, conversation_id)
            beats = [dict(r) for r in conn.execute(select(s.timeline_beats).where(
                s.timeline_beats.c.timeline_id == timeline_id,
                s.timeline_beats.c.seq.in_(sorted(set(positions))))).mappings()]
            self._link_beat_files(conn, conversation_id, beats)
        await self.call(operation)

    async def find_run(self, conversation_id: str, run_id: str) -> JSON | None:
        def operation(conn: Connection) -> JSON | None:
            row = conn.execute(select(s.runs).where(
                s.runs.c.id == run_id, s.runs.c.conversation_id == conversation_id)).mappings().first()
            return dict(row) if row else None
        return await self.call(operation, write=False)

    async def find_execution(self, conversation_id: str, execution_key: str) -> JSON | None:
        def operation(conn: Connection) -> JSON | None:
            row = conn.execute(select(s.tool_executions).where(
                s.tool_executions.c.key == execution_key,
                s.tool_executions.c.conversation_id == conversation_id)).mappings().first()
            return dict(row) if row else None
        return await self.call(operation, write=False)

    async def get_run(self, run_id: str) -> JSON:
        return await self.call(lambda c: dict(c.execute(select(s.runs).where(s.runs.c.id == run_id)).mappings().one()), write=False)

    async def record_completion(self, lease: Lease, conversation_id: str, run_id: str, completion: Completion, *, request_id: str | None = None,
                                sink: list[Event] | None = None) -> Message:
        def operation(conn: Connection) -> tuple[Message, list[Event]]:
            self._assert_scope(conn, lease, conversation_id)
            run_conversation = conn.scalar(select(s.runs.c.conversation_id).where(s.runs.c.id == run_id))
            if run_conversation != conversation_id:
                raise ProtocolError("Run belongs to a different conversation")
            message = self._append(conn, conversation_id, role="assistant", content=completion.content,
                                   reasoning=completion.reasoning, tool_calls=completion.tool_calls, raw=completion.raw, run_id=run_id,
                                   # The column is 30 characters wide; an unexpected provider label
                                   # must be recorded, not rejected by the database.
                                   finish_reason=completion.finish_reason[:30])
            requested: list[Event] = []
            tool_meta = self.tool_meta(conversation_id)
            for ordinal, call in enumerate(completion.tool_calls):
                key = hashlib.sha256(f"{conversation_id}\0{message.id}\0{call['id']}".encode()).hexdigest()
                # The model's reason for the call never reaches the tool (steps.py).
                arguments, reason = take_reason(call["function"]["arguments"])
                conn.execute(insert(s.tool_executions).values(
                    key=key, conversation_id=conversation_id, run_id=run_id, assistant_message_id=message.id,
                    ordinal=ordinal, call_id=call["id"], name=call["function"]["name"],
                    arguments=arguments, step_reason=reason, status="prepared", attempts=0,
                ))
                family, kind, display = tool_meta.get(
                    call["function"]["name"], ("executor", "tool", None))
                requested.append(self._event(
                    conn, conversation_id, "tool.requested",
                    {"execution_key": key, "tool_call_id": call["id"],
                     "name": call["function"]["name"], "ordinal": ordinal,
                     "message_id": message.id, "reason": reason,
                     "family": family, "kind": kind, **({"card": display[0]} if display else {}),
                     **({"label": display[1]} if display and display[1] else {})}, run_id))
            conn.execute(update(s.runs).where(s.runs.c.id == run_id).values(steps=s.runs.c.steps + 1))
            if request_id:
                request = conn.execute(select(s.model_requests).where(
                    s.model_requests.c.id == request_id,
                    s.model_requests.c.conversation_id == conversation_id,
                    s.model_requests.c.run_id == run_id,
                ).with_for_update()).mappings().one()
                if request["response_message_id"] is not None:
                    raise ProtocolError("Model request already has a response")
                for item in request["coverage"]:
                    if item.get("synthetic") and completion.raw.get("delivery_form") == "notice":
                        continue
                    self._acknowledge_range(conn, conversation_id, item["job_id"],
                        start_char=item["start"], end_char=item["end"],
                        model_message_id=message.id, kind="model", request_id=request_id,
                        expected_revision=item["revision"])
                conn.execute(update(s.model_requests).where(s.model_requests.c.id == request_id)
                             .values(response_message_id=message.id))
            return message, requested
        message, requested_events = await self.call(operation)
        if sink is not None:
            sink.extend(requested_events)
        return message

    async def pending_tools(self, run_id: str) -> list[JSON]:
        return await self.call(lambda c: [dict(r) for r in c.execute(select(s.tool_executions).where(
            s.tool_executions.c.run_id == run_id, s.tool_executions.c.status != "completed",
        ).order_by(s.tool_executions.c.assistant_message_id, s.tool_executions.c.ordinal)).mappings()], write=False)

    async def tool_execution(self, key: str) -> JSON:
        return await self.call(lambda c: dict(c.execute(select(s.tool_executions).where(s.tool_executions.c.key == key)).mappings().one()), write=False)

    async def mark_tool_running(self, lease: Lease, key: str, *,
                                events: list[EventSpec] | None = None) -> list[Event]:
        def operation(conn: Connection) -> list[Event]:
            tool = conn.execute(select(s.tool_executions).where(s.tool_executions.c.key == key)).mappings().one()
            self._assert_scope(conn, lease, tool["conversation_id"])
            conn.execute(update(s.tool_executions).where(s.tool_executions.c.key == key, s.tool_executions.c.status != "completed").values(
                status="running", attempts=s.tool_executions.c.attempts + 1,
            ))
            conn.execute(update(s.conversations).where(
                s.conversations.c.id == tool["conversation_id"]).values(status="tool_call"))
            return self._emit_specs(conn, tool["conversation_id"], tool["run_id"], events)
        return await self.call(operation)

    async def mark_tool_uncertain(self, lease: Lease, key: str, error_type: str) -> None:
        def operation(conn: Connection) -> None:
            tool = conn.execute(select(s.tool_executions).where(s.tool_executions.c.key == key)).mappings().one()
            self._assert_scope(conn, lease, tool["conversation_id"])
            conn.execute(update(s.tool_executions).where(s.tool_executions.c.key == key, s.tool_executions.c.status != "completed").values(
                status="uncertain", error_type=error_type[:100],
            ))
        await self.call(operation)

    async def finish_tool(self, lease: Lease, key: str, result: ToolResult, *,
                          spans: list[JSON] | None = None,
                          events: list[EventSpec] | None = None,
                          sink: list[Event] | None = None) -> Message:
        """Commit the tool's reply and the events describing it in one transaction.

        Each event carries ``message_id`` automatically. Re-finishing an already completed
        call returns its existing reply and emits nothing, so a replay is harmless.
        """
        def operation(conn: Connection) -> tuple[Message, list[Event]]:
            tool_before = conn.execute(select(s.tool_executions.c.status).where(
                s.tool_executions.c.key == key)).scalar()
            message, tool = self._finish_tool_row(conn, lease, key, result, spans)
            emitted: list[Event] = []
            if tool_before != "completed":
                specs = [EventSpec(spec.kind, {**spec.data, "message_id": message.id},
                                   spec.causation_id) for spec in events or []]
                emitted = self._emit_specs(conn, tool["conversation_id"], tool["run_id"], specs)
            return message, emitted
        message, emitted = await self.call(operation)
        if sink is not None:
            sink.extend(emitted)
        return message

    def _finish_tool_row(self, conn: Connection, lease: Lease, key: str, result: ToolResult,
                         spans: list[JSON] | None) -> tuple[Message, JSON]:
        """Commit one tool reply, returning it with the journal row it completed."""
        self._assert_lease(conn, lease)
        tool = conn.execute(select(s.tool_executions).where(s.tool_executions.c.key == key)).mappings().one()
        if lease.resource != "run:" + tool["conversation_id"]:
            raise LeaseLost("Wrong tool's conversation lease")
        if tool["status"] == "completed":
            row = self._row_at(conn, tool["conversation_id"], tool["result_message_id"])
            if row is None:
                raise ProtocolError("A completed tool's reply is missing")
            return Message(**row), dict(tool)
        pending_before = conn.scalar(select(func.count()).select_from(s.tool_executions).where(
            s.tool_executions.c.run_id == tool["run_id"], s.tool_executions.c.status != "completed",
            or_(s.tool_executions.c.assistant_message_id < tool["assistant_message_id"], and_(
                s.tool_executions.c.assistant_message_id == tool["assistant_message_id"],
                s.tool_executions.c.ordinal < tool["ordinal"],
            )),
        ))
        if pending_before:
            raise ProtocolError("Resolve tool executions in their original order")
        stored = self._stored_result(conn, result.content, tool["conversation_id"], key)
        message = self._append(conn, tool["conversation_id"], role="tool", content=result.content,
            tool_call_id=tool["call_id"], name=tool["name"], raw={"is_error": result.is_error,
            "result_spans": spans or [], "stored_result_id": stored["id"] if stored else None,
            **({"refers": list(result.refers)} if result.refers else {}),
            **({"card": result.card} if result.card else {})}, run_id=tool["run_id"])
        if stored:
            conn.execute(update(s.tool_results).where(s.tool_results.c.id == stored["id"],
                s.tool_results.c.message_id.is_(None)).values(message_id=message.id))
        conn.execute(update(s.tool_executions).where(s.tool_executions.c.key == key).values(status="completed", result_message_id=message.id))
        # The reply and the "applied" mark commit together, so a submitted result can be
        # applied to the transcript at most once however many workers race to resume.
        conn.execute(update(s.tool_continuations).where(
            s.tool_continuations.c.execution_key == key,
            s.tool_continuations.c.state == "submitted",
        ).values(state="applied", applied_at=self._now(conn)))
        return message, dict(tool)

    async def resolve_tool_outcome(self, lease: Lease, conversation_id: str,
                                   execution_key: str, result: ToolResult) -> JSON:
        """Resolve a host-supplied outcome for both the job and its tool journal.

        Three invariants, all enforced in this one transaction:

        * The two records describe one execution, so they must agree. Resolving only the
          journal left a completed run beside a job that still claimed `uncertain`.
        * Resolution is not a way to overrule a live owner. While the previous claim's
          lease is still valid the call is rejected; an expired claim is fenced (a new
          generation) before the authoritative outcome is accepted, so a late settlement
          from the old owner can no longer overwrite it.
        * The transcript copy must contain the outcome the job now reports. When the tool
          journal already holds a different reply (a foreground failure that was
          committed as `uncertain`), a separate immutable reconciliation record is
          appended rather than relabelling the old message.
        """
        def operation(conn: Connection) -> JSON:
            now = self._now(conn)
            self._assert_lease(conn, lease)
            tool = conn.execute(select(s.tool_executions).where(
                s.tool_executions.c.key == execution_key)).mappings().one()
            if lease.resource != "run:" + tool["conversation_id"]:
                raise LeaseLost("Wrong tool's conversation lease")
            if tool["conversation_id"] != conversation_id:
                raise ProtocolError("Tool execution belongs to another conversation")
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.execution_key == execution_key,
            ).with_for_update()).mappings().first()
            job_row: JSON | None = dict(job) if job is not None else None
            revision: int | None = None
            if job_row is not None:
                revision = self._resolve_job_for_host(conn, job_row, result, now)
                if self._anchor_already_matches(conn, job_row, result, revision):
                    # Repeating the same authoritative outcome is idempotent: the record
                    # already there is the answer, so nothing new is appended.
                    return {"message_id": job_row["transcript_message_id"],
                            "job_id": job_row["id"], "state": job_row["state"],
                            "revision": revision,
                            "digest": hashlib.sha256(result.content.encode()).hexdigest()}

            content_digest = hashlib.sha256(result.content.encode()).hexdigest()
            message = self._tool_reply_for_resolution(
                conn, lease, dict(tool), result, job_row, revision)
            stored = self._stored_result(conn, result.content, conversation_id, execution_key)
            result_id = stored["id"] if stored else None
            if result_id is not None:
                conn.execute(update(s.tool_results).where(s.tool_results.c.id == result_id,
                    s.tool_results.c.conversation_id == conversation_id,
                    s.tool_results.c.message_id.is_(None)).values(message_id=message.id))
            state: str | None = None
            if job_row is not None and revision is not None:
                state = str(conn.scalar(select(s.async_jobs.c.state).where(
                    s.async_jobs.c.id == job_row["id"])))
                # The transcript copy and the revision it represents are written together,
                # so `archive_revision` can never name a revision the transcript lacks.
                conn.execute(update(s.async_jobs).where(
                    s.async_jobs.c.id == job_row["id"]).values(
                        transcript_message_id=message.id, archive_revision=revision))
                # Purge deletes the job row but keeps this journal anchor, so the outcome
                # stays addressable by job ID after retention.
                conn.execute(update(s.tool_executions).where(
                    s.tool_executions.c.key == execution_key).values(job_anchor={
                        "job_id": job_row["id"], "code": job_row["code"], "state": state, "revision": revision,
                        "generation": int(job_row["claim_generation"] or 0),
                        "digest": content_digest, "message_id": message.id}))
            return {"message_id": message.id,
                    "job_id": job_row["id"] if job_row is not None else None,
                    "state": state,
                    "revision": revision,
                    "digest": content_digest}
        return await self.call(operation)

    def _resolve_job_for_host(self, conn: Connection, job: JSON, result: ToolResult,
                              now: float) -> int:
        """Apply (or refuse) a host outcome, returning the revision it landed on."""
        state = job["state"]
        payload = self._result_size(conn, result.content, job["conversation_id"], job["execution_key"])
        digest = hashlib.sha256(result.content.encode()).hexdigest()
        if state in TERMINAL_JOB_STATES:
            # Idempotent only when it agrees. Two different answers for one execution is a
            # caller bug, and silently keeping either one invents history.
            if (str(job["result"] or "") != result.content
                    or bool(job["is_error"]) != bool(result.is_error)):
                raise ProtocolError(
                    "Execution is already settled with a different outcome; it cannot be "
                    "resolved again")
            return int(job["result_revision"])
        if state in {"running", "awaiting_external", "queued"}:
            owner_active = job["owner"] is not None and float(job["lease_until"] or 0) > now
            if owner_active:
                raise ProtocolError(
                    "Execution ownership is still active; wait for it to settle or expire "
                    "before supplying an authoritative outcome")
            # The owner is gone. Fence it first so a late settlement from that claim is
            # rejected instead of overwriting the host's answer.
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job["id"],
                s.async_jobs.c.claim_generation == job["claim_generation"],
            ).values(claim_generation=s.async_jobs.c.claim_generation + 1,
                     owner=None, lease_until=0, heartbeat_at=0))
        elif state != "uncertain":
            raise ProtocolError(f"Cannot resolve an execution in state {state!r}")

        revision = int(job["result_revision"]) + 1
        target = "failed" if result.is_error else "completed"
        conn.execute(update(s.async_jobs).where(
            s.async_jobs.c.id == job["id"],
            s.async_jobs.c.state == state,
        ).values(state=target, result=result.content, result_bytes=payload,
                 result_revision=revision, is_error=bool(result.is_error),
                 result_digest=digest, side_effects_certain=True, finished_at=now,
                 error_type=None, owner=None, lease_until=0,
                 state_revision=s.async_jobs.c.state_revision + 1))
        self._job_outbox(conn, job, "job_reconciled",
                         {"job_id": job["id"], "state": target}, revision, now)
        self._bump_job_work(conn, job, now)
        return revision

    def _anchor_already_matches(self, conn: Connection, job: JSON, result: ToolResult,
                                revision: int) -> bool:
        """Whether the job's permanent copy already holds this exact outcome/revision.

        The copy is either the journal's own reply (identical content) or a reconciliation
        record whose payload carries the header and records the result digest.
        """
        message_id = job.get("transcript_message_id")
        if message_id is None or int(job.get("archive_revision") or 0) != revision:
            return False
        existing = self._row_at(conn, job["conversation_id"], message_id)
        if existing is None:
            return False
        raw = existing["raw"] or {}
        if bool(raw.get("is_error")) != bool(result.is_error):
            return False
        if existing["content"] == result.content:
            return True
        return str(raw.get("digest") or "") == hashlib.sha256(
            result.content.encode()).hexdigest()

    def _tool_reply_for_resolution(self, conn: Connection, lease: Lease, tool: JSON,
                                   result: ToolResult, job: JSON | None,
                                   revision: int | None) -> Message:
        """The permanent, model-visible transcript copy of a host-supplied outcome.

        A still-pending journal is completed normally: its reply *is* the copy, and it
        carries result spans so the coverage of the producing model request acknowledges
        it exactly like any other foreground result.

        A journal that already answered (a foreground failure committed as `uncertain`)
        keeps that immutable reply. The confirmed outcome is appended as a separate
        reconciliation record instead of pretending the old message carries it. That
        record is deliberately **not** `context_hidden`: a hidden copy would never be
        rendered, so the model would never see the authoritative result and its read
        could never be acknowledged. It also carries spans for the same reason.
        """
        span_job = {"id": job["id"] if job is not None else tool["key"],
                    "result_revision": int(revision or 0)}
        if tool["status"] == "completed" and tool["result_message_id"] is not None:
            existing = self._row_at(conn, tool["conversation_id"], tool["result_message_id"])
            if existing is None:
                raise ProtocolError("A completed tool's reply is missing")
            if (existing["content"] == result.content
                    and bool(existing["raw"].get("is_error")) == bool(result.is_error)):
                return Message(**existing)
            content = RECONCILIATION_HEADER + result.content
            return self._append(
                conn, tool["conversation_id"], role="assistant", run_id=tool["run_id"],
                content=content,
                raw={"sdk_generated": "host_reconciliation",
                     "stored_result_id": (self._stored_result(conn, result.content, tool["conversation_id"], tool["key"]) or {}).get("id"),
                     "job_id": job["id"] if job else None,
                     "tool_execution_key": tool["key"],
                     "revision": revision,
                     "digest": hashlib.sha256(result.content.encode()).hexdigest(),
                     "is_error": result.is_error,
                     "result_spans": [result_span(span_job, result.content, content)]})
        spans = [result_span(span_job, result.content, result.content)]
        message, _ = self._finish_tool_row(conn, lease, tool["key"], result, spans)
        return message

    async def set_run_status(self, lease: Lease, run_id: str, status: str, *,
                             reason: str | None = None, final_message_id: int | None = None,
                             events: list[EventSpec] | None = None,
                             clear_suspend: bool = False) -> list[Event]:
        """Change the run's state, and commit the events describing it atomically.

        ``completed`` and ``cancelled`` are terminal and release the conversation's
        active-run slot; every other status leaves the run resumable.
        """
        def operation(conn: Connection) -> list[Event]:
            self._assert_lease(conn, lease)
            run = conn.execute(select(s.runs).where(s.runs.c.id == run_id).with_for_update()).mappings().one()
            self._assert_scope(conn, lease, run["conversation_id"])
            check_transition(run["status"], status)
            if run["status"] in {"completed", "cancelled"}:
                return []
            conversation = isolation.require(self, conn, run["conversation_id"])
            if conversation["active_run_id"] != run_id:
                raise ProtocolError("Run no longer owns the active slot")
            now = self._now(conn)
            values: JSON = dict(status=status, reason=reason, final_message_id=final_message_id,
                                updated_at=now)
            if status == "running" and run["started_at"] is None:
                values["started_at"] = now
            if clear_suspend:
                values.update(suspend_requested_at=None, suspend_reason=None)
            if status == "cancelled" and run["cancel_acknowledged_at"] is None:
                values["cancel_acknowledged_at"] = now
            conn.execute(update(s.runs).where(s.runs.c.id == run_id).values(**values))
            if status == "completed" and final_message_id is not None:
                # The run's final answer becomes the beat the user sees.
                history.publish_answer(conn, conversation["timeline_id"], int(final_message_id), now,
                                       {name: meta[1] for name, meta in self.tool_meta(run["conversation_id"]).items()})
            changes: JSON = {"status": status}
            if status in {"completed", "cancelled"}:
                changes["active_run_id"] = None
            conn.execute(update(s.conversations).where(s.conversations.c.id == run["conversation_id"]).values(**changes))
            emitted = self._emit_specs(conn, run["conversation_id"], run_id, events)
            if status in {"completed", "cancelled"}:
                emitted.extend(self.requests.promote(conn, run["conversation_id"]))
            return emitted
        return await self.call(operation)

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
                             attempt_id: str, previous_id: str | None, *,
                             expected_id: str | None = _UNSET,
                             allow_same_boundary: bool = False) -> str:
        """Commit a summary and advance the conversation's summary cursor.

        ``expected_id`` is the compare-and-swap target: the summary this commit replaces.
        It defaults to ``previous_id`` (the chain link it will store), which is the normal
        append case. Refinement at the *same* boundary passes the current summary as the
        CAS target while linking the new summary to the current one's own predecessor, so
        the chain stays acyclic and a stale writer cannot overwrite a newer refinement.

        ``allow_same_boundary`` exists because a recovery summary may re-cover exactly the
        prefix the current summary covers. Without it, the strictly advancing rule made
        every post-compaction recovery impossible: the cursor had already moved, so no
        legal boundary remained even though a better projection was available.
        """
        summary_id = str(uuid4())
        target = previous_id if expected_id is _UNSET else expected_id
        def operation(conn: Connection) -> None:
            self._assert_scope(conn, lease, conversation_id)
            conversation = conn.execute(select(s.conversations).where(s.conversations.c.id == conversation_id)).mappings().one()
            if conversation["summary_id"] != target:
                raise ProtocolError("Stale compaction boundary")
            if through_id < conversation["summary_until"]:
                raise ProtocolError("Stale compaction boundary")
            if through_id == conversation["summary_until"] and not allow_same_boundary:
                raise ProtocolError("Stale compaction boundary")
            if through_id >= history.next_position(conn, conversation["timeline_id"]):
                raise ProtocolError("Compaction boundary is outside the transcript")
            conn.execute(insert(s.summaries).values(id=summary_id, conversation_id=conversation_id, through_id=through_id,
                previous_id=previous_id, attempt_id=attempt_id, text=text, created_at=self._now(conn)))
            conn.execute(update(s.conversations).where(s.conversations.c.id == conversation_id).values(summary_id=summary_id, summary_until=through_id))
        await self.call(operation)
        return summary_id

    async def save_context_checkpoint(self, lease: Lease, conversation_id: str,
                                      checkpoint: JSON) -> None:
        """Persist the effective capacity this conversation learned, per profile and kind.

        The row is a *decision record*, not a prompt copy: it holds the target window, the
        estimate that produced the last request, the reserved output, the summary identity
        and boundary. A restart can therefore rebuild the recovery state without replaying
        the transcript, and an operator can explain why a conversation is compacting early.

        The write is fenced by the conversation's run lease for the same reason summary
        commits are: a stale runner must not raise another runner's learned ceiling after
        that runner has already shrunk it.
        """
        row = {
            "conversation_id": conversation_id,
            "profile_key": str(checkpoint["profile_key"]),
            "kind": str(checkpoint["kind"]),
            "window": int(checkpoint["window"]),
            "overflowed": bool(checkpoint.get("overflowed", False)),
            "observations": int(checkpoint.get("observations", 0)),
            "estimated_input": int(checkpoint.get("estimated_input", 0)),
            "requested_output": int(checkpoint.get("requested_output", 0)),
            "summary_id": checkpoint.get("summary_id"),
            "summary_through": int(checkpoint.get("summary_through", 0)),
            "usage": dict(checkpoint.get("usage") or {}),
        }
        def operation(conn: Connection) -> None:
            self._assert_scope(conn, lease, conversation_id)
            row["updated_at"] = self._now(conn)
            conn.execute(delete(s.context_checkpoints).where(
                s.context_checkpoints.c.conversation_id == conversation_id,
                s.context_checkpoints.c.profile_key == row["profile_key"],
                s.context_checkpoints.c.kind == row["kind"],
            ))
            conn.execute(insert(s.context_checkpoints).values(**row))
        await self.call(operation)

    async def load_context_checkpoints(self, conversation_id: str, *,
                                       older_than_seconds: float | None = None) -> list[JSON]:
        """Learned capacity rows for a conversation, optionally ignoring stale ones.

        Capacity is deployment state that can be corrected on the server, so a checkpoint
        is allowed to expire. Expired rows are still returned by the unfiltered call so an
        operational view can report what was learned and when.
        """
        def operation(conn: Connection) -> list[JSON]:
            query = select(s.context_checkpoints).where(
                s.context_checkpoints.c.conversation_id == conversation_id)
            if older_than_seconds is not None:
                query = query.where(
                    s.context_checkpoints.c.updated_at >= self._now(conn) - older_than_seconds)
            return [dict(r) for r in conn.execute(query).mappings()]
        return await self.call(operation, write=False)

    def _stage_chunks(self, conn: Connection, conversation_id: str, items: list[Chunk], retain: int) -> None:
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

    async def stage_chunks(self, lease: Lease, conversation_id: str, items: list[Chunk], retain: int) -> None:
        def operation(conn: Connection) -> None:
            self._assert_lease(conn, lease)
            if lease.resource != "memory:" + conversation_id:
                raise LeaseLost("Wrong memory lease")
            self._stage_chunks(conn, conversation_id, items, retain)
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
                isolation.clause(self, column=s.chunks.c.conversation_id),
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
            conn.execute(update(s.embedding_jobs).where(
                s.embedding_jobs.c.chunk_id.in_(select(s.chunks.c.id).where(isolation.clause(self, column=s.chunks.c.conversation_id))),
                s.embedding_jobs.c.state == "running",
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
        """Coalesced wakeup intent. Revisions only ever increase.

        The increment must happen *in SQL*. Reading the revision and writing a literal
        ``+1`` loses a concurrent completion's bump on PostgreSQL: two writers read the
        same value and one increment disappears, which is an invisible lost wakeup.
        """
        conn.execute(self._insert_ignore(s.conversation_work, {
            "conversation_id": conversation_id, "pending_revision": 1,
            "handled_revision": 0, "eligible_run_id": run_id,
            "claim_generation": 0, "claim_until": 0, "attempts": 0,
            "retry_at": 0, "updated_at": now,
        }))
        # Clearing retry_at matters: a deferral recorded for an older revision must not
        # hide this new intent, which would be indistinguishable from a lost wakeup.
        values: JSON = {
            "pending_revision": s.conversation_work.c.pending_revision + 1,
            "retry_at": 0,
            "updated_at": now,
        }
        if run_id is not None:
            values["eligible_run_id"] = run_id
        conn.execute(update(s.conversation_work).where(
            s.conversation_work.c.conversation_id == conversation_id,
        ).values(**values))
        revision = conn.scalar(select(s.conversation_work.c.pending_revision).where(
            s.conversation_work.c.conversation_id == conversation_id))
        return int(revision or 1)

    def _bump_job_work(self, conn: Connection, job: Mapping[Any, Any], now: float) -> None:
        """Wake whoever a job's outcome is for: its own conversation and, once a detached
        ``follow`` job has finished, every fork that holds the call (see _followers)."""
        self._bump_work(conn, job["conversation_id"], run_id=job["run_id"], now=now)
        if job["requested_mode"] != "detached" or job["delivery"] != "follow":
            return
        current = conn.execute(select(s.async_jobs.c.state, s.async_jobs.c.result_revision).where(
            s.async_jobs.c.id == job["id"])).first()
        if current is None or current[0] not in DETACHED_OUTCOMES:
            return
        for cid in self._followers(conn, job):
            # A pending delivery per fork: it keeps the job from being archived until
            # that fork has received the result.
            conn.execute(self._insert_ignore(s.async_job_deliveries, {
                "id": str(uuid4()), "conversation_id": cid, "job_id": job["id"],
                "result_revision": int(current[1]), "kind": "follow", "start_char": 0,
                "end_char": 0, "delivery_key": _follow_key(cid, int(current[1])),
                "message_id": None, "materialized_at": None, "retrieved_at": None,
                "model_request_message_id": None, "request_id": None, "content_start": None,
                "encoding": "plain"}))
            self._bump_work(conn, cid, run_id=None, now=now)

    def _followers(self, conn: Connection, job: Mapping[Any, Any]) -> list[str]:
        """The forks whose history holds a job's call: forked from its conversation at or
        after the call's reply, and every fork of those. A fork's ``parent_id`` is the
        ancestor that owns its branch point, so a fork of a fork that branched at an
        older position hangs off the older conversation and is checked against the call
        there."""
        launch = conn.scalar(select(s.tool_executions.c.result_message_id).where(
            s.tool_executions.c.conversation_id == job["conversation_id"],
            s.tool_executions.c.key == job["execution_key"]))
        if launch is None:
            return []
        children = select(s.conversations.c.id).where(s.conversations.c.status != "deleting")
        found: list[str] = []
        frontier = list(conn.scalars(children.where(
            s.conversations.c.parent_id == job["conversation_id"],
            s.conversations.c.parent_until >= int(launch))))
        while frontier:
            cid = frontier.pop()
            if cid in found:
                continue
            found.append(cid)
            frontier.extend(conn.scalars(children.where(s.conversations.c.parent_id == cid)))
        return sorted(found)

    async def detached_results(self, conversation_id: str) -> list[JSON]:
        """Finished detached results this conversation has not been given, oldest first:
        its own, and those of ``follow`` jobs from the conversation it was forked from.
        A job that reached this conversation from another one carries ``_follower``."""
        def operation(conn: Connection) -> list[JSON]:
            delivered = select(s.async_job_deliveries.c.id).where(
                s.async_job_deliveries.c.job_id == s.async_jobs.c.id,
                s.async_job_deliveries.c.conversation_id == conversation_id,
                s.async_job_deliveries.c.result_revision == s.async_jobs.c.result_revision,
                s.async_job_deliveries.c.kind == "synthetic",
                s.async_job_deliveries.c.message_id.is_not(None)).exists()
            own = [dict(r) for r in conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.requested_mode == "detached",
                s.async_jobs.c.state.in_(list(DETACHED_OUTCOMES)),
                s.async_jobs.c.retrieved_at.is_(None),
                ~delivered).order_by(s.async_jobs.c.finished_at, s.async_jobs.c.id)).mappings()]
            follow = s.async_job_deliveries
            followed = [{**dict(r), "_follower": True} for r in conn.execute(
                select(s.async_jobs).join(follow, follow.c.job_id == s.async_jobs.c.id).where(
                    follow.c.conversation_id == conversation_id, follow.c.kind == "follow",
                    follow.c.message_id.is_(None),
                    follow.c.result_revision == s.async_jobs.c.result_revision,
                    s.async_jobs.c.state.in_(list(DETACHED_OUTCOMES)),
                ).order_by(s.async_jobs.c.finished_at, s.async_jobs.c.id)).mappings()]
            return own + followed
        return await self.call(operation, write=False)

    async def ancestor_job(self, conversation_id: str, job_id: str) -> JSON | None:
        """Where a job lives when it is not this conversation's but one of its ancestors':
        ``{"delivery": "origin" | "follow", "state": ...}``, or None. ``follow`` means the
        result comes here too (this fork holds the call); otherwise it stays with the
        conversation that made the call. Lets a fork tell the model why it cannot read a
        job it sees in its history, instead of claiming the job does not exist."""
        def operation(conn: Connection) -> JSON | None:
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().first()
            if job is None or job["conversation_id"] == conversation_id:
                return None
            cid: str | None = conversation_id
            seen: set[str] = set()
            while cid is not None and cid not in seen:
                seen.add(cid)
                cid = conn.scalar(select(s.conversations.c.parent_id).where(
                    s.conversations.c.id == cid))
                if cid == job["conversation_id"]:
                    follows = (job["requested_mode"] == "detached" and job["delivery"] == "follow"
                               and conversation_id in self._followers(conn, job))
                    return {"delivery": "follow" if follows else "origin", "state": job["state"]}
            return None
        return await self.call(operation, write=False)

    def _followers_pending(self, conn: Connection, job_id: str) -> bool:
        return conn.scalar(select(s.async_job_deliveries.c.id).where(
            s.async_job_deliveries.c.job_id == job_id, s.async_job_deliveries.c.kind == "follow",
            s.async_job_deliveries.c.message_id.is_(None)).limit(1)) is not None

    def _ancestors(self, conn: Connection, conversation_id: str) -> list[str]:
        """This conversation and the ones it was forked from, nearest first."""
        chain: list[str] = []
        current: str | None = conversation_id
        while current is not None and current not in chain:
            chain.append(current)
            current = conn.scalar(select(s.conversations.c.parent_id).where(
                s.conversations.c.id == current))
        return chain

    def _next_job_code(self, conn: Connection, conversation_id: str) -> str:
        """The next short code for a job of this conversation. A fork continues after the
        newest code of its lineage, so a code it hands out never names a job it inherited.
        The conversation row is locked, so concurrent registrations take turns."""
        conn.execute(select(s.conversations.c.id).where(
            s.conversations.c.id == conversation_id).with_for_update())
        last = conn.scalar(select(s.async_jobs.c.code).where(
            s.async_jobs.c.conversation_id.in_(self._ancestors(conn, conversation_id)))
            .order_by(*shortcodes.newest_first(s.async_jobs.c.code)).limit(1))
        return shortcodes.next_code(last)

    async def job_by_code(self, conversation_id: str, code: str) -> str | None:
        """The job a code names in this conversation: its own job, else the nearest
        ancestor's job with that code (one this fork inherited). None if there is none."""
        def operation(conn: Connection) -> str | None:
            if self.scope_bound:
                isolation.require(self, conn, conversation_id)
            for cid in self._ancestors(conn, conversation_id):
                found = conn.scalar(select(s.async_jobs.c.id).where(
                    s.async_jobs.c.conversation_id == cid, s.async_jobs.c.code == code))
                if found is not None:
                    return str(found)
            return None
        return await self.call(operation, write=False)

    async def readable_job(self, conversation_id: str, job_id: str) -> JSON | None:
        """A job this conversation may read: its own, or one whose result was delivered
        to it as a fork that follows the job."""
        def operation(conn: Connection) -> JSON | None:
            if self.scope_bound:
                isolation.require(self, conn, conversation_id)
            row = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id, s.async_jobs.c.conversation_id == conversation_id,
            )).mappings().first()
            if row is None:
                followed = conn.scalar(select(s.async_job_deliveries.c.id).where(
                    s.async_job_deliveries.c.job_id == job_id,
                    s.async_job_deliveries.c.conversation_id == conversation_id,
                    s.async_job_deliveries.c.kind == "follow").limit(1))
                if followed is None:
                    return None
                row = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id)).mappings().first()
            return self._job_snapshot(conn, dict(row)) if row else None
        return await self.call(operation, write=False)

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
        identity_hash: str | None = None,
        background_visible: bool = False,
        delivery: str = "origin",
        timeout_seconds: float | None = None,
        limits: AsyncToolConfig | None = None,
        recovery_policy: str = "manual",
        max_launches: int = 1,
        observation_policy: str = "active",
    ) -> JSON:
        """Create (or locate) the execution record before any side effect.

        Locating an existing record is not enough: the caller must be about to run the
        same identity that was authorized. A version-2 handler must not execute a job
        the journal recorded against version 1, so a mismatch raises
        :class:`ExecutionIdentityError` and leaves the row untouched.
        """
        def operation(conn: Connection) -> JSON:
            self._assert_scope(conn, lease, conversation_id)
            now = self._now(conn)
            existing = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.execution_key == execution_key,
            )).mappings().first()
            if existing is not None:
                _assert_identity(dict(existing), tool_name=tool_name, skill_name=skill_name,
                                 backend=backend, handler_version=handler_version,
                                 identity_hash=identity_hash)
                return {**dict(existing), "db_now": now}
            if limits:
                if not self.sqlite:
                    conn.exec_driver_sql("SELECT pg_advisory_xact_lock(478614838)")
                active = and_(s.async_jobs.c.state.in_(["queued", "running", "awaiting_external"]),
                              or_(s.async_jobs.c.state == "queued",
                                  s.async_jobs.c.owner.is_not(None),
                                  s.async_jobs.c.lease_until > 0))
                local = conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                    active, s.async_jobs.c.conversation_id == conversation_id)) or 0
                queued = conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                    s.async_jobs.c.state == "queued")) or 0
                # Capacity is per conversation. A database-wide running cap would let one
                # owner's work refuse another owner's call, so none is enforced here.
                if local >= limits.max_running_jobs_per_conversation or queued >= limits.max_queued_jobs:
                    raise ValueError("Capacity: execution reservations are exhausted; retry later.")
                retained = conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                    s.async_jobs.c.conversation_id == conversation_id)) or 0
                if retained >= limits.max_retained_jobs_per_conversation:
                    raise ValueError("Capacity: finished jobs are archived automatically after reading; retry later.")
            job_id = str(uuid4())
            values = dict(
                id=job_id, conversation_id=conversation_id, code=self._next_job_code(conn, conversation_id),
                run_id=run_id,
                execution_key=execution_key, tool_name=tool_name, skill_name=skill_name,
                backend=backend, handler_version=handler_version,
                identity_hash=identity_hash, arguments=arguments,
                requested_mode=requested_mode, background_visible=background_visible,
                background_reason="requested" if requested_mode != "foreground" else None,
                delivery=delivery,
                state="queued", state_revision=1, generation=1, owner=None,
                lease_until=0, heartbeat_at=0, attempts=0, claim_generation=0,
                # The budget is recorded now but `deadline_at` is only set at claim time,
                # so time spent queued does not consume the execution allowance.
                timeout_seconds=timeout_seconds, deadline_at=None,
                created_at=now, progress={}, progress_revision=0,
                side_effects_certain=True, result_bytes=0, result_revision=0,
                is_error=False, retrieved_revision=0, result_truncated=False,
                launch_number=0, dispatch_intent_at=None, recovery_due_at=None,
                recovery_policy=recovery_policy, max_launches=max_launches,
                observation_policy=observation_policy,
            )
            conn.execute(insert(s.async_jobs).values(**values))
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().one())
        return await self.call(operation)

    async def reopen_job(self, job_id: str, *, expected_generation: int) -> JSON | None:
        """Re-open an uncertain job for a policy-approved same-launch retransmission.

        The policy decision belongs to the common recovery engine; this transaction only
        applies a deduplicated same-launch retransmission. The original launch identity,
        dispatch marker and absolute deadline are preserved, and the fencing generation
        and claim examined must still be current.
        """
        def operation(conn: Connection) -> JSON | None:
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().first()
            if job is None or job["state"] != "uncertain":
                return dict(job) if job is not None else None
            if int(job["claim_generation"] or 0) != expected_generation:
                return dict(job)
            if job.get("recovery_policy") != "deduplicated_launch":
                return dict(job)
            if job.get("cancel_requested_at") is not None:
                return dict(job)
            now = self._now(conn)
            launch = max(1, int(job.get("launch_number") or 0))
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.state == "uncertain",
                s.async_jobs.c.claim_generation == expected_generation,
            ).values(
                state="queued", state_revision=s.async_jobs.c.state_revision + 1,
                attempts=s.async_jobs.c.attempts + 1,
                owner=None, lease_until=0, heartbeat_at=0,
                started_at=func.coalesce(s.async_jobs.c.started_at, now),
                finished_at=None, deadline_at=job["deadline_at"],
                launch_number=launch,
                dispatch_intent_at=job["dispatch_intent_at"] or now,
                recovery_due_at=None,
                remote_operation_id=None,
                result=None, result_bytes=0, result_revision=s.async_jobs.c.result_revision + 1,
                is_error=False, error_type=None, side_effects_certain=True,
                retrieved_at=None, retrieved_revision=0, archived_at=None, purge_after=None,
                awaiting_detail=None, progress={}, progress_revision=0,
            ))
            updated = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().one()
            return _with_remaining(dict(updated), now, time.monotonic())
        return await self.call(operation)

    async def claim_job(self, job_id: str, owner: str, ttl: float) -> JSON | None:
        """Start a queued job, or take over an expired never-started attempt.

        The returned row carries the new ``claim_generation`` fencing token: every later
        terminal, progress, and lease write must present it, so a stale claimant can
        never overwrite a successor's outcome.
        """
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            row = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id).with_for_update()).mappings().one()
            never_dispatched = (row["dispatch_intent_at"] is None
                                and int(row["launch_number"] or 0) == 0)
            claimable = row["state"] == "queued" or (
                row["state"] in {"running", "awaiting_external"}
                and never_dispatched and float(row["lease_until"] or 0) <= now
            )
            if not claimable:
                return None
            budget = row["timeout_seconds"]
            # The absolute deadline is fixed at the first claim and preserved on every
            # later reclaim; a never-dispatched attempt does not earn a fresh budget.
            deadline = row["deadline_at"]
            if deadline is None and budget:
                deadline = now + float(budget)
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.state.in_(["queued", "running", "awaiting_external"]),
            ).values(
                state="running", owner=owner, lease_until=now + ttl, heartbeat_at=now,
                error_type=None,
                attempts=s.async_jobs.c.attempts + 1,
                started_at=func.coalesce(s.async_jobs.c.started_at, now),
                claim_generation=s.async_jobs.c.claim_generation + 1,
                deadline_at=deadline,
                state_revision=s.async_jobs.c.state_revision + 1,
            ))
            claimed = dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().one())
            # The remainder is computed against the *database* clock, in the transaction
            # that set the deadline. Subtracting a host wall clock from a database epoch
            # timestamp let clock drift extend or truncate the execution budget.
            return self._job_snapshot(conn, claimed)
        return await self.call(operation)

    async def abandon_observation(self, job_id: str, owner: str, generation: int,
                                  launch_number: int) -> bool:
        """Drop this observer's lease without discarding work or writing a result."""
        def operation(conn: Connection) -> bool:
            now = self._now(conn)
            result = conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.owner == owner,
                s.async_jobs.c.claim_generation == generation,
                s.async_jobs.c.launch_number == launch_number,
                s.async_jobs.c.state.in_(["running", "awaiting_external"]),
            ).values(
                owner=None, lease_until=0, heartbeat_at=now, recovery_due_at=now,
            ))
            return bool(result.rowcount)
        return await self.call(operation)

    async def job_heartbeat(self, job_id: str, owner: str, generation: int,
                            ttl: float, *, launch_number: int | None = None) -> bool:
        """Renew the lease of the *current* claim (and launch) only."""
        def operation(conn: Connection) -> bool:
            now = self._now(conn)
            conditions = [
                s.async_jobs.c.id == job_id, s.async_jobs.c.owner == owner,
                s.async_jobs.c.claim_generation == generation,
                s.async_jobs.c.lease_until > now,
                s.async_jobs.c.state.in_(["running", "awaiting_external"]),
            ]
            if launch_number is not None:
                conditions.append(s.async_jobs.c.launch_number == launch_number)
            result = conn.execute(update(s.async_jobs).where(*conditions).values(
                lease_until=now + ttl, heartbeat_at=now))
            return bool(result.rowcount)
        return await self.call(operation)

    async def reserve_dispatch(self, job_id: str, owner: str, generation: int, *,
                               launch_number: int | None = None,
                               new_launch: bool = False,
                               clear_handle: bool = False) -> JSON | None:
        """Reserve the physical launch and commit dispatch intent before any I/O.

        The first dispatch reserves launch 1. A replacement increments the launch once
        after the caller holds a ``ConfirmedStopped`` verdict and the stored policy
        permits it. A deduplicated retransmission reuses the same launch and marker.
        """
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().first()
            if job is None:
                return None
            authority = and_(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.owner == owner,
                s.async_jobs.c.claim_generation == generation,
                s.async_jobs.c.lease_until > now,
                s.async_jobs.c.state.in_(["running", "awaiting_external"]),
            )
            if (job["owner"] != owner or int(job["claim_generation"] or 0) != generation
                    or float(job["lease_until"] or 0) <= now
                    or job["state"] not in {"running", "awaiting_external"}):
                return None
            if launch_number is not None and int(job["launch_number"] or 0) != launch_number:
                return None
            if job["cancel_requested_at"] is not None:
                return None
            current_launch = int(job["launch_number"] or 0)
            if new_launch and current_launch > 0:
                may_replace = and_(
                    authority,
                    s.async_jobs.c.cancel_requested_at.is_(None),
                    or_(s.async_jobs.c.deadline_at.is_(None), s.async_jobs.c.deadline_at > now),
                    s.async_jobs.c.launch_number < s.async_jobs.c.max_launches,
                )
                updated = conn.execute(update(s.async_jobs).where(may_replace).values(
                    launch_number=s.async_jobs.c.launch_number + 1,
                    dispatch_intent_at=now,
                    remote_operation_id=None,
                    recovery_due_at=None,
                    progress={}, progress_revision=0,
                    awaiting_detail=None,
                    state_revision=s.async_jobs.c.state_revision + 1,
                ))
                if not updated.rowcount:
                    return None
                row = dict(conn.execute(select(s.async_jobs).where(
                    s.async_jobs.c.id == job_id)).mappings().one())
                self._event(conn, row["conversation_id"], "job.recovery_launch", {
                    "job_id": job_id, "execution_key": row["execution_key"],
                    "previous_launch": current_launch, "launch_number": int(row["launch_number"]),
                    "reason": "confirmed_stopped_restart",
                }, row["run_id"])
                return self._job_snapshot(conn, row)
            if current_launch == 0:
                updated = conn.execute(update(s.async_jobs).where(
                    authority, s.async_jobs.c.launch_number == 0,
                    s.async_jobs.c.cancel_requested_at.is_(None),
                ).values(
                    launch_number=1, dispatch_intent_at=now,
                    state_revision=s.async_jobs.c.state_revision + 1,
                ))
                if not updated.rowcount:
                    return None
            else:
                # Same-launch retransmission (deduplicated / confirmed absent): the
                # marker and launch identity stay unchanged.
                values: JSON = {}
                if job["dispatch_intent_at"] is None:
                    values["dispatch_intent_at"] = now
                if clear_handle:
                    values["remote_operation_id"] = None
                    values["recovery_due_at"] = None
                if values:
                    conn.execute(update(s.async_jobs).where(authority).values(**values))
            row = dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
            return self._job_snapshot(conn, row)
        return await self.call(operation)

    async def claim_recovery_job(self, examined: Mapping[str, Any], owner: str,
                                 ttl: float) -> JSON | None:
        """Atomically claim one exactly examined job for recovery.

        Compare-and-swap over ID, generation, launch number, state revision, lease expiry
        and allowed states. A moved or superseded item returns ``None``.
        """
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            job_id = examined["id"]
            row = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().first()
            if row is None:
                return None
            if int(row["state_revision"] or 0) != int(examined["state_revision"] or 0):
                return None
            if int(row["claim_generation"] or 0) != int(examined["claim_generation"] or 0):
                return None
            if int(row["launch_number"] or 0) != int(examined["launch_number"] or 0):
                return None
            if row["state"] == "queued":
                live = conn.scalar(select(s.leases.c.resource).where(
                    s.leases.c.resource == "run:" + row["conversation_id"],
                    s.leases.c.expires_at > now).limit(1))
                if live is not None:
                    return None
                if row["recovery_due_at"] is not None and float(row["recovery_due_at"]) > now:
                    return None
                budget = row["timeout_seconds"]
                deadline = row["deadline_at"]
                if deadline is None and budget:
                    deadline = now + float(budget)
                updated = conn.execute(update(s.async_jobs).where(
                    s.async_jobs.c.id == job_id, s.async_jobs.c.state == "queued",
                    s.async_jobs.c.state_revision == row["state_revision"],
                    s.async_jobs.c.recovery_due_at.is_(None)
                        | (s.async_jobs.c.recovery_due_at <= now),
                ).values(
                    state="running", owner=owner, lease_until=now + ttl, heartbeat_at=now,
                    error_type=None, attempts=s.async_jobs.c.attempts + 1,
                    started_at=func.coalesce(s.async_jobs.c.started_at, now),
                    claim_generation=s.async_jobs.c.claim_generation + 1,
                    deadline_at=deadline,
                    state_revision=s.async_jobs.c.state_revision + 1,
                ))
                if not updated.rowcount:
                    return None
            elif row["state"] in {"running", "awaiting_external"}:
                if float(row["lease_until"] or 0) > now:
                    return None
                if row["recovery_due_at"] is not None and float(row["recovery_due_at"]) > now:
                    return None
                updated = conn.execute(update(s.async_jobs).where(
                    s.async_jobs.c.id == job_id,
                    s.async_jobs.c.claim_generation == row["claim_generation"],
                    s.async_jobs.c.launch_number == row["launch_number"],
                    s.async_jobs.c.state_revision == row["state_revision"],
                    s.async_jobs.c.state.in_(["running", "awaiting_external"]),
                    s.async_jobs.c.lease_until <= now,
                    or_(s.async_jobs.c.recovery_due_at.is_(None),
                        s.async_jobs.c.recovery_due_at <= now),
                ).values(
                    owner=owner, claim_generation=s.async_jobs.c.claim_generation + 1,
                    attempts=s.async_jobs.c.attempts + 1,
                    lease_until=now + ttl, heartbeat_at=now,
                    recovery_due_at=None,
                    state_revision=s.async_jobs.c.state_revision + 1,
                ))
                if not updated.rowcount:
                    return None
            else:
                return None
            claimed = dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one())
            return self._job_snapshot(conn, claimed)
        return await self.call(operation)

    async def park_passive(self, job_id: str, owner: str, generation: int,
                           launch_number: int, *,
                           retry_delay_seconds: float | None = None,
                           awaiting_detail: str | None = None) -> JSON | None:
        """Hand back an operational job without holding a live observer lease."""
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().first()
            if job is None:
                return None
            if (job["owner"] != owner or int(job["claim_generation"] or 0) != generation
                    or int(job["launch_number"] or 0) != launch_number
                    or job["state"] not in {"running", "awaiting_external"}
                    or float(job["lease_until"] or 0) <= now):
                return None
            when = now + max(0.0, float(retry_delay_seconds or 0))
            due = min(when, float(job["deadline_at"])) if job["deadline_at"] is not None else when
            values: JSON = dict(
                state="awaiting_external", owner=None, lease_until=0, heartbeat_at=now,
                recovery_due_at=due,
                state_revision=s.async_jobs.c.state_revision + 1,
            )
            if awaiting_detail is not None:
                values["awaiting_detail"] = awaiting_detail[:200]
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.owner == owner,
                s.async_jobs.c.claim_generation == generation,
                s.async_jobs.c.launch_number == launch_number,
            ).values(**values))
            return self._job_snapshot(conn, dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one()))
        return await self.call(operation)

    async def release_recovery(self, job_id: str, owner: str, generation: int, *,
                               launch_number: int,
                               retry_at: float | None = None,
                               retry_delay_seconds: float | None = None,
                               awaiting_detail: str | None = None) -> JSON | None:
        """Release an owner after an unavailable probe, preserving handle and launch."""
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().first()
            if job is None:
                return None
            if (job["owner"] != owner or int(job["claim_generation"] or 0) != generation
                    or int(job["launch_number"] or 0) != launch_number
                    or job["state"] not in {"running", "awaiting_external"}
                    or float(job["lease_until"] or 0) <= now):
                return None
            when = float(retry_at) if retry_at is not None else now + float(retry_delay_seconds or 0)
            due = min(when, float(job["deadline_at"])) if job["deadline_at"] is not None else when
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.owner == owner,
                s.async_jobs.c.claim_generation == generation,
                s.async_jobs.c.launch_number == launch_number,
            ).values(
                owner=None, lease_until=0, heartbeat_at=now, recovery_due_at=due,
                state_revision=s.async_jobs.c.state_revision + 1,
            ))
            return self._job_snapshot(conn, dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one()))
        return await self.call(operation)

    async def release_owner_unavailable(self, job_id: str, owner: str, generation: int,
                                        launch_number: int, *,
                                        retry_delay_seconds: float) -> JSON | None:
        """Release an expired owner without a claim when its target is unavailable."""
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().first()
            if job is None:
                return None
            if (job["owner"] != owner or int(job["claim_generation"] or 0) != generation
                    or int(job["launch_number"] or 0) != launch_number
                    or job["state"] not in {"running", "awaiting_external"}
                    or float(job["lease_until"] or 0) > now):
                # An expired-owner probe must not withdraw a live lease: a heartbeat
                # keeps the same generation and revision, so only lease expiry proves
                # the owner is gone.
                return None
            when = now + max(0.0, retry_delay_seconds)
            due = min(when, float(job["deadline_at"])) if job["deadline_at"] is not None else when
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.owner == owner,
                s.async_jobs.c.claim_generation == generation,
                s.async_jobs.c.launch_number == launch_number,
            ).values(owner=None, lease_until=0, heartbeat_at=now,
                     recovery_due_at=due,
                     state_revision=s.async_jobs.c.state_revision + 1))
            return self._job_snapshot(conn, dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id)).mappings().one()))
        return await self.call(operation)

    async def set_recovery_due(self, job_id: str, *, expected_state_revision: int,
                               expected_launch_number: int,
                               retry_at: float | None = None,
                               retry_delay_seconds: float | None = None) -> bool:
        """Defer an unowned recovery item without acquiring a claim."""
        def operation(conn: Connection) -> bool:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs.c.deadline_at).where(
                s.async_jobs.c.id == job_id)).first()
            if job is None:
                return False
            when = float(retry_at) if retry_at is not None else now + float(retry_delay_seconds or 0)
            due = min(when, float(job[0])) if job[0] is not None else when
            result = conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.state_revision == expected_state_revision,
                s.async_jobs.c.launch_number == expected_launch_number,
                s.async_jobs.c.owner.is_(None),
                s.async_jobs.c.state.in_(["queued", "running", "awaiting_external"]),
                or_(s.async_jobs.c.recovery_due_at.is_(None),
                    s.async_jobs.c.recovery_due_at <= now),
            ).values(recovery_due_at=due,
                     state_revision=s.async_jobs.c.state_revision + 1))
            return bool(result.rowcount)
        return await self.call(operation)

    async def offload_job_result(self, cid: str, job_id: str, revision: int, content: str) -> JSON | None:
        def operation(conn: Connection) -> JSON | None:
            conn.execute(update(s.async_jobs).where(s.async_jobs.c.conversation_id == cid,
                s.async_jobs.c.id == job_id, s.async_jobs.c.result_revision == revision).values(
                    result=content, result_digest=hashlib.sha256(content.encode()).hexdigest()))
            row = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id,
                s.async_jobs.c.conversation_id == cid, s.async_jobs.c.result_revision == revision)).mappings().first()
            return dict(row) if row else None
        return await self.call(operation)

    async def execution_job(self, job_id: str) -> JSON | None:
        row = await self.call(lambda c: c.execute(select(s.async_jobs).where(
            s.async_jobs.c.id == job_id)).mappings().first(), write=False)
        return dict(row) if row else None

    async def job_control(self, job_id: str) -> JSON | None:
        """Minimal control view polled by a live owner's heartbeat task."""
        row = await self.call(lambda c: c.execute(select(
            s.async_jobs.c.state, s.async_jobs.c.cancel_requested_at,
            s.async_jobs.c.cancel_confirmed_at, s.async_jobs.c.owner,
            s.async_jobs.c.claim_generation,
        ).where(s.async_jobs.c.id == job_id).with_for_update()).mappings().first(), write=False)
        return dict(row) if row else None

    async def set_remote_operation(self, job_id: str, owner: str, generation: int,
                                   operation_id: str, *,
                                   launch_number: int | None = None) -> None:
        """Persist the backend handle exactly, before polling it.

        The handle is opaque: slicing it to fit an old column produced a different (or
        nonexistent) remote identity after a restart. It is stored verbatim; a value
        beyond the documented contract raises instead of being normalized, so an already
        started backend is reported as uncertain rather than silently re-addressed.
        """
        if not isinstance(operation_id, str) or not operation_id:
            raise ProtocolError("Remote operation handle must be a nonempty string")
        if len(operation_id) > MAX_REMOTE_OPERATION_ID:
            raise ProtocolError(
                "Remote operation handle exceeds the supported durable length; the "
                "outcome must be reconciled with the backend")
        def operation(conn: Connection) -> None:
            now = self._now(conn)
            # A handle is append-only evidence, not a renewal or result write. The
            # originating generation may publish it after expiry until a successor
            # takes over; otherwise a slow start can lose its only recovery identity.
            active = and_(s.async_jobs.c.owner == owner,
                          s.async_jobs.c.state.in_(["running", "awaiting_external"]))
            unresolved = and_(s.async_jobs.c.state == "uncertain",
                              s.async_jobs.c.owner.is_(None))
            conditions = [
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.claim_generation == generation,
                s.async_jobs.c.remote_operation_id.is_(None),
                or_(active, unresolved),
            ]
            if launch_number is not None:
                conditions.append(s.async_jobs.c.launch_number == launch_number)
            values: JSON = {"remote_operation_id": operation_id}
            # Direct journal users may record a handle without reserving a launch. A
            # handle proves a physical launch existed, so the journal is upgraded
            # conservatively rather than pretending the operation was never sent.
            current = conn.execute(select(
                s.async_jobs.c.launch_number, s.async_jobs.c.dispatch_intent_at,
            ).where(s.async_jobs.c.id == job_id)).first()
            if current is not None and int(current[0] or 0) == 0:
                values["launch_number"] = 1
                values["dispatch_intent_at"] = current[1] or now
            conn.execute(update(s.async_jobs).where(*conditions).values(**values))
        await self.call(operation)

    async def record_execution_refusal(self, job_id: str, generation: int,
                                       error_type: str) -> bool:
        """Record a registry mismatch without consuming a never-started execution."""
        def operation(conn: Connection) -> bool:
            return bool(conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.claim_generation == generation,
                s.async_jobs.c.state == "queued", s.async_jobs.c.started_at.is_(None),
                or_(s.async_jobs.c.error_type.is_(None), s.async_jobs.c.error_type != error_type),
            ).values(error_type=error_type,
                     state_revision=s.async_jobs.c.state_revision + 1)).rowcount)
        return await self.call(operation)

    async def report_job_progress(self, job_id: str, owner: str, generation: int, *,
                                  message: str | None,
                                  fraction: float | None, max_bytes: int = 4096) -> int:
        """Fenced progress write. Bytes are checked, not characters."""
        def operation(conn: Connection) -> int:
            now = self._now(conn)
            row = conn.execute(select(s.async_jobs.c.progress, s.async_jobs.c.progress_revision).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.owner == owner,
                s.async_jobs.c.claim_generation == generation,
                s.async_jobs.c.lease_until > now,
                s.async_jobs.c.state.in_(["running", "awaiting_external"]),
            ).with_for_update()).mappings().first()
            if row is None:
                return -1
            payload = dict(row["progress"] or {})
            payload["updated_at"] = now
            if message is not None:
                payload["message"] = message[:500]
            if fraction is not None:
                payload["fraction"] = round(float(fraction), 4)
            if len(json_text(payload).encode()) > max_bytes:
                payload.pop("message", None)
            revision = int(row["progress_revision"]) + 1
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id, s.async_jobs.c.owner == owner,
                s.async_jobs.c.claim_generation == generation,
                s.async_jobs.c.lease_until > now,
                s.async_jobs.c.state.in_(["running", "awaiting_external"]),
            ).values(progress=payload, progress_revision=s.async_jobs.c.progress_revision + 1,
                     heartbeat_at=self._now(conn)))
            return revision
        return await self.call(operation)

    def _job_outbox(self, conn: Connection, job: Mapping[str, Any], kind: str, payload: JSON,
                    revision: int, now: float) -> None:
        conn.execute(self._insert_ignore(s.async_job_outbox, {
            "id": str(uuid4()), "conversation_id": job["conversation_id"],
            "job_id": job["id"], "revision": revision, "event_kind": kind,
            "payload": payload, "claim_generation": 0, "attempts": 0, "retry_at": 0,
            "published_at": None, "created_at": now,
        }))

    def _stored_result(self, conn: Connection, content: str, conversation_id: str,
                       execution_key: str | None) -> JSON | None:
        """Authenticate SDK metadata against its producing execution and ready row."""
        result_id = reference_id(content)
        if result_id is None or execution_key is None:
            return None
        row = conn.execute(select(s.tool_results).where(s.tool_results.c.id == result_id,
            s.tool_results.c.conversation_id == conversation_id,
            s.tool_results.c.execution_key == execution_key,
            s.tool_results.c.state == "ready")).mappings().first()
        if row is None or content != envelope(dict(row)):
            return None
        return dict(row)

    def _result_size(self, conn: Connection, content: str, conversation_id: str,
                     execution_key: str | None) -> int:
        row = self._stored_result(conn, content, conversation_id, execution_key)
        return int(row["byte_size"]) if row is not None else len(content.encode())

    async def settle_job(self, job_id: str, owner: str, generation: int | None, *,
                         state: str, content: str = "", is_error: bool = False,
                         side_effects_certain: bool = True,
                         error_type: str | None = None,
                         transcript_message_id: int | None = None,
                         notify: bool = True,
                         expected_launch: int | None = None,
                         recovery_reason: str | None = None) -> JSON | None:
        """Commit exactly one terminal outcome, fenced by owner and claim generation.

        One operation replaces four separate settlement paths, so the stored state, the
        payload, the digest, the error flag, the revision, and the outbox event can never
        disagree. Returning ``None`` means the caller is no longer the current claimant
        and must not claim a successful local settlement.
        """
        if state not in TERMINAL_JOB_STATES and state != "uncertain":
            raise ValueError(f"Unsupported settlement state {state!r}")

        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().first()
            if job is None:
                return None
            if job["state"] in TERMINAL_JOB_STATES or job["state"] == "uncertain":
                # Idempotent replay: a duplicate or late completion returns the committed
                # outcome instead of overwriting it.
                return dict(job)
            if job["owner"] != owner or float(job["lease_until"] or 0) <= now:
                return None
            if generation is not None and int(job["claim_generation"] or 0) != generation:
                # A successor claimed the job after this attempt expired.
                return None
            if expected_launch is not None and int(job["launch_number"] or 0) != expected_launch:
                # A replacement launch owns the job now; the old attempt cannot win.
                return None
            result_bytes = self._result_size(conn, content, job["conversation_id"], job["execution_key"])
            revision = int(job["result_revision"]) + 1
            payload = {
                "job_id": job_id, "state": state, "is_error": bool(is_error),
                "result_revision": revision, "result_bytes": result_bytes,
                "side_effects_certain": side_effects_certain,
            }
            values: JSON = dict(
                state=state, result_revision=revision,
                side_effects_certain=side_effects_certain,
                finished_at=now, owner=None, lease_until=0,
                state_revision=s.async_jobs.c.state_revision + 1,
            )
            # The operational copy is authoritative: a failure carries its explanation
            # rather than discarding the payload and leaving only a state name.
            values.update(result=content, result_bytes=result_bytes,
                          result_digest=hashlib.sha256(content.encode()).hexdigest(),
                          is_error=bool(is_error))
            if error_type:
                values["error_type"] = error_type[:100]
            if transcript_message_id is not None:
                values["transcript_message_id"] = transcript_message_id
            if state in TERMINAL_JOB_STATES and job["cancel_requested_at"] is not None:
                values["cancel_reason"] = "completion_won" if state != "cancelled" else job["cancel_reason"]
            if state == "cancelled":
                existing = job["cancel_requested_at"]
                values["cancel_requested_at"] = existing if existing is not None else now
                values["cancel_confirmed_at"] = now
            conditions = [
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.owner == owner,
                s.async_jobs.c.claim_generation == job["claim_generation"],
                s.async_jobs.c.lease_until > now,
                s.async_jobs.c.state.in_(["running", "awaiting_external"]),
            ]
            if expected_launch is not None:
                conditions.append(s.async_jobs.c.launch_number == expected_launch)
            changed = conn.execute(update(s.async_jobs).where(*conditions).values(**values))
            if not changed.rowcount:
                return None
            event = {"completed": "job_completed", "failed": "job_failed",
                     "cancelled": "job_cancelled", "uncertain": "job_uncertain"}[state]
            self._job_outbox(conn, dict(job), event, payload, revision, now)
            if recovery_reason:
                self._event(conn, job["conversation_id"], "job.recovery_terminal", {
                    "job_id": job_id, "execution_key": job["execution_key"],
                    "launch_number": int(job["launch_number"] or 0),
                    "state": state, "reason": recovery_reason,
                }, job["run_id"])
            if notify:
                self._bump_job_work(conn, job, now)
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().one())
        return await self.call(operation)

    async def promote_to_background(self, job_id: str, owner: str, generation: int | None = None,
                                    *, reason: str, detach: bool = False) -> JSON | None:
        """Make a running foreground job background-visible at the handoff threshold.
        With ``detach`` it becomes a detached job: the run may finish without it, and
        ``background_reason`` keeps that it started in the foreground."""
        def operation(conn: Connection) -> JSON | None:
            job = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id).with_for_update()).mappings().first()
            if job is None:
                return None
            if job["state"] in TERMINAL_JOB_STATES or job["state"] == "uncertain":
                return dict(job)
            if job["owner"] != owner:
                return None
            if generation is not None and int(job["claim_generation"] or 0) != generation:
                return None
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id, s.async_jobs.c.owner == owner,
            ).values(background_visible=True, background_reason=reason[:48],
                     **({"requested_mode": "detached"} if detach else {}),
                     state_revision=s.async_jobs.c.state_revision + 1))
            # The journal and the job record must change together: a reader of either
            # must not see a foreground call that is secretly running in the background.
            conn.execute(update(s.tool_executions).where(
                s.tool_executions.c.conversation_id == job["conversation_id"],
                s.tool_executions.c.key == job["execution_key"],
            ).values(status="background"))
            promoted = dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().one())
            return self._job_snapshot(conn, promoted)
        return await self.call(operation)

    async def fail_job(self, job_id: str, owner: str, *, error_type: str,
                       side_effects_certain: bool = True,
                       generation: int | None = None) -> JSON | None:
        """A failure with unknown external effects is recorded as uncertain, not failed."""
        return await self.settle_job(
            job_id, owner, generation,
            state="failed" if side_effects_certain else "uncertain",
            content=f"Execution failed: {error_type}",
            is_error=True, side_effects_certain=side_effects_certain,
            error_type=error_type,
        )

    async def mark_job_uncertain(self, job_id: str, owner: str | None, error_type: str,
                                 expected_generation: int | None = None, *,
                                 expected_launch: int | None = None,
                                 recovery_reason: str | None = None) -> JSON | None:
        """Record an unknown outcome.

        ``owner=None`` is the reconciliation path: the caller does not own the job and
        must present the generation it examined, or it could overwrite a job that a new
        owner legitimately renewed after an earlier expiry scan.
        """
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id).with_for_update()).mappings().first()
            if job is None:
                return None
            if owner is not None and job["owner"] not in {None, owner}:
                return None
            if job["state"] in TERMINAL_JOB_STATES or job["state"] == "uncertain":
                return dict(job)
            if owner is None:
                # Only an *expired* claim may be swept, and only the exact one examined.
                if expected_generation is not None and \
                        int(job["claim_generation"] or 0) != expected_generation:
                    return None
                if float(job["lease_until"] or 0) > now:
                    return None
            conditions = [
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.claim_generation == job["claim_generation"],
                s.async_jobs.c.lease_until <= now if owner is None else s.async_jobs.c.owner == owner,
                s.async_jobs.c.state.notin_(list(TERMINAL_JOB_STATES) + ["uncertain"]),
            ]
            if expected_launch is not None:
                conditions.append(s.async_jobs.c.launch_number == expected_launch)
            changed = conn.execute(update(s.async_jobs).where(*conditions).values(
                state="uncertain", error_type=error_type[:100], side_effects_certain=False,
                finished_at=now, owner=None, lease_until=0,
                state_revision=s.async_jobs.c.state_revision + 1,
            ))
            if not changed.rowcount:
                return None
            self._job_outbox(conn, dict(job), "job_uncertain",
                             {"job_id": job_id, "error_type": error_type[:100]}, 0, now)
            if recovery_reason:
                self._event(conn, job["conversation_id"], "job.recovery_terminal", {
                    "job_id": job_id, "execution_key": job["execution_key"],
                    "launch_number": int(job["launch_number"] or 0),
                    "state": "uncertain", "reason": recovery_reason,
                }, job["run_id"])
            self._bump_job_work(conn, job, now)
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().one())
        return await self.call(operation)

    async def request_job_cancel(self, job_id: str, reason: str | None) -> JSON:
        """Durable cancellation request; also revokes dispatch for a queued job."""
        def operation(conn: Connection) -> JSON:
            if self.scope_bound:
                cid = conn.scalar(select(s.async_jobs.c.conversation_id).where(s.async_jobs.c.id == job_id))
                if cid is not None:
                    isolation.require(self, conn, cid)
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(s.async_jobs.c.id == job_id).with_for_update()).mappings().one()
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
                self._job_outbox(conn, dict(job), "job_cancelled", payload, 0, now)
                self._bump_job_work(conn, job, now)
            else:
                conn.execute(update(s.async_jobs).where(
                    s.async_jobs.c.id == job_id,
                ).values(cancel_requested_at=now,
                         cancel_reason=(reason or "requested")[:200],
                         state_revision=s.async_jobs.c.state_revision + 1))
            updated = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().one()
            return {**updated, "db_now": now}
        return await self.call(operation)

    async def confirm_job_cancelled(self, job_id: str, owner: str, *, certain: bool,
                                    generation: int | None = None) -> JSON | None:
        """Confirm termination only when the backend established it."""
        return await self.settle_job(
            job_id, owner, generation,
            state="cancelled" if certain else "uncertain",
            content="Execution was cancelled." if certain
            else "Execution was interrupted; the external outcome is unknown.",
            is_error=True, side_effects_certain=certain,
            error_type=None if certain else "CancelUnconfirmed",
        )

    async def resolve_uncertain_job(self, conversation_id: str, job_id: str, *,
                                    result: str, is_error: bool) -> JSON | None:
        """Host-supplied authoritative outcome for work whose effects were unknown."""
        def operation(conn: Connection) -> JSON | None:
            if self.scope_bound:
                isolation.require(self, conn, conversation_id)
            now = self._now(conn)
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.conversation_id == conversation_id,
            ).with_for_update()).mappings().first()
            if job is None or job["state"] != "uncertain":
                return None
            revision = int(job["result_revision"]) + 1
            state = "failed" if is_error else "completed"
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id, s.async_jobs.c.state == "uncertain",
            ).values(state=state, result=result, result_bytes=self._result_size(conn, result, conversation_id, job["execution_key"]),
                     result_revision=revision, is_error=bool(is_error),
                     result_digest=hashlib.sha256(result.encode()).hexdigest(),
                     side_effects_certain=True, finished_at=now,
                     state_revision=s.async_jobs.c.state_revision + 1))
            self._job_outbox(conn, dict(job), "job_reconciled",
                             {"job_id": job_id, "state": state}, revision, now)
            self._bump_job_work(conn, job, now)
            return dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id).with_for_update()).mappings().one())
        return await self.call(operation)

    async def get_job(self, conversation_id: str, job_id: str) -> JSON | None:
        def operation(conn: Connection) -> JSON | None:
            if self.scope_bound:
                isolation.require(self, conn, conversation_id)
            row = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.conversation_id == conversation_id,
            )).mappings().first()
            if row is None:
                return None
            return self._job_snapshot(conn, dict(row))
        return await self.call(operation, write=False)

    async def get_job_by_execution_key(self, conversation_id: str, execution_key: str) -> JSON | None:
        def operation(conn: Connection) -> JSON | None:
            if self.scope_bound:
                isolation.require(self, conn, conversation_id)
            row = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.execution_key == execution_key,
            )).mappings().first()
            if row is None:
                return None
            return self._job_snapshot(conn, dict(row))
        return await self.call(operation, write=False)

    async def running_job_counts(self, conversation_id: str) -> JSON:
        """Live counts for one conversation.

        Deliberately no database-wide running count: capacity is per conversation, and a
        global count would tempt a caller to reintroduce a cross-owner refusal.
        """
        def operation(conn: Connection) -> JSON:
            conversation_running = conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.state.in_(["running", "awaiting_external"]),
                or_(s.async_jobs.c.owner.is_not(None), s.async_jobs.c.lease_until > 0))) or 0
            queued = conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.state == "queued")) or 0
            return {"conversation_running": int(conversation_running),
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
            if rows:
                now = self._now(conn)
                for row in rows:
                    row["db_now"] = now
            return rows, next_cursor
        return await self.call(operation, write=False)

    async def open_jobs(self, conversation_id: str, *, limit: int) -> tuple[list[JSON], int]:
        """Background jobs the model still has business with (unfinished, or finished
        but never read), unfinished first, with the total before ``limit``."""
        def operation(conn: Connection) -> tuple[list[JSON], int]:
            open_job = and_(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.background_visible.is_(True),
                s.async_jobs.c.archived_at.is_(None),
                or_(s.async_jobs.c.state.notin_(list(TERMINAL_JOB_STATES)),
                    s.async_jobs.c.retrieved_at.is_(None)))
            total = conn.scalar(select(func.count()).select_from(s.async_jobs).where(open_job)) or 0
            rows = conn.execute(select(s.async_jobs).where(open_job).order_by(
                s.async_jobs.c.state.in_(list(TERMINAL_JOB_STATES)),
                s.async_jobs.c.created_at, s.async_jobs.c.id).limit(limit)).mappings()
            return [dict(r) for r in rows], int(total)
        return await self.call(operation, write=False)

    async def unfinished_run_jobs(self, conversation_id: str, run_id: str) -> list[JSON]:
        """Executions of one run that are still queued or executing (not merely unread).
        Detached calls are not the run's: cancelling the run leaves them running."""
        def operation(conn: Connection) -> list[JSON]:
            return [dict(r) for r in conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.run_id == run_id,
                s.async_jobs.c.requested_mode != "detached",
                s.async_jobs.c.state.in_(["queued", "running", "awaiting_external"]),
            ).order_by(s.async_jobs.c.created_at)).mappings()]
        return await self.call(operation, write=False)

    async def append_synthetic_delivery(self, lease: Lease, conversation_id: str, *,
                                         run_id: str, batch: list[JSON]) -> list[Message]:
        from .delivery import synthetic_messages
        from .execution import job_delivery_key
        def operation(conn: Connection) -> list[Message]:
            self._assert_scope(conn, lease, conversation_id)
            fresh = []
            for job in batch:
                seen = conn.scalar(select(s.async_job_deliveries.c.id).where(
                    s.async_job_deliveries.c.job_id == job["id"],
                    s.async_job_deliveries.c.conversation_id == conversation_id,
                    s.async_job_deliveries.c.result_revision == job["result_revision"],
                    s.async_job_deliveries.c.kind == "synthetic",
                    s.async_job_deliveries.c.message_id.is_not(None)))
                if not seen:
                    fresh.append(job)
            if not fresh:
                return []
            pending = conn.scalar(select(s.tool_executions.c.key).where(
                s.tool_executions.c.conversation_id == conversation_id,
                s.tool_executions.c.status != "completed").limit(1))
            if pending:
                raise ProtocolError("Synthetic delivery cannot interrupt unanswered model tool calls")
            messages = []
            for preview in synthetic_messages(conversation_id, fresh):
                messages.append(self._append(conn, conversation_id, role=preview.role,
                    content=preview.content, tool_calls=preview.tool_calls,
                    tool_call_id=preview.tool_call_id, name=preview.name, raw=preview.raw, run_id=run_id))
            now = self._now(conn)
            for job, message in zip(fresh, messages[1:], strict=True):
                size = len(str(job["result"] or ""))
                revision = int(job["result_revision"])
                follower = job["conversation_id"] != conversation_id
                key = job_delivery_key(job["id"], revision, "synthetic", 0, size)
                if follower:
                    # A fork's copy: its own record, and the job's permanent copy stays
                    # the one in the conversation that made the call.
                    key = hashlib.sha256(f"{key}:{conversation_id}".encode()).hexdigest()[:64]
                conn.execute(insert(s.async_job_deliveries).values(
                    id=str(uuid4()), conversation_id=conversation_id, job_id=job["id"],
                    result_revision=revision, kind="synthetic", start_char=0, end_char=size,
                    delivery_key=key, message_id=message.id, materialized_at=now, retrieved_at=None,
                    model_request_message_id=None))
                if follower:
                    conn.execute(update(s.async_job_deliveries).where(
                        s.async_job_deliveries.c.job_id == job["id"],
                        s.async_job_deliveries.c.delivery_key == _follow_key(conversation_id, revision),
                    ).values(message_id=message.id, materialized_at=now))
                    continue
                conn.execute(update(s.tool_results).where(s.tool_results.c.job_id == job["id"],
                    s.tool_results.c.message_id.is_(None)).values(message_id=message.id))
                conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job["id"]).values(
                    transcript_message_id=message.id, archive_revision=job["result_revision"]))
            return messages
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

    def _acknowledge_range(self, conn: Connection, conversation_id: str, job_id: str, *,
                           start_char: int, end_char: int, model_message_id: int | None,
                           kind: str = "host", request_id: str | None = None,
                           expected_revision: int | None = None) -> JSON | None:
        now = self._now(conn)
        if self.scope_bound:
            isolation.require(self, conn, conversation_id)
        job = conn.execute(select(s.async_jobs).where(
            s.async_jobs.c.id == job_id,
            s.async_jobs.c.conversation_id == conversation_id,
        )).mappings().first()
        if job is None:
            # The record was purged after complete retrieval. A later prompt can still
            # carry the rendered span of that result, so re-acknowledging it is a no-op
            # rather than an error. Purge only ever happens after full acknowledgement.
            return None
        revision = int(job["result_revision"])
        if expected_revision is not None and revision != expected_revision:
            return dict(job)
        total = len(str(job["result"] or ""))
        # Bound the range to the immutable revision length. An offset past the end
        # must not be able to manufacture complete coverage.
        if start_char < 0 or end_char > total or start_char > end_char:
            raise ProtocolError(
                f"Delivery range [{start_char},{end_char}) is outside the "
                f"{total}-character result")
        if model_message_id is not None:
            exists = self._row_at(conn, conversation_id, model_message_id)
            if exists is None:
                raise ProtocolError("Acknowledged response does not belong to this conversation")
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
                request_id=request_id,
            ))
        conn.execute(update(s.async_job_deliveries).where(
            s.async_job_deliveries.c.job_id == job_id,
            s.async_job_deliveries.c.delivery_key == key,
        ).values(retrieved_at=now, model_request_message_id=model_message_id,
                 request_id=request_id))
        # Coverage must be a contiguous union for THIS revision. Notices carry
        # [-1,-1) and never constitute a payload read, so they are excluded here; an
        # old revision's ranges say nothing about the current payload.
        rows = conn.execute(select(
            s.async_job_deliveries.c.start_char, s.async_job_deliveries.c.end_char,
        ).where(
            s.async_job_deliveries.c.job_id == job_id,
            s.async_job_deliveries.c.result_revision == revision,
            s.async_job_deliveries.c.retrieved_at.is_not(None),
        ).order_by(s.async_job_deliveries.c.start_char)).all()
        covered = 0
        for start, end in rows:
            if int(start) > covered:
                break
            covered = max(covered, int(end))
        # Delivery ranges are *character* offsets, so coverage must be compared with
        # the character length, not with UTF-8 bytes. Mixing them silently left any
        # result containing multi-byte characters permanently "unretrieved".
        complete = total == 0 or covered >= total
        if complete and job["state"] in TERMINAL_JOB_STATES:
            conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job_id).values(
                retrieved_at=now, retrieved_revision=revision))
        if complete and job["state"] in TERMINAL_JOB_STATES:
            state = conn.execute(select(s.run_async_state).where(
                s.run_async_state.c.run_id == job["run_id"])).mappings().first()
            if state:
                conn.execute(update(s.run_async_state).where(
                    s.run_async_state.c.run_id == job["run_id"]).values(
                    required_jobs=[j for j in state["required_jobs"] if j != job_id]))
        return dict(conn.execute(select(s.async_jobs).where(
            s.async_jobs.c.id == job_id)).mappings().one())

    async def acknowledge_retrieval(self, conversation_id: str, job_id: str, *,
                                    start_char: int, end_char: int,
                                    model_message_id: int | None,
                                    kind: str = "host", request_id: str | None = None) -> JSON | None:
        # Explicit host-consumer API. Model consumption uses record_completion atomically.
        return await self.call(lambda conn: self._acknowledge_range(
            conn, conversation_id, job_id, start_char=start_char, end_char=end_char,
            model_message_id=model_message_id, kind=kind, request_id=request_id))

    async def set_transcript_pointer(self, job_id: str, message_id: int) -> None:
        """Anchor a job's payload to the permanent transcript message that carries it."""
        def operation(conn: Connection) -> None:
            conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job_id).values(
                transcript_message_id=message_id))
        await self.call(operation)

    async def anchor_job_archive(self, job_id: str, message_id: int) -> None:
        """Point a terminal job at the message that permanently carries its result.

        Only the current revision is anchored, and an existing anchor is never replaced:
        the first committed copy is the one delivery spans and purge eligibility use.
        """
        def operation(conn: Connection) -> None:
            conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.transcript_message_id.is_(None),
                s.async_jobs.c.state.in_(list(TERMINAL_JOB_STATES)),
            ).values(transcript_message_id=message_id,
                     archive_revision=s.async_jobs.c.result_revision))
        await self.call(operation)

    async def backfill_job_archive_anchors(self) -> int:
        """Anchor foreground results whose job row missed its transcript pointer.

        A foreground tool reply *is* the permanent copy of its result, so a terminal job
        that is not background-visible can be anchored directly to that message. Without
        this, such a job is never archive-eligible and would consume the retained-record
        bound forever. Background-visible jobs are anchored by delivery materialization.
        """
        def operation(conn: Connection) -> int:
            tool = s.tool_executions.alias("anchor_tool")
            pointer = select(tool.c.result_message_id).where(
                tool.c.conversation_id == s.async_jobs.c.conversation_id,
                tool.c.key == s.async_jobs.c.execution_key,
            ).scalar_subquery()
            conditions = (
                isolation.clause(self, column=s.async_jobs.c.conversation_id),
                s.async_jobs.c.archived_at.is_(None),
                s.async_jobs.c.state.in_(list(TERMINAL_JOB_STATES)),
                s.async_jobs.c.background_visible.is_(False),
                s.async_jobs.c.transcript_message_id.is_(None),
                pointer.is_not(None),
            )
            cids = sorted(set(conn.scalars(select(s.async_jobs.c.conversation_id).where(*conditions))))
            for cid in cids:
                isolation.require(self, conn, cid)
            candidates = int(conn.scalar(
                select(func.count()).select_from(s.async_jobs).where(*conditions)) or 0)
            if not candidates:
                return 0
            conn.execute(update(s.async_jobs).where(*conditions).values(
                transcript_message_id=pointer,
                archive_revision=s.async_jobs.c.result_revision))
            return candidates
        return await self.call(operation)

    async def archive_jobs(self, conversation_id: str, job_ids: list[str],
                           *, batch_size: int = 100) -> JSON:
        def operation(conn: Connection) -> JSON:
            isolation.require(self, conn, conversation_id)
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
                reason = self._archive_blocker(dict(job)) or (
                    "followers_pending" if self._followers_pending(conn, job_id) else None)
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
            isolation.require(self, conn, conversation_id)
            now = self._now(conn)
            cutoff = now - older_than_seconds
            rows = [dict(r) for r in conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.archived_at.is_(None),
                s.async_jobs.c.state.in_(list(TERMINAL_JOB_STATES)),
                s.async_jobs.c.retrieved_at.is_not(None),
                s.async_jobs.c.retrieved_at <= cutoff,
                s.async_jobs.c.transcript_message_id.is_not(None),
                s.async_jobs.c.archive_revision == s.async_jobs.c.result_revision,
            ).order_by(s.async_jobs.c.retrieved_at).limit(batch_size)).mappings()]
            archived: list[str] = []
            for job in rows:
                if self._archive_blocker(dict(job)) or self._followers_pending(conn, job["id"]):
                    continue
                conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job["id"]).values(
                    archived_at=now))
                archived.append(job["id"])
            return {"archived": archived, "count": len(archived)}
        return await self.call(operation)

    @staticmethod
    def _archive_blocker(job: Mapping[str, Any]) -> str | None:
        if job["archived_at"] is not None:
            return "already_archived"
        if job["state"] not in TERMINAL_JOB_STATES:
            return f"state_{job['state']}"
        if job["retrieved_at"] is None:
            return "not_retrieved"
        if int(job["retrieved_revision"] or 0) != int(job["result_revision"]):
            return "stale_retrieval"
        if not job["transcript_message_id"] or int(job["archive_revision"] or 0) != int(job["result_revision"]):
            return "no_permanent_copy"

        return None

    async def pending_work(self, conversation_id: str) -> JSON | None:
        row = await self.call(lambda c: c.execute(select(s.conversation_work).where(
            s.conversation_work.c.conversation_id == conversation_id)).mappings().first(), write=False)
        return dict(row) if row else None

    async def list_recovery_work(self, *, agent_id: str | None = None, limit: int = 50,
                                 after: tuple[float, str, str] | None = None,
                                 ) -> tuple[list[JSON], bool]:
        """Advisory, deterministically paged recovery work across run, wake and tool sources.

        Scope, agent and due-time filters run in SQL before the per-source limit. The
        caller merges the bounded per-source pages by the stable total order
        ``(eligible_at, kind, unique_id)``; the result says whether more rows exist.
        """
        limit = max(1, min(int(limit), 500))

        def operation(conn: Connection) -> tuple[list[JSON], bool]:
            now = self._now(conn)
            if self.sqlite:
                def agent_filter():
                    return func.json_extract(s.conversations.c.context,
                                             "$.identity.agent_id") == agent_id
            else:
                def agent_filter():
                    return s.conversations.c.context.op("->")("identity").op("->>")(
                        "agent_id") == agent_id

            def after_clause(eligible, kind: str, unique):
                if after is None:
                    return None
                t, k, uid = after
                if kind > k:
                    return eligible >= t
                if kind == k:
                    return or_(eligible > t, and_(eligible == t, unique > uid))
                return eligible > t

            rows: list[JSON] = []

            no_runner = ~select(s.leases.c.resource).where(
                s.leases.c.resource == "run:" + s.conversations.c.id,
                s.leases.c.expires_at > now).exists()
            run_eligible = func.coalesce(s.runs.c.updated_at, s.runs.c.created_at)
            run_query = select(
                s.runs.c.id.label("run_id"), s.runs.c.conversation_id,
                s.runs.c.status, s.runs.c.cancel_requested_at,
                s.conversations.c.partition, s.conversations.c.context,
                run_eligible.label("eligible_at"),
            ).select_from(s.conversations.join(
                s.runs, s.runs.c.id == s.conversations.c.active_run_id)).where(
                s.conversations.c.status != "deleting",
                isolation.clause(self, column=s.conversations.c.id),
                or_(s.runs.c.status == "queued",
                    and_(s.runs.c.status.in_(["running", "interrupted"]), no_runner),
                    and_(s.runs.c.cancel_requested_at.is_not(None), no_runner)),
            )
            if agent_id is not None:
                run_query = run_query.where(agent_filter())
            cursor = after_clause(run_eligible, "run", s.runs.c.id)
            if cursor is not None:
                run_query = run_query.where(cursor)
            for row in conn.execute(run_query.order_by(
                    run_eligible, s.runs.c.id).limit(limit + 1)).mappings():
                if row["cancel_requested_at"] is not None:
                    reason = "cancel_pending"
                elif row["status"] == "queued":
                    reason = "queued"
                elif row["status"] == "interrupted":
                    reason = "interrupted"
                else:
                    reason = "runner_lost"
                rows.append({
                    "kind": "run", "eligible_at": float(row["eligible_at"]),
                    "unique_id": row["run_id"], "conversation_id": row["conversation_id"],
                    "partition": row["partition"],
                    "agent_id": ((row["context"] or {}).get("identity") or {}).get("agent_id"),
                    "run_id": row["run_id"], "reason": reason, "source": "run",
                    "signal_seq": None,
                })

            oldest = select(func.min(s.signals.c.received_at)).where(
                s.signals.c.conversation_id == s.conversations.c.id,
                s.signals.c.status == "pending").correlate(s.conversations).scalar_subquery()
            signal_query = select(
                s.conversations.c.id, s.conversations.c.partition,
                s.conversations.c.context, oldest.label("eligible_at"),
            ).where(
                isolation.clause(self, column=s.conversations.c.id),
                s.conversations.c.status != "deleting",
                s.conversations.c.active_run_id.is_(None),
                oldest.is_not(None),
            )
            if agent_id is not None:
                signal_query = signal_query.where(agent_filter())
            cursor = after_clause(oldest, "run", s.conversations.c.id)
            if cursor is not None:
                signal_query = signal_query.where(cursor)
            for row in conn.execute(signal_query.order_by(
                    oldest, s.conversations.c.id).limit(limit + 1)).mappings():
                rows.append({
                    "kind": "run", "eligible_at": float(row["eligible_at"]),
                    "unique_id": row["id"], "conversation_id": row["id"],
                    "partition": row["partition"],
                    "agent_id": ((row["context"] or {}).get("identity") or {}).get("agent_id"),
                    "run_id": None, "reason": "signals_pending", "source": "signal",
                    "signal_seq": None,
                })

            work_eligible = func.coalesce(s.conversation_work.c.retry_at,
                                          s.conversation_work.c.updated_at)
            work_query = select(
                s.conversation_work.c.conversation_id,
                s.conversation_work.c.pending_revision,
                s.conversation_work.c.eligible_run_id,
                s.conversation_work.c.retry_at,
                s.conversations.c.partition, s.conversations.c.context,
                work_eligible.label("eligible_at"),
            ).select_from(s.conversation_work.join(
                s.conversations, s.conversations.c.id == s.conversation_work.c.conversation_id,
            )).where(
                s.conversation_work.c.pending_revision > s.conversation_work.c.handled_revision,
                s.conversation_work.c.retry_at <= now,
                isolation.clause(self, column=s.conversation_work.c.conversation_id),
                s.conversations.c.status != "deleting",
            )
            if agent_id is not None:
                work_query = work_query.where(agent_filter())
            cursor = after_clause(work_eligible, "wake",
                                  s.conversation_work.c.conversation_id)
            if cursor is not None:
                work_query = work_query.where(cursor)
            for row in conn.execute(work_query.order_by(
                    work_eligible, s.conversation_work.c.conversation_id
            ).limit(limit + 1)).mappings():
                rows.append({
                    "kind": "wake", "eligible_at": float(row["eligible_at"]),
                    "unique_id": row["conversation_id"],
                    "conversation_id": row["conversation_id"],
                    "partition": row["partition"],
                    "agent_id": ((row["context"] or {}).get("identity") or {}).get("agent_id"),
                    "revision": int(row["pending_revision"]),
                    "eligible_run_id": row["eligible_run_id"],
                })

            live_run = ~select(s.leases.c.resource).where(
                s.leases.c.resource == "run:" + s.async_jobs.c.conversation_id,
                s.leases.c.expires_at > now).exists()
            tool_eligible = func.coalesce(s.async_jobs.c.recovery_due_at,
                                          s.async_jobs.c.created_at)
            tool_query = select(
                s.async_jobs.c.id, s.async_jobs.c.conversation_id,
                s.async_jobs.c.claim_generation, s.async_jobs.c.launch_number,
                s.async_jobs.c.state_revision, s.async_jobs.c.state,
                s.conversations.c.partition, s.conversations.c.context,
                tool_eligible.label("eligible_at"),
            ).select_from(s.async_jobs.join(
                s.conversations,
                s.conversations.c.id == s.async_jobs.c.conversation_id,
            )).where(
                isolation.clause(self, column=s.async_jobs.c.conversation_id),
                s.conversations.c.status != "deleting",
                s.async_jobs.c.archived_at.is_(None),
                or_(
                    and_(s.async_jobs.c.state == "queued",
                         live_run,
                         or_(s.async_jobs.c.recovery_due_at.is_(None),
                             s.async_jobs.c.recovery_due_at <= now)),
                    and_(s.async_jobs.c.state.in_(["running", "awaiting_external"]),
                         s.async_jobs.c.lease_until <= now,
                         or_(s.async_jobs.c.recovery_due_at.is_(None),
                             s.async_jobs.c.recovery_due_at <= now)),
                ),
            )
            if agent_id is not None:
                tool_query = tool_query.where(agent_filter())
            cursor = after_clause(tool_eligible, "tool", s.async_jobs.c.id)
            if cursor is not None:
                tool_query = tool_query.where(cursor)
            for row in conn.execute(tool_query.order_by(
                    tool_eligible, s.async_jobs.c.id).limit(limit + 1)).mappings():
                rows.append({
                    "kind": "tool", "eligible_at": float(row["eligible_at"]),
                    "unique_id": row["id"], "conversation_id": row["conversation_id"],
                    "partition": row["partition"],
                    "agent_id": ((row["context"] or {}).get("identity") or {}).get("agent_id"),
                    "job_id": row["id"], "claim_generation": int(row["claim_generation"] or 0),
                    "launch_number": int(row["launch_number"] or 0),
                    "state_revision": int(row["state_revision"] or 0),
                    "state": row["state"],
                })

            rows.sort(key=lambda item: (item["eligible_at"], item["kind"], item["unique_id"]))
            return rows[:limit], len(rows) > limit
        return await self.call(operation, write=False)

    async def pending_work_conversations(self, limit: int = 50, *, gate_only: bool = False) -> list[JSON]:
        now_expr = ((func.julianday("now") - 2440587.5) * 86400
                    if self.sqlite else func.extract("epoch", func.clock_timestamp()))
        query = select(s.conversation_work).where(
            isolation.clause(self, column=s.conversation_work.c.conversation_id),
            s.conversation_work.c.pending_revision > s.conversation_work.c.handled_revision,
            s.conversation_work.c.retry_at <= now_expr)
        if gate_only:
            query = query.join(s.conversations,
                s.conversations.c.id == s.conversation_work.c.conversation_id).join(
                s.run_async_state, s.run_async_state.c.run_id == s.conversations.c.active_run_id
            ).where(s.run_async_state.c.waiting_reason.in_(
                ["awaiting_generation_gate", "awaiting_usage_limit"]))
        return await self.call(lambda conn: [dict(row) for row in conn.execute(
            query.order_by(s.conversation_work.c.updated_at).limit(limit)).mappings()], write=False)

    async def claim_work(self, conversation_id: str, *, generation_window: float,
                         revision: int) -> JSON | None:
        """Take the wakeup for exactly one revision, returning a fencing token.

        The token matters: without it an expired scheduler could acknowledge or defer a
        successor's claim, which silently discards a newer completion.
        """
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            row = conn.execute(select(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id)).mappings().first()
            if row is None or int(row["pending_revision"]) <= int(row["handled_revision"]):
                return None
            if int(row["pending_revision"]) < revision:
                return None
            result = conn.execute(update(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id,
                s.conversation_work.c.claim_until <= now,
                s.conversation_work.c.retry_at <= now,
                s.conversation_work.c.pending_revision > s.conversation_work.c.handled_revision,
                s.conversation_work.c.pending_revision >= revision,
            ).values(claim_generation=s.conversation_work.c.claim_generation + 1,
                     claim_until=now + generation_window,
                     attempts=s.conversation_work.c.attempts + 1))
            if not result.rowcount:
                return None
            current = conn.execute(select(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id,
            )).mappings().one()
            return {"conversation_id": conversation_id,
                    "generation": int(current["claim_generation"]),
                    "revision": int(current["pending_revision"]),
                    "eligible_run_id": current["eligible_run_id"]}
        return await self.call(operation)

    async def renew_work_claim(self, conversation_id: str, generation: int,
                               window: float) -> bool:
        """Extend the caller's live wake claim while a model call is in progress."""
        def operation(conn: Connection) -> bool:
            now = self._now(conn)
            result = conn.execute(update(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id,
                s.conversation_work.c.claim_generation == generation,
                s.conversation_work.c.claim_until > now,
                s.conversation_work.c.pending_revision > s.conversation_work.c.handled_revision,
            ).values(claim_until=now + window, updated_at=now))
            return bool(result.rowcount)
        return await self.call(operation)

    async def ack_work(self, conversation_id: str, revision: int,
                       generation: int | None = None) -> None:
        """Mark handled, but only while this claimant is still the current one."""
        def operation(conn: Connection) -> None:
            conditions = [s.conversation_work.c.conversation_id == conversation_id,
                          s.conversation_work.c.handled_revision < revision]
            if generation is not None:
                conditions.extend([s.conversation_work.c.claim_generation == generation,
                                   s.conversation_work.c.claim_until > self._now(conn)])
            conn.execute(update(s.conversation_work).where(*conditions).values(
                handled_revision=revision, claim_until=0, attempts=0))
        await self.call(operation)

    async def claim_work_exact(self, conversation_id: str, *, revision: int,
                               eligible_run_id: str | None,
                               generation_window: float) -> JSON:
        """Claim one exact wake revision and expected target in one transaction.

        Unlike the coalescing SDK claim, a superseded revision or a changed target is
        reported as stale; a busy lease or pending backoff is reported distinctly so the
        host can retry without acknowledging unhandled work.
        """
        def operation(conn: Connection) -> JSON:
            now = self._now(conn)
            row = conn.execute(select(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id,
            ).with_for_update()).mappings().first()
            if row is None:
                return {"outcome": "stale", "reason": "missing"}
            if int(row["handled_revision"] or 0) >= revision:
                return {"outcome": "stale", "reason": "handled"}
            if int(row["pending_revision"] or 0) != revision:
                return {"outcome": "stale", "reason": "superseded"}
            if row["pending_revision"] <= row["handled_revision"]:
                return {"outcome": "stale", "reason": "handled"}
            if row["eligible_run_id"] != eligible_run_id:
                return {"outcome": "stale", "reason": "target_changed"}
            if float(row["claim_until"] or 0) > now:
                return {"outcome": "busy", "reason": "claimed"}
            if float(row["retry_at"] or 0) > now:
                return {"outcome": "deferred", "reason": "backoff",
                        "retry_at": float(row["retry_at"])}
            result = conn.execute(update(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id,
                s.conversation_work.c.pending_revision == revision,
                s.conversation_work.c.handled_revision < revision,
                s.conversation_work.c.eligible_run_id == eligible_run_id
                    if eligible_run_id is not None else
                    s.conversation_work.c.eligible_run_id.is_(None),
                s.conversation_work.c.claim_until <= now,
                s.conversation_work.c.retry_at <= now,
            ).values(
                claim_generation=s.conversation_work.c.claim_generation + 1,
                claim_until=now + generation_window,
                attempts=s.conversation_work.c.attempts + 1,
                updated_at=now,
            ))
            if not result.rowcount:
                return {"outcome": "busy", "reason": "contended"}
            current = conn.execute(select(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id,
            )).mappings().one()
            return {"outcome": "claimed", "conversation_id": conversation_id,
                    "generation": int(current["claim_generation"]), "revision": revision,
                    "eligible_run_id": current["eligible_run_id"]}
        return await self.call(operation)

    async def defer_work(self, conversation_id: str, *, retry_in: float,
                         generation: int | None = None, revision: int | None = None) -> None:
        """Back off and release the claim.

        Two separate effects, deliberately not one conditional update:

        * Releasing the claim (`claim_until = 0`) is always safe — it can only make work
          eligible sooner — so it must never be skipped. Bundling it into the same
          predicate meant that when a newer revision arrived the whole update was a
          no-op and the row stayed claimed for the full lease, which is indistinguishable
          from a lost wakeup and stalled the run for up to a minute.
        * Installing a delay is *not* safe for a stale claimer: it would push a
          successor's work into the future. So the delay is guarded by the claim
          generation and the exact revision it examined.
        """
        def operation(conn: Connection) -> None:
            now = self._now(conn)
            # Release only the caller's own claim generation. Releasing unconditionally
            # let a stale worker clear a successor's live claim, which looked exactly
            # like a lost wakeup for the rest of the lease window.
            release = [s.conversation_work.c.conversation_id == conversation_id]
            if generation is not None:
                release.append(s.conversation_work.c.claim_generation == generation)
            conn.execute(update(s.conversation_work).where(*release).values(
                claim_until=0, updated_at=now))
            conditions = [s.conversation_work.c.conversation_id == conversation_id]
            if generation is not None:
                conditions.append(s.conversation_work.c.claim_generation == generation)
            if revision is not None:
                conditions.append(s.conversation_work.c.pending_revision == revision)
            conn.execute(update(s.conversation_work).where(*conditions).values(
                retry_at=now + retry_in))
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
            ).values(retry_at=0, updated_at=now,
                     pending_revision=max(int(row["pending_revision"]), int(row["handled_revision"]) + 1)))
            return max(int(row["pending_revision"]), int(row["handled_revision"]) + 1)
        return await self.call(operation)

    async def defer_generation(self, lease: Lease, conversation_id: str, run_id: str,
                               *, attempt: int, retry_in: float, event_data: JSON,
                               reason: str) -> list[Event]:
        """Commit gate state and its wakeup together, so a crash cannot strand a pause."""
        def operation(conn: Connection) -> list[Event]:
            self._assert_scope(conn, lease, conversation_id)
            run = conn.execute(select(s.runs).where(s.runs.c.id == run_id,
                s.runs.c.conversation_id == conversation_id).with_for_update()).mappings().one()
            check_transition(run["status"], "paused")
            now = self._now(conn)
            conn.execute(self._insert_ignore(s.run_async_state, {
                "run_id": run_id, "gate_attempts": 0, "required_jobs": [],
                "created_at": now, "updated_at": now}))
            conn.execute(update(s.run_async_state).where(s.run_async_state.c.run_id == run_id)
                .values(waiting_reason=reason, gate_attempts=attempt, updated_at=now))
            self._discard_model_request(conn, event_data["generation_id"])
            conn.execute(update(s.runs).where(s.runs.c.id == run_id)
                .values(status="paused", reason=reason, updated_at=now))
            conn.execute(update(s.conversations).where(s.conversations.c.id == conversation_id)
                .values(status="paused"))
            self._bump_work(conn, conversation_id, run_id=run_id, now=now)
            conn.execute(update(s.conversation_work).where(
                s.conversation_work.c.conversation_id == conversation_id)
                .values(retry_at=now + retry_in))
            return self._emit_specs(conn, conversation_id, run_id, [
                EventSpec("model.generation.deferred", event_data),
                EventSpec("agent.run.paused", {"reason": reason})])
        return await self.call(operation)

    async def usage_limited_conversations(self) -> list[str]:
        """Conversations whose run is waiting for a model plan's usage limit."""
        query = select(s.conversations.c.id).join(
            s.runs, s.runs.c.id == s.conversations.c.active_run_id).where(
            isolation.clause(self), s.conversations.c.status != "deleting",
            s.runs.c.status == "paused", s.runs.c.reason == "awaiting_usage_limit",
        ).order_by(s.runs.c.updated_at)
        return await self.call(lambda conn: list(conn.scalars(query)), write=False)

    async def reset_gate_attempts(self, run_id: str) -> None:
        await self.call(lambda conn: conn.execute(update(s.run_async_state).where(
            s.run_async_state.c.run_id == run_id).values(gate_attempts=0)))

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

    async def conversations_with_eligible_jobs(self, *, older_than_seconds: float,
                                              cursor: tuple[float, str] | None = None,
                                              limit: int = 100) -> tuple[list[str],
                                                                          tuple[float, str] | None]:
        """Conversations holding archive-eligible records, with an advancing cursor.

        Selecting "the first N conversations" on every sweep made a permanently
        unread/blocked prefix starve every other conversation's eligible records, so the
        cursor advances by the youngest eligible timestamp examined.
        """
        def operation(conn: Connection) -> tuple[list[str], tuple[float, str] | None]:
            now = self._now(conn)
            cutoff = now - older_than_seconds
            query = select(s.async_jobs.c.conversation_id,
                           func.min(s.async_jobs.c.retrieved_at).label("seen_at")).where(
                isolation.clause(self, column=s.async_jobs.c.conversation_id),
                s.async_jobs.c.archived_at.is_(None),
                s.async_jobs.c.state.in_(list(TERMINAL_JOB_STATES)),
                s.async_jobs.c.retrieved_at.is_not(None),
                s.async_jobs.c.retrieved_at <= cutoff,
            )
            if cursor is not None:
                seen, identifier = cursor
                query = query.having(or_(
                    func.min(s.async_jobs.c.retrieved_at) > seen,
                    and_(func.min(s.async_jobs.c.retrieved_at) == seen,
                         s.async_jobs.c.conversation_id > identifier),
                ))
            rows = conn.execute(
                query.group_by(s.async_jobs.c.conversation_id)
                .order_by(func.min(s.async_jobs.c.retrieved_at),
                          s.async_jobs.c.conversation_id)
                .limit(limit + 1)
            ).all()
            next_cursor = None
            if len(rows) > limit:
                rows = rows[:limit]
                next_cursor = (float(rows[-1][1]), rows[-1][0])
            return [row[0] for row in rows], next_cursor
        return await self.call(operation, write=False)

    async def conversations_with_terminal_jobs(self, limit: int = 100) -> list[str]:
        """Conversations that still hold unarchived terminal job records."""
        return await self.call(lambda c: list(c.scalars(
            select(s.async_jobs.c.conversation_id).where(
                isolation.clause(self, column=s.async_jobs.c.conversation_id),
                s.async_jobs.c.archived_at.is_(None),
                s.async_jobs.c.state.in_(list(TERMINAL_JOB_STATES)),
            ).distinct().limit(limit)
        )), write=False)

    async def conversations_with_work(self, limit: int = 100, *, after: str | None = None) -> list[str]:
        """Every conversation with an unarchived operational record.

        A conversation whose work is exclusively queued or running was previously
        invisible to `jobs status`, so an operator could see "nothing to report" while
        work was stuck.
        """
        return await self.call(lambda c: list(c.scalars(
            select(s.async_jobs.c.conversation_id).where(
                isolation.clause(self, column=s.async_jobs.c.conversation_id),
                s.async_jobs.c.archived_at.is_(None),
                s.async_jobs.c.conversation_id > after if after is not None else true(),
            ).distinct().order_by(s.async_jobs.c.conversation_id).limit(limit)
        )), write=False)

    async def list_eligible_for_archive(self, conversation_id: str, *,
                                        older_than_seconds: float, limit: int = 100,
                                        include_blocked: bool = False) -> list[JSON]:
        """Terminal unarchived jobs, or only those actually eligible for archiving.

        `include_blocked=True` deliberately drops the retrieval/retention/transcript
        predicates so a caller can classify *every* candidate with `_archive_blocker`.
        Without it, `jobs cleanup --dry-run` reported an empty `skipped` list for a job
        that had never been retrieved: `retrieved_at <= cutoff` is false for NULL, so the
        row vanished from the report instead of being explained. An operator reading
        "nothing archived, nothing skipped" cannot tell which job is stuck or why.
        """
        def operation(conn: Connection) -> list[JSON]:
            query = select(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.archived_at.is_(None),
                s.async_jobs.c.state.in_(list(TERMINAL_JOB_STATES)),
            )
            if not include_blocked:
                query = query.where(
                    s.async_jobs.c.retrieved_at.is_not(None),
                    s.async_jobs.c.retrieved_at <= self._now(conn) - older_than_seconds,
                    s.async_jobs.c.transcript_message_id.is_not(None),
                    s.async_jobs.c.archive_revision == s.async_jobs.c.result_revision,
                )
            return [dict(r) for r in conn.execute(
                query.order_by(s.async_jobs.c.retrieved_at, s.async_jobs.c.created_at)
                .limit(limit)).mappings()]
        return await self.call(operation, write=False)

    async def retained_job_count(self, conversation_id: str) -> int:
        """Physical operational rows, including archived rows that are not purged.

        Archived rows still occupy storage until purge, so excluding them let repeated
        small results grow the physical inventory past the documented count bound.
        """
        def operation(conn: Connection) -> int:
            return int(conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
            )) or 0)
        return await self.call(operation, write=False)

    async def retained_job_breakdown(self, conversation_id: str) -> JSON:
        """Distinguish active, archived, and physically retained inventory."""
        def operation(conn: Connection) -> JSON:
            active = int(conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.archived_at.is_(None),
            )) or 0)
            archived = int(conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.archived_at.is_not(None),
            )) or 0)
            return {"active": active, "archived": archived, "retained": active + archived}
        return await self.call(operation, write=False)

    async def retained_result_bytes(self, conversation_id: str) -> int:
        """Physical retained payload, including archived rows whose blobs still exist."""
        def operation(conn: Connection) -> int:
            return int(conn.scalar(select(func.sum(s.async_jobs.c.result_bytes)).where(
                s.async_jobs.c.conversation_id == conversation_id,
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
            rows = [dict(r) for r in conn.execute(select(
                s.async_jobs.c.id, s.async_jobs.c.conversation_id).where(
                isolation.clause(self, column=s.async_jobs.c.conversation_id),
                s.async_jobs.c.archived_at.is_not(None),
                s.async_jobs.c.archived_at <= cutoff,
                s.async_jobs.c.archive_revision == s.async_jobs.c.result_revision,
                s.async_jobs.c.retrieved_revision == s.async_jobs.c.result_revision,
                s.async_jobs.c.transcript_message_id.is_not(None),
                # Never purge a job that still owes an unpublished event: the outbox row
                # is durable intent and the FK would cascade it away with the job.
                ~select(s.async_job_outbox.c.id).where(
                    s.async_job_outbox.c.job_id == s.async_jobs.c.id,
                    s.async_job_outbox.c.published_at.is_(None),
                ).exists(),
            ).order_by(s.async_jobs.c.archived_at).limit(batch_size)).mappings()]
            if not rows:
                return {"purged": [], "count": 0, "by_conversation": {}}
            for cid in sorted({row["conversation_id"] for row in rows}):
                isolation.require(self, conn, cid)
            existing = set(conn.scalars(select(s.async_jobs.c.id).where(
                s.async_jobs.c.id.in_([row["id"] for row in rows])).with_for_update()))
            rows = [row for row in rows if row["id"] in existing]
            ids = [row["id"] for row in rows]
            by_conversation: dict[str, int] = {}
            for row in rows:
                by_conversation[row["conversation_id"]] = \
                    by_conversation.get(row["conversation_id"], 0) + 1
            # Never erase an owed event: an unpublished outbox row is durable intent, and
            # deleting it would lose the observer notification the outcome promised.
            conn.execute(delete(s.async_job_deliveries).where(
                s.async_job_deliveries.c.job_id.in_(ids)))
            conn.execute(delete(s.async_job_outbox).where(
                s.async_job_outbox.c.job_id.in_(ids),
                s.async_job_outbox.c.published_at.is_not(None),
            ))
            conn.execute(delete(s.async_jobs).where(s.async_jobs.c.id.in_(ids)))
            return {"purged": ids, "count": len(ids), "by_conversation": by_conversation}
        return await self.call(operation)

    # -- outbox ------------------------------------------------------------
    async def claim_outbox(self, owner: str, *, limit: int = 100,
                           conversation_id: str | None = None) -> list[JSON]:
        def operation(conn: Connection) -> list[JSON]:
            now = self._now(conn)
            conditions = [
                isolation.clause(self, column=s.async_job_outbox.c.conversation_id),
                s.async_job_outbox.c.published_at.is_(None),
                s.async_job_outbox.c.retry_at <= now,
            ]
            if conversation_id is not None:
                conditions.append(s.async_job_outbox.c.conversation_id == conversation_id)
            rows = [dict(r) for r in conn.execute(select(s.async_job_outbox).where(
                *conditions,
            ).order_by(s.async_job_outbox.c.created_at).limit(limit)
             ).mappings()]
            claimed = []
            for cid in sorted({row["conversation_id"] for row in rows}):
                isolation.require(self, conn, cid)
            for row in rows:
                generation = int(row["claim_generation"]) + 1
                result = conn.execute(update(s.async_job_outbox).where(
                    s.async_job_outbox.c.id == row["id"],
                    s.async_job_outbox.c.retry_at <= now,
                    s.async_job_outbox.c.published_at.is_(None),
                ).values(owner=owner, claim_generation=generation,
                         attempts=s.async_job_outbox.c.attempts + 1, retry_at=now + 30))
                if result.rowcount:
                    claimed.append({**row, "owner": owner, "claim_generation": generation})
            return claimed
        return await self.call(operation)

    async def publication_snapshot(self, conversation_id: str) -> JSON:
        """Consistent final observation of durable backlog and committed frontier.

        One statement, one snapshot: the pending/delayed counts and the committed
        frontier are read by a single bounded aggregate, so no producer commit can
        land between them (PostgreSQL READ COMMITTED takes one snapshot per statement;
        several statements in one transaction would not be sufficient). The aggregate
        never loads individual retry timestamps.

        ``event_cursor`` is the number of committed events for the conversation, which
        equals the per-conversation next event id because the log is gap-free.
        """
        outbox = s.async_job_outbox.name
        conversations = s.conversations.name
        clock = ("(julianday('now') - 2440587.5) * 86400" if self.sqlite
                 else "extract(epoch from statement_timestamp())")
        materialized = "" if self.sqlite else " AS MATERIALIZED"
        statement = text(f"""
            WITH obs{materialized} AS (
                SELECT {clock} AS now,
                       (SELECT COUNT(*) FROM {outbox}
                         WHERE conversation_id = :cid AND published_at IS NULL) AS pending,
                       (SELECT next_event_id FROM {conversations} WHERE id = :cid) AS next_id
            )
            SELECT obs.pending AS pending,
                   (SELECT COUNT(*) FROM {outbox}
                     WHERE conversation_id = :cid AND published_at IS NULL
                       AND retry_at > obs.now) AS delayed,
                   obs.next_id AS next_id
            FROM obs
        """)
        def operation(conn: Connection) -> JSON:
            row = conn.execute(statement, {"cid": conversation_id}).mappings().first()
            if row is None or row["next_id"] is None:
                raise KeyError("Unknown conversation")
            return {"pending": int(row["pending"] or 0),
                    "delayed": int(row["delayed"] or 0),
                    "event_cursor": int(row["next_id"]) - 1}
        return await self.call(operation, write=False)

    async def publish_outbox_event(self, row: JSON) -> Event | None:
        def operation(conn: Connection) -> Event | None:
            isolation.require(self, conn, row["conversation_id"])
            now = self._now(conn)
            current = conn.execute(select(s.async_job_outbox).where(
                s.async_job_outbox.c.id == row["id"],
                s.async_job_outbox.c.owner == row["owner"],
                s.async_job_outbox.c.claim_generation == row["claim_generation"],
                s.async_job_outbox.c.retry_at > now,
                s.async_job_outbox.c.published_at.is_(None),
            ).with_for_update()).mappings().first()
            if not current:
                return None
            job = conn.execute(select(s.async_jobs.c.run_id).where(
                s.async_jobs.c.id == current["job_id"])).first()
            event = self._event(conn, current["conversation_id"], current["event_kind"],
                {**current["payload"], "logical_event_id": current["id"]},
                job[0] if job else None)
            conn.execute(update(s.async_job_outbox).where(
                s.async_job_outbox.c.id == current["id"]).values(
                    event_id=event.id, published_at=now))
            return event
        return await self.call(operation)

    async def retry_outbox(self, row: JSON, error_type: str) -> None:
        def operation(conn: Connection) -> None:
            conn.execute(update(s.async_job_outbox).where(
                s.async_job_outbox.c.id == row["id"],
                s.async_job_outbox.c.owner == row["owner"],
                s.async_job_outbox.c.claim_generation == row["claim_generation"],
                s.async_job_outbox.c.published_at.is_(None),
            ).values(retry_at=self._now(conn) + min(300, 2 ** min(8, row["attempts"] + 1))))
        await self.call(operation)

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
            )) or 0
            archived_jobs = conn.scalar(select(func.count()).select_from(s.async_jobs).where(
                s.async_jobs.c.conversation_id == conversation_id,
                s.async_jobs.c.archived_at.is_not(None),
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
                "active_jobs": int(retained) - int(archived_jobs),
                "archived_jobs": int(archived_jobs),
                "cleanup_backlog": int(cleanup_backlog),
                "oldest_running_age_seconds": round(now - float(oldest), 1) if oldest else None,
                "pending_wakeup_age_seconds": wakeup_age,
                "oldest_cancel_age_seconds": round(now - float(cancel_age), 1) if cancel_age else None,
            }
        return await self.call(operation, write=False)

    async def claim_next_queued(self, owner: str, ttl: float, *, conversation_id: str | None = None,
                                job_id: str | None = None) -> JSON | None:
        """Pick up a registered-but-never-dispatched job (crash recovery).

        ``job_id`` narrows the claim to the exact record a caller examined, so a
        recovery sweep cannot silently adopt a different conversation's work.
        """
        def operation(conn: Connection) -> JSON | None:
            now = self._now(conn)
            query = select(s.async_jobs).where(s.async_jobs.c.state == "queued",
                isolation.clause(self, column=s.async_jobs.c.conversation_id))
            if conversation_id:
                query = query.where(s.async_jobs.c.conversation_id == conversation_id)
            if job_id:
                query = query.where(s.async_jobs.c.id == job_id)
            row = conn.execute(query.order_by(s.async_jobs.c.created_at).limit(1)).mappings().first()
            if row is None:
                return None
            isolation.require(self, conn, row["conversation_id"])
            row = conn.execute(query.where(s.async_jobs.c.id == row["id"])
                .with_for_update(skip_locked=True)).mappings().first()
            if row is None:
                return None
            budget = row["timeout_seconds"]
            deadline = row["deadline_at"]
            if deadline is None and budget:
                deadline = now + float(budget)
            changed = conn.execute(update(s.async_jobs).where(
                s.async_jobs.c.id == row["id"], s.async_jobs.c.state == "queued",
            ).values(
                state="running", owner=owner, lease_until=now + ttl, heartbeat_at=now,
                error_type=None,
                attempts=s.async_jobs.c.attempts + 1,
                started_at=func.coalesce(s.async_jobs.c.started_at, now),
                claim_generation=s.async_jobs.c.claim_generation + 1,
                deadline_at=deadline,
                state_revision=s.async_jobs.c.state_revision + 1,
            ))
            if not changed.rowcount:
                return None
            claimed = dict(conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == row["id"])).mappings().one())
            return self._job_snapshot(conn, claimed)
        return await self.call(operation)

    async def expired_jobs(self, *, limit: int = 50, conversation_id: str | None = None) -> list[JSON]:
        """Work whose owner disappeared, plus records that were never dispatched.

        A `queued` row has no lease at all, so a lease-expiry query would never return
        it and a crash before dispatch would strand it forever.
        """
        def operation(conn: Connection) -> list[JSON]:
            now = self._now(conn)
            return [dict(r) for r in conn.execute(select(s.async_jobs).where(
                isolation.clause(self, column=s.async_jobs.c.conversation_id),
                s.async_jobs.c.conversation_id == conversation_id if conversation_id else true(),
                or_(
                    and_(s.async_jobs.c.state.in_(["running", "awaiting_external"]),
                         s.async_jobs.c.lease_until <= now,
                         or_(s.async_jobs.c.recovery_due_at.is_(None),
                             s.async_jobs.c.recovery_due_at <= now)),
                    and_(s.async_jobs.c.state == "queued",
                         or_(s.async_jobs.c.recovery_due_at.is_(None),
                             s.async_jobs.c.recovery_due_at <= now),
                         ~select(s.leases.c.resource).where(
                             s.leases.c.resource == "run:" + s.async_jobs.c.conversation_id,
                             s.leases.c.expires_at > now).exists()),
                ),
            ).order_by(s.async_jobs.c.created_at).limit(limit)).mappings()]
        return await self.call(operation, write=False)


    async def prepare_model_request(self, lease: Lease, conversation_id: str,
                                    run_id: str, coverage: list[JSON]) -> str:
        def operation(conn: Connection) -> str:
            self._assert_scope(conn, lease, conversation_id)
            request_id = str(uuid4())
            conn.execute(insert(s.model_requests).values(
                id=request_id, conversation_id=conversation_id, run_id=run_id,
                coverage=coverage, created_at=self._now(conn)))
            return request_id
        return await self.call(operation)

    async def discard_model_request(self, request_id: str) -> None:
        """Drop the intent record for a request the endpoint rejected.

        A rejected request consumed nothing: the model never saw the prompt, so its
        coverage must never be acknowledged. `record_completion` acknowledges coverage,
        and it is only reached for an accepted response, but the row itself would
        otherwise linger as an unattributed request. Deleting it only when no response is
        linked keeps the invariant safe even if this is called defensively.
        """
        await self.call(lambda conn: self._discard_model_request(conn, request_id))

    @staticmethod
    def _discard_model_request(conn: Connection, request_id: str) -> None:
        conn.execute(delete(s.model_requests).where(
            s.model_requests.c.id == request_id,
            s.model_requests.c.response_message_id.is_(None)))

    async def materialize_job_archive(self, lease: Lease, conversation_id: str,
                                      job_id: str) -> int | None:
        """Retain a complete immutable result without adding it to model context."""
        def operation(conn: Connection) -> int | None:
            self._assert_scope(conn, lease, conversation_id)
            job = conn.execute(select(s.async_jobs).where(
                s.async_jobs.c.id == job_id,
                s.async_jobs.c.conversation_id == conversation_id).with_for_update()).mappings().first()
            if not job or job["state"] not in TERMINAL_JOB_STATES:
                return None
            if job["archive_revision"] == job["result_revision"] and job["transcript_message_id"]:
                return int(job["transcript_message_id"])
            journal = conn.execute(select(s.tool_executions).where(
                s.tool_executions.c.key == job["execution_key"],
                s.tool_executions.c.conversation_id == conversation_id)).mappings().first()
            if journal is None:
                return None
            message = self._append(conn, job["conversation_id"], role="assistant", run_id=job["run_id"],
                content=job["result"] or "",
                raw={"sdk_generated": "background_result_archive", "context_hidden": True,
                     "job_id": job_id, "revision": job["result_revision"],
                     "digest": job["result_digest"]})
            conn.execute(update(s.tool_results).where(s.tool_results.c.job_id == job_id,
                s.tool_results.c.message_id.is_(None)).values(message_id=message.id))
            anchor = {"job_id": job_id, "code": job["code"], "state": job["state"],
                      "revision": job["result_revision"], "generation": job["claim_generation"],
                      "digest": job["result_digest"], "message_id": message.id}
            conn.execute(update(s.tool_executions).where(
                s.tool_executions.c.key == job["execution_key"]).values(job_anchor=anchor))
            conn.execute(update(s.async_jobs).where(s.async_jobs.c.id == job_id).values(
                transcript_message_id=message.id, archive_revision=job["result_revision"]))
            return message.id
        return await self.call(operation)

    async def historical_job(self, conversation_id: str, *, code: str | None = None,
                             job_id: str | None = None) -> JSON | None:
        """A job of this conversation whose record has expired: what the journal kept (its
        state and the transcript message holding its result). By ``code`` for the model,
        which sees only the code, or by ``job_id`` for the host, which also sees the UUID."""
        if (code is None) == (job_id is None):
            raise ValueError("Name the job by code or by job_id")
        key, value = ("code", code) if code is not None else ("job_id", job_id)

        def shown(anchor: JSON) -> JSON:
            view = {"job_id": anchor.get("code"), "state": anchor["state"], "expired": True,
                    "history_message_id": anchor["message_id"]}
            return view if code is not None else {**view, "job_id": anchor["job_id"], "code": anchor.get("code")}

        def operation(conn: Connection) -> JSON | None:
            row = conn.execute(select(s.tool_executions.c.job_anchor).where(
                s.tool_executions.c.conversation_id == conversation_id,
                s.tool_executions.c.job_anchor[key].as_string() == value)).first()
            return shown(row[0]) if row else None
        result = await self.call(operation, write=False)
        if result is not None:
            return result
        manifests = await self.call(lambda c: [dict(r) for r in c.execute(select(s.archive_segments).where(
            s.archive_segments.c.conversation_id == conversation_id, s.archive_segments.c.stream == "messages"
        ).order_by(s.archive_segments.c.first_id)).mappings()], write=False)
        if manifests and self.archive_reader is None:
            raise ArchiveUnavailable("History archive is not configured")
        for manifest in manifests:
            assert self.archive_reader is not None
            for record in await self.archive_reader.load(manifest):
                row = record["row"]
                anchor = row.get("job_anchor")
                if record["type"] == "tool_executions" and anchor and anchor.get(key) == value:
                    return shown(anchor)
        return None

    async def commit_background_reply(self, lease: Lease, job: JSON, envelope: JSON) -> None:
        """Commit ordered response and dependency before dispatch or handoff."""
        def operation(conn: Connection) -> None:
            self._assert_scope(conn, lease, job["conversation_id"])
            tool = conn.execute(select(s.tool_executions).where(
                s.tool_executions.c.key == job["execution_key"])).mappings().one()
            if tool["status"] == "completed":
                return
            earlier = conn.scalar(select(func.count()).select_from(s.tool_executions).where(
                s.tool_executions.c.run_id == job["run_id"],
                s.tool_executions.c.status != "completed",
                or_(s.tool_executions.c.assistant_message_id < tool["assistant_message_id"],
                    and_(s.tool_executions.c.assistant_message_id == tool["assistant_message_id"],
                         s.tool_executions.c.ordinal < tool["ordinal"]))))
            if earlier:
                raise ProtocolError("Resolve tool executions in original order")
            message = self._append(conn, job["conversation_id"], role="tool",
                content=json_text(envelope), tool_call_id=tool["call_id"], name=tool["name"],
                raw={"is_error": False}, run_id=job["run_id"])
            conn.execute(update(s.tool_executions).where(
                s.tool_executions.c.key == tool["key"]).values(
                    status="completed", result_message_id=message.id))
            if job["requested_mode"] == "detached":
                # Not the run's to wait for: its result starts a later run.
                return
            state = conn.execute(select(s.run_async_state).where(
                s.run_async_state.c.run_id == job["run_id"])).mappings().first()
            required = list(state["required_jobs"] if state else [])
            if job["id"] not in required:
                required.append(job["id"])
            if state:
                conn.execute(update(s.run_async_state).where(
                    s.run_async_state.c.run_id == job["run_id"]).values(required_jobs=required))
            else:
                now = self._now(conn)
                conn.execute(insert(s.run_async_state).values(run_id=job["run_id"],
                    required_jobs=required, created_at=now, updated_at=now))
        await self.call(operation)
