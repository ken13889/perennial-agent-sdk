"""Lease-independent turn ingress, serialized with terminalization on the conversation."""
from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from sqlalchemy import delete, func, insert, select, update

from . import isolation
from . import schema as s
from .errors import PendingRun, ProtocolError, RequestQueueFull
from .lifecycle import QueueCancellationReceipt, QueuedRequestPage, QueuedRequestReceipt
from .types import JSON, Event, EventSpec

if TYPE_CHECKING:
    from .store import Store


def input_hash(text: str, files: list[JSON]) -> str:
    # NUL is the field delimiter and is also unsupported by PostgreSQL TEXT.
    # Reject it consistently rather than letting text imitate attachment digests.
    if "\0" in text:
        raise ValueError("User text must not contain NUL characters")
    return hashlib.sha256((text + "\0" + "\0".join(f["sha256"] for f in files)).encode()).hexdigest()


class RequestRepository:
    def __init__(self, store: Store) -> None:
        self.store = store

    def _request(self, conn, cid: str, rid: str):
        return conn.execute(select(s.run_requests).where(
            s.run_requests.c.conversation_id == cid, s.run_requests.c.request_id == rid)).mappings().first()

    def promote(self, conn, cid: str) -> list:
        conversation = isolation.require(self.store, conn, cid)
        if conversation["active_run_id"] or conversation["status"] == "deleting":
            return []
        row = conn.execute(select(s.run_requests).where(
            s.run_requests.c.conversation_id == cid, s.run_requests.c.state == "queued")
            .order_by(s.run_requests.c.seq).limit(1)).mappings().first()
        if row is None:
            return []
        files_by_id = {f["id"]: dict(f) for f in conn.execute(select(s.files).where(
            s.files.c.id.in_(row["file_ids"]))).mappings()}
        if any(fid not in files_by_id for fid in row["file_ids"]):
            raise ProtocolError("A queued request lost a reserved file")
        run = self.store._start_run_conn(conn, cid, row["text"], row["request_id"],
            status="queued", correlation_id=row["correlation_id"],
            attachments=[files_by_id[fid] for fid in row["file_ids"]], promoting=True,
            project=row["project"],
            events=[EventSpec("agent.run.queued", {"reason": "request_queue", "request_id": row["request_id"]})])
        conn.execute(update(s.run_requests).where(s.run_requests.c.conversation_id == cid,
            s.run_requests.c.request_id == row["request_id"]).values(state="promoted", run_id=run["id"]))
        conn.execute(delete(s.run_request_files).where(s.run_request_files.c.conversation_id == cid,
            s.run_request_files.c.request_id == row["request_id"]))
        return run["_events"]

    async def accept(self, cid: str, text: str, rid: str, *, files: list[JSON],
                     correlation_id: str | None, max_count: int, max_bytes: int,
                     project: str = "") -> JSON:
        digest = input_hash(text, files)
        def operation(conn):
            conversation = isolation.require(self.store, conn, cid)
            if conversation["status"] == "deleting":
                raise PendingRun("Conversation deletion is in progress")
            previous = self._request(conn, cid, rid)
            run = conn.execute(select(s.runs).where(s.runs.c.conversation_id == cid,
                s.runs.c.request_id == rid)).mappings().first()
            if previous or run:
                existing = previous or run
                if existing["input_hash"] != digest:
                    raise ProtocolError("request_id was already used for different input")
                return {"receipt": self.receipt(conn, cid, dict(previous), duplicate=True) if previous else None,
                        "run": dict(run) if run else None, "events": [], "created": False}
            waiting = conn.execute(select(s.run_requests).where(
                s.run_requests.c.conversation_id == cid, s.run_requests.c.state == "queued")).mappings().all()
            reserved = conn.scalar(select(func.coalesce(func.sum(s.files.c.byte_size), 0)).select_from(
                s.run_request_files.join(s.files)).where(s.run_request_files.c.conversation_id == cid))
            queued_bytes = sum(len(r["text"].encode()) for r in waiting) + int(reserved or 0)
            if len(waiting) >= max_count or queued_bytes + len(text.encode()) + sum(f["byte_size"] for f in files) > max_bytes:
                raise RequestQueueFull("Conversation request queue capacity exceeded")
            unique_files = list(dict.fromkeys(f["id"] for f in files))
            for fid in sorted(unique_files):
                file = conn.execute(select(s.files).where(s.files.c.id == fid).with_for_update()).mappings().first()
                if file is None or file["owner_id"] != conversation["owner_id"] or file["state"] != "ready":
                    raise ProtocolError("Queued attachment is unavailable or belongs to another owner")
            row = dict(conversation_id=cid, request_id=rid, seq=conversation["next_request_seq"],
                text=text, input_hash=digest, correlation_id=correlation_id, file_ids=[f["id"] for f in files],
                state="queued", run_id=None, created_at=self.store._now(conn), project=project)
            conn.execute(insert(s.run_requests).values(**row))
            conn.execute(update(s.conversations).where(s.conversations.c.id == cid)
                .values(next_request_seq=s.conversations.c.next_request_seq + 1))
            for fid in unique_files:
                conn.execute(insert(s.run_request_files).values(conversation_id=cid, request_id=rid, file_id=fid))
            events = [self.store._event(conn, cid, "agent.run.request_queued", {"request_id": rid}, None)]
            events.extend(self.promote(conn, cid))
            current = dict(self._request(conn, cid, rid))
            run = (conn.execute(select(s.runs).where(s.runs.c.id == current["run_id"])).mappings().first()
                   if current["run_id"] else None)
            return {"receipt": self.receipt(conn, cid, current), "run": dict(run) if run else None,
                    "events": events, "created": True}
        return await self.store.call(operation)

    def receipt(self, conn, cid, row, *, duplicate=False):
        position = (conn.scalar(select(func.count()).select_from(s.run_requests).where(
            s.run_requests.c.conversation_id == cid, s.run_requests.c.state == "queued",
            s.run_requests.c.seq <= row["seq"])) if row["state"] == "queued" else None)
        status = "cancelled" if row["state"] == "cancelled" else ("duplicate" if duplicate else "queued_behind_run")
        return QueuedRequestReceipt(cid, row["request_id"], position, status, row["run_id"])

    async def get(self, cid: str, rid: str) -> JSON:
        def operation(conn):
            isolation.require(self.store, conn, cid, lock=False)
            row = self._request(conn, cid, rid)
            if row is None:
                raise KeyError("Unknown queued request")
            return dict(row)
        return await self.store.call(operation, write=False)

    async def page(self, cid: str, *, after: str | None, limit: int) -> QueuedRequestPage:
        if not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500")
        from . import cursors
        scope = "queue:" + cid
        values = cursors.decode(after, scope) if after else [0]
        if len(values) != 1 or type(values[0]) is not int or values[0] < 0:
            raise ValueError("Invalid queue cursor")
        key = values[0]
        def operation(conn):
            isolation.require(self.store, conn, cid, lock=False)
            rows = [dict(r) for r in conn.execute(select(s.run_requests).where(
                s.run_requests.c.conversation_id == cid, s.run_requests.c.seq > key)
                .order_by(s.run_requests.c.seq).limit(limit)).mappings()]
            return QueuedRequestPage(rows, cursors.encode(scope, [rows[-1]["seq"]]) if rows else after)
        return await self.store.call(operation, write=False)

    async def cancel(self, cid: str, rid: str) -> tuple[QueueCancellationReceipt, list[Event]]:
        def operation(conn):
            isolation.require(self.store, conn, cid)
            row = self._request(conn, cid, rid)
            if row is None:
                return QueueCancellationReceipt(cid, rid, "not_found"), []
            if row["state"] != "queued":
                return QueueCancellationReceipt(cid, rid, "already_" + row["state"], row["run_id"]), []
            conn.execute(update(s.run_requests).where(s.run_requests.c.conversation_id == cid,
                s.run_requests.c.request_id == rid).values(state="cancelled"))
            conn.execute(delete(s.run_request_files).where(s.run_request_files.c.conversation_id == cid,
                s.run_request_files.c.request_id == rid))
            event = self.store._event(conn, cid, "agent.run.request_cancelled", {"request_id": rid}, None)
            return QueueCancellationReceipt(cid, rid, "cancelled"), [event]
        return await self.store.call(operation)
