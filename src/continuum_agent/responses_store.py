"""Durable mapping between public Responses API IDs and SDK conversations/runs.

Public response IDs are opaque and globally unique. They are never SDK message IDs, which
are conversation-local integers. Continuing a response that is still its conversation's
tip appends in place; continuing an older response creates a branch that shares the
parent's history. The decision is made under a lock on the previous response row, so two
concurrent continuations produce one in-place continuation and one branch.
"""
from __future__ import annotations

import secrets
from typing import TYPE_CHECKING

from sqlalchemy import delete, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError

from . import isolation
from . import schema as s
from .errors import ProtocolError
from .types import JSON

if TYPE_CHECKING:
    from .store import Store

TERMINAL_RESPONSE_STATES = frozenset({"completed", "failed", "cancelled", "incomplete"})


def new_response_id() -> str:
    return "resp_" + secrets.token_hex(24)


def new_conversation_id() -> str:
    return "conv_" + secrets.token_hex(16)


class _SequenceConflict(Exception):
    pass


class ResponseRepository:
    def __init__(self, store: Store) -> None:
        self.store = store

    async def create(self, *, principal_id: str, conversation_id: str, model: str,
                     input_text: str, background: bool, metadata: JSON, request_hash: str,
                     previous_response_id: str | None, idempotency_key: str | None,
                     new_conversation: bool = False, files: list[JSON] | None = None,
                     expected_generation: str | None = None) -> JSON:
        """Insert a response, or report why it cannot be created.

        ``outcome`` is ``created``, ``replayed`` (same idempotency key and request),
        ``idempotency_mismatch``, ``unknown_previous``, ``previous_not_completed`` or
        ``sequence_conflict``. Continuing a non-tip response creates and returns a
        branch conversation; ``created_conversation`` tells the caller whether this
        request also created the conversation, so it can be removed on discard.
        """
        def create_record(conn: Connection) -> JSON:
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
                    visible = conn.scalar(select(s.conversations.c.id).where(
                        s.conversations.c.id == prior["conversation_id"], isolation.clause(self.store)))
                    if visible is None:
                        return {"outcome": "idempotency_mismatch", "created_conversation": False}
                    conversation = isolation.require(self.store, conn, prior["conversation_id"])
                    prior = conn.execute(select(s.responses).where(s.responses.c.id == prior["id"])).mappings().first()
                    if prior is None:
                        return {"outcome": "sequence_conflict", "created_conversation": False}
                    outcome = "replayed" if prior["request_hash"] == request_hash \
                        else "idempotency_mismatch"
                    return {"outcome": outcome, "row": {**dict(prior), "_generation": conversation["archive_namespace"]},
                            "created_conversation": False}
            target_conversation = conversation_id
            branch_created = False
            sequence = 1
            if previous_response_id is not None:
                previous = conn.execute(select(s.responses).where(
                    s.responses.c.id == previous_response_id,
                    isolation.clause(self.store, column=s.responses.c.conversation_id))).mappings().first()
                # Another principal's response is indistinguishable from a missing one.
                if previous is None or previous["principal_id"] != principal_id:
                    return {"outcome": "unknown_previous"}
                conversation = isolation.require(self.store, conn, previous["conversation_id"])
                if conversation["owner_id"] != principal_id or (expected_generation is not None
                        and conversation["archive_namespace"] != expected_generation):
                    return {"outcome": "unknown_previous"}
                previous = conn.execute(select(s.responses).where(
                    s.responses.c.id == previous_response_id).with_for_update()).mappings().first()
                if previous is None:
                    return {"outcome": "unknown_previous"}
                if previous["status"] != "completed":
                    return {"outcome": "previous_not_completed", "row": dict(previous)}
                tip = conn.scalar(select(s.responses.c.id).where(
                    s.responses.c.conversation_id == previous["conversation_id"],
                ).order_by(s.responses.c.sequence.desc()).limit(1))
                if tip != previous["id"]:
                    # The previous response already has a later continuation in its
                    # conversation: branch from it instead of refusing.
                    boundary = int(previous["last_message_id"] or 0)
                    if boundary < 1:
                        return {"outcome": "not_branchable"}
                    target = new_conversation_id()
                    self.store.create_branch(
                        conn, source_id=previous["conversation_id"], target_id=target,
                        boundary=boundary, require_clean=True)
                    target_conversation = target
                    branch_created = True
                else:
                    target_conversation = previous["conversation_id"]
                last = conn.execute(select(s.responses.c.sequence).where(
                    s.responses.c.conversation_id == target_conversation
                ).order_by(s.responses.c.sequence.desc()).limit(1)).scalar()
                sequence = int(last or 0) + 1
            else:
                # Appending to an existing conversation (the `conversation` parameter)
                # continues at its current tip. Locking the conversation row makes the
                # sequence allocation safe against a concurrent append.
                conversation = isolation.require(self.store, conn, conversation_id)
                if conversation["owner_id"] != principal_id or (expected_generation is not None
                        and conversation["archive_namespace"] != expected_generation):
                    return {"outcome": "unknown_previous"}
                last = conn.execute(select(s.responses.c.sequence).where(
                    s.responses.c.conversation_id == conversation_id
                ).order_by(s.responses.c.sequence.desc()).limit(1)).scalar()
                sequence = int(last or 0) + 1
            now = self.store._now(conn)
            row: JSON = dict(
                id=new_response_id(), principal_id=principal_id,
                conversation_id=target_conversation, sequence=sequence,
                previous_response_id=previous_response_id, run_id=None,
                idempotency_key=idempotency_key, request_hash=request_hash, model=model,
                background=background, status="queued", input_text=input_text,
                input_files=[file["id"] for file in files or []],
                metadata=metadata, output=None, usage=None, error=None,
                cancel_requested=False, created_at=now, updated_at=now, completed_at=None,
                last_message_id=None)
            for fid in sorted(set(row["input_files"])):
                file = conn.execute(select(s.files).where(s.files.c.id == fid).with_for_update()).mappings().first()
                if file is None or file["owner_id"] != principal_id or file["state"] != "ready":
                    raise ValueError("Response input file is unavailable")
            try:
                conn.execute(s.responses.insert().values(**row))
            except IntegrityError:
                # A concurrent append allocated the same sequence. Report it as a
                # conflict so the caller can retry instead of surfacing a 500.
                raise _SequenceConflict from None
            for fid in sorted(set(row["input_files"])):
                conn.execute(s.response_input_files.insert().values(response_id=row["id"], file_id=fid))
            row["_generation"] = conn.scalar(select(s.conversations.c.archive_namespace).where(s.conversations.c.id == target_conversation))
            return {"outcome": "created", "row": row,
                    "created_conversation": bool(new_conversation or branch_created)}
        def operation(conn: Connection) -> JSON:
            try:
                with conn.begin_nested():
                    return create_record(conn)
            except _SequenceConflict:
                return {"outcome": "sequence_conflict"}
        token = isolation.access.set(None)
        try:
            return await self.store.call(operation)
        finally:
            isolation.access.reset(token)

    async def discard(self, response_id: str) -> None:
        """Remove a response whose run was never created, freeing its place in the lineage."""
        def operation(conn: Connection) -> None:
            row = conn.execute(select(s.responses).where(s.responses.c.id == response_id,
                isolation.clause(self.store, column=s.responses.c.conversation_id))).mappings().first()
            if row is None:
                return
            isolation.require(self.store, conn, row["conversation_id"])
            if row["run_id"] is not None or row["status"] != "queued" or conn.scalar(select(s.runs.c.id).where(
                s.runs.c.conversation_id == row["conversation_id"], s.runs.c.request_id == response_id)):
                return
            conn.execute(delete(s.response_input_files).where(s.response_input_files.c.response_id == response_id))
            conn.execute(delete(s.responses).where(
                s.responses.c.id == response_id, s.responses.c.run_id.is_(None),
                s.responses.c.status == "queued"))
        await self.store.call(operation)

    async def get(self, response_id: str) -> JSON | None:
        def operation(conn: Connection) -> JSON | None:
            row = conn.execute(select(s.responses, s.conversations.c.archive_namespace.label("_generation"))
                .join(s.conversations, s.responses.c.conversation_id == s.conversations.c.id).where(
                s.responses.c.id == response_id, isolation.clause(self.store))).mappings().first()
            return dict(row) if row else None
        return await self.store.call(operation, write=False)

    async def latest_sequence(self, conversation_id: str) -> int:
        def operation(conn: Connection) -> int:
            value = conn.scalar(select(s.responses.c.sequence).where(
                s.responses.c.conversation_id == conversation_id,
                isolation.clause(self.store, column=s.responses.c.conversation_id),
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
            current = conn.execute(select(s.responses).where(s.responses.c.id == response_id,
                isolation.clause(self.store, column=s.responses.c.conversation_id))).mappings().first()
            if current is None:
                return None
            conversation = isolation.require(self.store, conn, current["conversation_id"])
            if "run_id" in values:
                run = conn.execute(select(s.runs).where(s.runs.c.id == values["run_id"],
                    s.runs.c.conversation_id == current["conversation_id"],
                    s.runs.c.request_id == response_id)).mappings().first()
                if run is None:
                    raise ProtocolError("Response run does not match its durable request")
            now = self.store._now(conn)
            states = only_if if only_if is not None else ("queued", "in_progress")
            result = conn.execute(update(s.responses).where(
                s.responses.c.id == response_id, s.responses.c.status.in_(states),
            ).values(updated_at=now, **values))
            row = conn.execute(select(s.responses).where(
                s.responses.c.id == response_id)).mappings().first()
            if row is None:
                return None
            if result.rowcount and (values.get("run_id") or values.get("status") in TERMINAL_RESPONSE_STATES):
                conn.execute(delete(s.response_input_files).where(s.response_input_files.c.response_id == response_id))
            return {**dict(row), "_generation": conversation["archive_namespace"]} if result.rowcount else None
        return await self.store.call(operation)

    async def cancel_staged(self, response_id: str) -> JSON | None:
        """Settle staging cancellation atomically with native run acceptance."""
        def operation(conn: Connection) -> JSON | None:
            current = conn.execute(select(s.responses).where(s.responses.c.id == response_id,
                isolation.clause(self.store, column=s.responses.c.conversation_id))).mappings().first()
            if current is None:
                return None
            conversation = isolation.require(self.store, conn, current["conversation_id"])
            current = conn.execute(select(s.responses).where(s.responses.c.id == response_id)
                .with_for_update()).mappings().one()
            if current["status"] not in TERMINAL_RESPONSE_STATES and current["cancel_requested"]:
                run_id = conn.scalar(select(s.runs.c.id).where(
                    s.runs.c.conversation_id == current["conversation_id"],
                    s.runs.c.request_id == response_id))
                values: JSON = {"updated_at": self.store._now(conn)}
                if run_id is not None:
                    values["run_id"] = run_id
                else:
                    values.update(status="cancelled", completed_at=values["updated_at"])
                conn.execute(update(s.responses).where(s.responses.c.id == response_id).values(**values))
                conn.execute(delete(s.response_input_files).where(s.response_input_files.c.response_id == response_id))
            row = conn.execute(select(s.responses).where(s.responses.c.id == response_id)).mappings().one()
            return {**dict(row), "_generation": conversation["archive_namespace"]}
        return await self.store.call(operation)

    async def unfinished(self, *, background: bool | None = None, limit: int = 100) -> list[JSON]:
        def operation(conn: Connection) -> list[JSON]:
            query = select(s.responses).where(s.responses.c.status.in_(["queued", "in_progress"]),
                isolation.clause(self.store, column=s.responses.c.conversation_id))
            if background is not None:
                query = query.where(s.responses.c.background.is_(background))
            return [dict(r) for r in conn.execute(
                query.order_by(s.responses.c.created_at).limit(limit)).mappings()]
        return await self.store.call(operation, write=False)

    async def run_usage(self, run_id: str) -> list[JSON]:
        """Provider-reported usage events of one run (payloads only)."""
        def operation(conn: Connection) -> list[JSON]:
            cid = conn.scalar(select(s.runs.c.conversation_id).where(s.runs.c.id == run_id,
                isolation.clause(self.store, column=s.runs.c.conversation_id)))
            if cid is None:
                return []
            return [dict(r[0]) for r in conn.execute(select(s.event_feed.c.record["data"]).where(
                s.event_feed.c.conversation_id == cid,
                s.event_feed.c.record["run_id"].as_string() == run_id,
                s.event_feed.c.kind == "model.usage.recorded",
                isolation.clause(self.store, column=s.event_feed.c.conversation_id),
            ).order_by(s.event_feed.c.seq))]
        return await self.store.call(operation, write=False)
