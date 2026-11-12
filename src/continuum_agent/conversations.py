"""Conversation lifecycle operations with durable, retryable deletion intent."""

from __future__ import annotations

import asyncio
import hmac
import logging
from dataclasses import asdict
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.engine import Connection

from . import schema as s
from .errors import ArchiveUnavailable, PendingRun, UnknownConversation
from .leases import run_leased
from .lifecycle import TERMINAL_RUN_STATES
from .scopes import validate_owner_id
from .types import JSON, TERMINAL_JOB_STATES, Chunk, Lease

if TYPE_CHECKING:
    from .sdk import AgentSDK

logger = logging.getLogger("continuum_agent")
# Deletion retries are independent of the archive sweep's old batch size.
_DELETE_RETRY_BATCH = 100


def scoped_predicate(table: Any, cid: str) -> Any:
    if table is s.conversations:
        return table.c.id == cid
    if "conversation_id" in table.c:
        return table.c.conversation_id == cid
    for foreign in table.foreign_keys:
        parent = foreign.column.table
        predicate = scoped_predicate(parent, cid)
        if predicate is not None:
            return foreign.parent.in_(select(foreign.column).where(predicate))
    return None


class ConversationOperations:
    def __init__(self, sdk: AgentSDK) -> None:
        self.sdk = sdk
        self.store = sdk.store

    async def delete(self, cid: str, expected_owner: str | None = None) -> JSON:
        async def operation(lease: Lease) -> JSON:
            def intent(conn: Connection) -> None:
                self.store._assert_scope(conn, lease, cid)
                row = (
                    conn.execute(
                        select(s.conversations).where(s.conversations.c.id == cid).with_for_update()
                    )
                    .mappings()
                    .first()
                )
                if row is None:
                    raise UnknownConversation(cid)
                if expected_owner is not None and not hmac.compare_digest(
                    row["owner_id"].encode(), expected_owner.encode()
                ):
                    raise UnknownConversation(cid)
                if row["status"] != "deleting":
                    unfinished = conn.scalar(
                        select(func.count())
                        .select_from(s.runs)
                        .where(
                            s.runs.c.conversation_id == cid,
                            s.runs.c.status.not_in(TERMINAL_RUN_STATES),
                        )
                    )
                    jobs = conn.scalar(
                        select(func.count())
                        .select_from(s.async_jobs)
                        .where(
                            s.async_jobs.c.conversation_id == cid,
                            s.async_jobs.c.state.not_in(TERMINAL_JOB_STATES),
                        )
                    )
                    if unfinished or jobs:
                        raise PendingRun("Cancel unfinished runs and jobs before deletion")
                    conn.execute(
                        update(s.conversations)
                        .where(s.conversations.c.id == cid)
                        .values(status="deleting")
                    )

            await self.store.call(intent)

            async def cleanup(memory_lease: Lease) -> JSON:
                points = len(await self.sdk.index.point_ids(cid))
                await self.sdk.index.delete_conversation(cid)

                def remove(conn: Connection) -> JSON:
                    self.store._assert_scope(conn, lease, cid)
                    self.store._assert_scope(conn, memory_lease, cid, "memory")
                    keys = list(
                        conn.scalars(
                            select(s.archive_segments.c.key).where(
                                s.archive_segments.c.conversation_id == cid
                            )
                        )
                    )
                    for key in keys:
                        conn.execute(
                            self.store._insert_ignore(
                                s.archive_gc,
                                {
                                    "key": key,
                                    "store": "archive",
                                    "conversation_id": cid,
                                    "created_at": self.store._now(conn),
                                },
                            )
                        )
                    attachment_keys = list(conn.scalars(
                        select(s.attachments.c.key).where(s.attachments.c.conversation_id == cid)))
                    for key in attachment_keys:
                        conn.execute(
                            self.store._insert_ignore(
                                s.archive_gc,
                                {
                                    "key": key,
                                    "store": "attachments",
                                    "conversation_id": cid,
                                    "created_at": self.store._now(conn),
                                },
                            )
                        )
                    counts = {}
                    for table in reversed(s.metadata.sorted_tables):
                        if table in (s.conversations, s.archive_gc):
                            continue
                        predicate = scoped_predicate(table, cid)
                        if predicate is not None:
                            counts[table.name] = conn.execute(
                                delete(table).where(predicate)
                            ).rowcount
                    return counts

                counts = await self.store.call(remove)
                blobs = await self._collect(cid)

                def finish(conn: Connection) -> None:
                    self.store._assert_scope(conn, lease, cid)
                    if conn.scalar(
                        select(func.count())
                        .select_from(s.archive_gc)
                        .where(s.archive_gc.c.conversation_id == cid)
                    ):
                        raise PendingRun("Archive deletion is pending")
                    conn.execute(
                        delete(s.conversations).where(
                            s.conversations.c.id == cid, s.conversations.c.status == "deleting"
                        )
                    )
                    conn.execute(
                        delete(s.leases).where(
                            s.leases.c.resource.in_(["run:" + cid, "memory:" + cid])
                        )
                    )

                await self.store.call(finish)
                result = {"rows": counts, "points": points, "blobs": blobs, "conversations": 1}
                logger.info("conversation_deleted", extra={"deleted_counts": result})
                return result

            return await run_leased(
                self.store, "memory:" + cid, self.sdk.config.agent.lease_ttl, cleanup
            )

        return await run_leased(
            self.store, "run:" + cid, self.sdk.config.agent.lease_ttl, operation
        )

    async def _collect(self, cid: str) -> int:
        entries = await self.store.call(
            lambda c: [dict(row) for row in c.execute(
                select(s.archive_gc.c.key, s.archive_gc.c.store).where(
                    s.archive_gc.c.conversation_id == cid)).mappings()],
            write=False,
        )
        removed = 0
        for entry in entries:
            key, store = entry["key"], entry["store"]

            def inspect(conn: Connection, key: str = key, store: str = store) -> bool:
                row = conn.execute(
                    select(s.archive_gc).where(
                        s.archive_gc.c.key == key, s.archive_gc.c.store == store
                    ).with_for_update()
                ).first()
                if row is None:
                    return False
                if store == "attachments":
                    references = conn.scalar(
                        select(func.count())
                        .select_from(s.attachments)
                        .where(s.attachments.c.key == key)
                    )
                else:
                    references = conn.scalar(
                        select(func.count())
                        .select_from(s.archive_segments)
                        .where(s.archive_segments.c.key == key)
                    )
                if references:
                    # Removing the intent in this transaction lets a concurrent final
                    # owner insert its own intent after removing the last reference.
                    conn.execute(delete(s.archive_gc).where(
                        s.archive_gc.c.key == key, s.archive_gc.c.store == store))
                    return False
                return True

            if await self.store.call(inspect):
                blobs = (self.sdk.attachment_store.blobs if store == "attachments"
                         else self.sdk.archive.reader.blobs)
                try:
                    await asyncio.to_thread(blobs.delete, key)
                except Exception:
                    raise ArchiveUnavailable("Archive cleanup is pending") from None
                def forget(conn: Connection, key: str = key, store: str = store) -> None:
                    conn.execute(delete(s.archive_gc).where(
                        s.archive_gc.c.key == key, s.archive_gc.c.store == store))
                await self.store.call(forget)
                removed += 1
        return removed

    async def retry_deletions(self) -> None:
        ids = await self.store.call(
            lambda c: list(
                c.scalars(
                    select(s.conversations.c.id)
                    .where(s.conversations.c.status == "deleting")
                    .limit(_DELETE_RETRY_BATCH)
                )
            ),
            write=False,
        )
        for cid in ids:
            try:
                await self.delete(cid)
            except Exception as exc:
                logger.warning(
                    "conversation_delete_retry_failed", extra={"error_type": type(exc).__name__}
                )

    async def fork(
        self,
        source: str,
        target: str,
        through: int | None,
        owner_id: str,
        expected_owner: str | None = None,
    ) -> JSON:
        validate_owner_id(owner_id)
        if not target or len(target) > 128 or target == source:
            raise ValueError("Fork requires a distinct ID of 1..128 characters")

        async def operation(lease: Lease) -> JSON:
            conversation = await self.store.conversation(source)
            if expected_owner is not None and not hmac.compare_digest(
                conversation["owner_id"].encode(), expected_owner.encode()
            ):
                raise UnknownConversation(source)
            if conversation["status"] == "deleting":
                raise PendingRun("Conversation deletion is in progress")
            boundary = through if through is not None else conversation["next_message_id"] - 1
            archived_until = min(boundary, conversation["archived_until"])
            if boundary <= archived_until:
                # The boundary lies in cold history. Everything at or before a summary
                # boundary is a clean boundary by construction, but a boundary *inside*
                # the summarized prefix is only checkable when the single segment that
                # contains it is read; loading every colder segment is unnecessary.
                def segment_start(conn: Connection) -> int:
                    return int(conn.scalar(select(s.archive_segments.c.first_id).where(
                        s.archive_segments.c.conversation_id == source,
                        s.archive_segments.c.stream == "messages",
                        s.archive_segments.c.first_id <= boundary,
                        s.archive_segments.c.last_id >= boundary,
                    )) or max(1, boundary))
                start = await self.store.call(segment_start, write=False)
                messages = await self.store.read_messages(source, start, boundary)
            else:
                messages = await self.store.read_messages(
                    source, archived_until + 1, boundary)
            unfinished = set(
                await self.store.call(
                    lambda c: list(
                        c.scalars(
                            select(s.runs.c.id).where(
                                s.runs.c.conversation_id == source,
                                s.runs.c.status.not_in(TERMINAL_RUN_STATES),
                            )
                        )
                    ),
                    write=False,
                )
            )
            valid = [0]
            pending: set[str] = set()
            incomplete = False
            for message in messages:
                incomplete |= message.run_id in unfinished
                pending.update(call["id"] for call in message.tool_calls)
                if message.tool_call_id:
                    pending.discard(message.tool_call_id)
                if not pending and not incomplete:
                    valid.append(message.id)
            if boundary not in valid:
                nearest = min(valid, key=lambda n: (abs(boundary - n), n))
                raise ValueError(f"Unclean fork boundary; nearest valid boundary is {nearest}")

            def commit(conn: Connection) -> JSON:
                self.store._assert_scope(conn, lease, source)
                existing = (
                    conn.execute(select(s.conversations).where(s.conversations.c.id == target))
                    .mappings()
                    .first()
                )
                if existing:
                    if existing["owner_id"] != owner_id:
                        raise UnknownConversation(target)
                    raise ValueError("Fork destination already exists")
                values = {
                    k: conversation[k] for k in ("system_prompt", "history_search", "context")
                }
                values.update(
                    id=target,
                    owner_id=owner_id,
                    archive_namespace=uuid4().hex,
                    next_message_id=boundary + 1,
                    created_at=self.store._now(conn),
                )
                # INSERT conflict is resolved without disclosing another owner's ID.
                inserted = conn.execute(self.store._insert_ignore(s.conversations, values)).rowcount
                if not inserted:
                    other = conn.scalar(
                        select(s.conversations.c.owner_id).where(s.conversations.c.id == target)
                    )
                    if other != owner_id:
                        raise UnknownConversation(target)
                    raise ValueError("Fork destination already exists")
                manifests = conn.execute(
                    select(s.archive_segments).where(
                        s.archive_segments.c.conversation_id == source,
                        s.archive_segments.c.stream == "messages",
                        s.archive_segments.c.first_id <= archived_until,
                    )
                ).mappings()
                for manifest in manifests:
                    clone = dict(manifest)
                    clone.update(
                        conversation_id=target,
                        last_id=min(boundary, manifest["last_id"]),
                        clear_run_ids=True,
                    )
                    clone["row_count"] = clone["last_id"] - clone["first_id"] + 1
                    conn.execute(insert(s.archive_segments).values(**clone))
                for message in messages:
                    if archived_until < message.id <= boundary:
                        conn.execute(
                            insert(s.messages).values(
                                **{**asdict(message), "conversation_id": target, "run_id": None}
                            )
                        )
                # Attachment rows point at their blob key, so a fork reuses the source
                # blob and deletion only removes it when no row in any conversation
                # references that key.
                for attachment in conn.execute(select(s.attachments).where(
                        s.attachments.c.conversation_id == source)).mappings():
                    clone = dict(attachment)
                    clone["conversation_id"] = target
                    conn.execute(insert(s.attachments).values(**clone))
                summary_map: dict[str, str] = {}
                latest = None
                summary_until = 0
                for summary in conn.execute(
                    select(s.summaries)
                    .where(
                        s.summaries.c.conversation_id == source,
                        s.summaries.c.through_id <= boundary,
                    )
                    .order_by(s.summaries.c.through_id, s.summaries.c.created_at)
                ).mappings():
                    attempt = dict(
                        conn.execute(
                            select(s.summary_attempts).where(
                                s.summary_attempts.c.id == summary["attempt_id"]
                            )
                        )
                        .mappings()
                        .one()
                    )
                    attempt.update(id=str(uuid4()), conversation_id=target)
                    conn.execute(insert(s.summary_attempts).values(**attempt))
                    clone = dict(summary)
                    latest = str(uuid4())
                    summary_map[summary["id"]] = latest
                    clone.update(
                        id=latest,
                        conversation_id=target,
                        attempt_id=attempt["id"],
                        previous_id=summary_map.get(summary["previous_id"]),
                    )
                    conn.execute(insert(s.summaries).values(**clone))
                    summary_until = summary["through_id"]
                if conversation["summary_id"] in summary_map:
                    latest = summary_map[conversation["summary_id"]]
                    summary_until = conversation["summary_until"]
                conn.execute(
                    update(s.conversations)
                    .where(s.conversations.c.id == target)
                    .values(
                        summary_id=latest,
                        summary_until=summary_until,
                        archived_until=archived_until,
                    )
                )
                for checkpoint in conn.execute(
                    select(s.context_checkpoints).where(
                        s.context_checkpoints.c.conversation_id == source,
                        s.context_checkpoints.c.summary_through <= summary_until,
                    )
                ).mappings():
                    clone = dict(checkpoint)
                    clone.update(
                        conversation_id=target, summary_id=summary_map.get(clone["summary_id"])
                    )
                    conn.execute(insert(s.context_checkpoints).values(**clone))
                chunks = [
                    Chunk(
                        **{
                            key: row[key]
                            for key in (
                                "message_id",
                                "channel",
                                "ordinal",
                                "start_char",
                                "end_char",
                                "text",
                            )
                        },
                        id=str(uuid4()),
                        conversation_id=target,
                    )
                    for row in conn.execute(
                        select(s.chunks).where(
                            s.chunks.c.conversation_id == source,
                            s.chunks.c.active.is_(True),
                            s.chunks.c.message_id <= boundary,
                        )
                    ).mappings()
                ]
                self.store._stage_chunks(
                    conn, target, chunks, self.sdk.config.memory.max_chunks_per_conversation
                )
                event = self.store._event(
                    conn,
                    target,
                    "conversation.forked",
                    {"source_id": source, "through_message_id": boundary},
                    None,
                )
                return {"conversation_id": target, "through_message_id": boundary, "event": event}

            result = await self.store.call(commit)
            await self.sdk.events_bus.notify(result.pop("event"))
            return result

        # The source lease is released when this returns. Reconciling the target index
        # must not hold the source conversation hostage: it uses its own memory lease.
        result = await run_leased(
            self.store, "run:" + source, self.sdk.config.agent.lease_ttl, operation
        )
        await self.sdk.memory.reconcile(target)
        return result
