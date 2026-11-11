"""Durable mapping between public Responses API IDs and SDK conversations/runs.

Public response IDs are opaque and globally unique. They are never SDK message IDs, which
are conversation-local integers. Lineage is linear: ``previous_response_id`` and
``(conversation_id, sequence)`` are unique, so two clients continuing the same response
cannot both succeed — the database decides, not a check-then-write race.
"""
from __future__ import annotations

import secrets
from typing import TYPE_CHECKING

from sqlalchemy import delete, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from . import schema as s
from .types import JSON

if TYPE_CHECKING:
    from .store import Store

TERMINAL_RESPONSE_STATES = frozenset({"completed", "failed", "cancelled", "incomplete"})


def new_response_id() -> str:
    return "resp_" + secrets.token_hex(24)


class ResponseRepository:
    def __init__(self, store: Store) -> None:
        self.store = store

    async def create(self, *, principal_id: str, conversation_id: str, model: str,
                     input_text: str, background: bool, metadata: JSON, request_hash: str,
                     previous_response_id: str | None, idempotency_key: str | None) -> JSON:
        """Insert a response, or report why it cannot be created.

        ``outcome`` is ``created``, ``replayed`` (same idempotency key and request),
        ``idempotency_mismatch``, ``unknown_previous``, ``previous_not_completed``,
        ``fork`` (previous already has a continuation) or ``conversation_mismatch``.
        """
        def operation(conn: Connection) -> JSON:
            if idempotency_key:
                if not self.store.sqlite:
                    # Two concurrent retries of one request must serialize, so the second
                    # sees the first's row instead of failing on the unique constraint.
                    conn.exec_driver_sql("SELECT pg_advisory_xact_lock(hashtext(%s))",
                                         (principal_id + ":" + idempotency_key,))
                prior = conn.execute(select(s.responses).where(
                    s.responses.c.principal_id == principal_id,
                    s.responses.c.idempotency_key == idempotency_key)).mappings().first()
                if prior is not None:
                    outcome = "replayed" if prior["request_hash"] == request_hash \
                        else "idempotency_mismatch"
                    return {"outcome": outcome, "row": dict(prior)}
            sequence = 1
            if previous_response_id is not None:
                previous = conn.execute(select(s.responses).where(
                    s.responses.c.id == previous_response_id).with_for_update()).mappings().first()
                # Another principal's response is indistinguishable from a missing one.
                if previous is None or previous["principal_id"] != principal_id:
                    return {"outcome": "unknown_previous"}
                if previous["conversation_id"] != conversation_id:
                    return {"outcome": "conversation_mismatch"}
                if previous["status"] != "completed":
                    return {"outcome": "previous_not_completed", "row": dict(previous)}
                taken = conn.scalar(select(s.responses.c.id).where(
                    s.responses.c.previous_response_id == previous_response_id))
                if taken is not None:
                    return {"outcome": "fork", "row": dict(previous)}
                sequence = int(previous["sequence"]) + 1
            now = self.store._now(conn)
            row: JSON = dict(
                id=new_response_id(), principal_id=principal_id,
                conversation_id=conversation_id, sequence=sequence,
                previous_response_id=previous_response_id, run_id=None,
                idempotency_key=idempotency_key, request_hash=request_hash, model=model,
                background=background, status="queued", input_text=input_text,
                metadata=metadata, output=None, usage=None, error=None,
                cancel_requested=False, created_at=now, updated_at=now, completed_at=None)
            try:
                conn.execute(s.responses.insert().values(**row))
            except IntegrityError:
                # The explicit checks above serialize on the previous row; this is the
                # backstop for a constraint race they could not see.
                return {"outcome": "fork"}
            return {"outcome": "created", "row": row}
        return await self.store.call(operation)

    async def discard(self, response_id: str) -> None:
        """Remove a response whose run was never created, freeing its place in the lineage."""
        def operation(conn: Connection) -> None:
            conn.execute(delete(s.responses).where(
                s.responses.c.id == response_id, s.responses.c.run_id.is_(None),
                s.responses.c.status == "queued"))
        await self.store.call(operation)

    async def get(self, response_id: str) -> JSON | None:
        def operation(conn: Connection) -> JSON | None:
            row = conn.execute(select(s.responses).where(
                s.responses.c.id == response_id)).mappings().first()
            return dict(row) if row else None
        return await self.store.call(operation, write=False)

    async def latest_sequence(self, conversation_id: str) -> int:
        def operation(conn: Connection) -> int:
            value = conn.scalar(select(s.responses.c.sequence).where(
                s.responses.c.conversation_id == conversation_id,
            ).order_by(s.responses.c.sequence.desc()).limit(1))
            return int(value or 0)
        return await self.store.call(operation, write=False)

    async def update(self, response_id: str, *, only_if: tuple[str, ...] | None = None,
                     **values: object) -> JSON | None:
        """Apply a change. A terminal response is never rewritten.

        ``only_if`` narrows the states the update may start from, so a status transition is
        a compare-and-set: the loser of a race gets ``None`` and reads the winner's row.
        """
        def operation(conn: Connection) -> JSON | None:
            now = self.store._now(conn)
            states = only_if if only_if is not None else ("queued", "in_progress")
            result = conn.execute(update(s.responses).where(
                s.responses.c.id == response_id, s.responses.c.status.in_(states),
            ).values(updated_at=now, **values))
            row = conn.execute(select(s.responses).where(
                s.responses.c.id == response_id)).mappings().first()
            if row is None:
                return None
            return dict(row) if result.rowcount else None
        return await self.store.call(operation)

    async def unfinished(self, *, background: bool | None = None, limit: int = 100) -> list[JSON]:
        def operation(conn: Connection) -> list[JSON]:
            query = select(s.responses).where(s.responses.c.status.in_(["queued", "in_progress"]))
            if background is not None:
                query = query.where(s.responses.c.background.is_(background))
            return [dict(r) for r in conn.execute(
                query.order_by(s.responses.c.created_at).limit(limit)).mappings()]
        return await self.store.call(operation, write=False)

    async def run_usage(self, run_id: str) -> list[JSON]:
        """Provider-reported usage events of one run (payloads only)."""
        def operation(conn: Connection) -> list[JSON]:
            return [dict(r["data"]) for r in conn.execute(select(s.events.c.data).where(
                s.events.c.run_id == run_id, s.events.c.kind == "model.usage.recorded",
            ).order_by(s.events.c.id)).mappings()]
        return await self.store.call(operation, write=False)
