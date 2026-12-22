"""Conversation lifecycle operations with durable, retryable deletion intent."""

from __future__ import annotations

import hmac
import logging
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.engine import Connection

from . import isolation
from . import schema as s
from .errors import ArchiveUnavailable, ConversationHasBranches, PendingRun, UnknownConversation
from .leases import run_leased
from .lifecycle import TERMINAL_RUN_STATES
from .scopes import validate_owner_id
from .types import JSON, TERMINAL_JOB_STATES, ExecutionIdentity, Lease

if TYPE_CHECKING:
    from .sdk import AgentSDK

logger = logging.getLogger("perennial_agent")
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
                    branches = conn.scalar(
                        select(func.count())
                        .select_from(s.conversations)
                        .where(s.conversations.c.parent_id == cid)
                    )
                    if branches:
                        raise ConversationHasBranches(cid, int(branches))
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
                    queued = conn.scalar(select(func.count()).select_from(s.run_requests).where(
                        s.run_requests.c.conversation_id == cid, s.run_requests.c.state == "queued"))
                    if unfinished or jobs or queued:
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
                    result_keys = list(conn.scalars(select(s.tool_results.c.key).where(
                        s.tool_results.c.conversation_id == cid)))
                    for key in result_keys:
                        conn.execute(self.store._insert_ignore(s.archive_gc, {
                            "key": key, "store": "tool_results", "conversation_id": cid,
                            "created_at": self.store._now(conn)}))
                    # Files are owner-level, not conversation-level. Deleting this
                    # conversation removes its links; a file no link references is then
                    # removed, and its blob only when no file row shares the key.
                    candidate_files = list(conn.scalars(
                        select(s.attachments.c.file_id).where(
                            s.attachments.c.conversation_id == cid)))
                    counts = {}
                    # Notes of a conversation without a project die with it. Their versions,
                    # citations and watch rows go with them (ON DELETE CASCADE).
                    counts["notebook_entries"] = conn.execute(delete(s.notebook_entries).where(
                        s.notebook_entries.c.scope == "conversation:" + cid)).rowcount
                    for table in reversed(s.metadata.sorted_tables):
                        if table in (s.conversations, s.archive_gc, s.event_feed):
                            continue
                        predicate = scoped_predicate(table, cid)
                        if predicate is not None:
                            counts[table.name] = conn.execute(
                                delete(table).where(predicate)
                            ).rowcount
                    orphan_ids: list[str] = []
                    # Serialize with concurrent acceptance/reservation before reading
                    # references, rather than discovering a new FK only at DELETE.
                    for file_id in sorted(set(candidate_files)):
                        conn.execute(select(s.files.c.id).where(
                            s.files.c.id == file_id).with_for_update()).first()
                    for file_id in sorted(set(candidate_files)):
                        still_linked = conn.scalar(
                            select(func.count()).select_from(s.attachments).where(
                                s.attachments.c.file_id == file_id))
                        reserved = conn.scalar(select(func.count()).select_from(s.run_request_files).where(
                            s.run_request_files.c.file_id == file_id))
                        staged = conn.scalar(select(func.count()).select_from(s.response_input_files).where(
                            s.response_input_files.c.file_id == file_id))
                        if still_linked or reserved or staged:
                            continue
                        orphan_ids.append(file_id)
                    for file_id in orphan_ids:
                        key = conn.scalar(select(s.files.c.key).where(
                            s.files.c.id == file_id))
                        conn.execute(delete(s.files).where(s.files.c.id == file_id))
                        if key is not None:
                            conn.execute(self.store._insert_ignore(
                                s.archive_gc, {
                                    "key": key, "store": "files",
                                    "conversation_id": cid,
                                    "created_at": self.store._now(conn)}))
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

            def collect(conn: Connection, key: str = key, store: str = store) -> bool:
                row = conn.execute(
                    select(s.archive_gc).where(
                        s.archive_gc.c.key == key, s.archive_gc.c.store == store
                    ).with_for_update()
                ).first()
                if row is None:
                    return False
                if store in {"files", "tool_results"}:
                    table = s.files if store == "files" else s.tool_results
                    references = conn.scalar(
                        select(func.count())
                        .select_from(table)
                        .where(table.c.key == key)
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
                blobs = (self.sdk.attachment_store.blobs if store in {"files", "tool_results"}
                         else self.sdk.archive.reader.blobs)
                try:
                    blobs.delete(key)
                except Exception:
                    raise ArchiveUnavailable("Archive cleanup is pending") from None
                conn.execute(delete(s.archive_gc).where(
                    s.archive_gc.c.key == key, s.archive_gc.c.store == store))
                return True

            if store in {"files", "tool_results"}:
                # The upload path writes a blob inside the same database-level key
                # lock, so a concurrent upload of the same bytes in another process
                # cannot insert a row between this check and the delete.
                removed += int(await self.store.blob_guard(key, collect))
            elif await self.store.call(collect):
                removed += 1
        return removed

    async def retry_deletions(self) -> None:
        ids = await self.store.call(
            lambda c: list(
                c.scalars(
                    select(s.conversations.c.id)
                    .where(s.conversations.c.status == "deleting", isolation.clause(self.store))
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
        expected_owner: str | None = None,
        identity: ExecutionIdentity | None = None,
    ) -> JSON:
        """Create a branch. Despite the historical name, no history is copied.

        The new conversation points at the ancestor that owns the branch-point message;
        inherited history is read through the lineage. No parent run lease is taken:
        everything at or below the branch point is immutable.
        """
        if not target or len(target) > 128 or target == source:
            raise ValueError("Fork requires a distinct ID of 1..128 characters")
        if expected_owner is not None:
            validate_owner_id(expected_owner)

        def commit(conn: Connection) -> JSON:
            return self.store.create_branch(
                conn, source_id=source, target_id=target, boundary=through,
                expected_owner=expected_owner, require_clean=True,
                context={"identity": identity.to_json()} if identity is not None else None)

        result = await self.store.call(commit)
        event = result.pop("event")
        identity_event = result.pop("_identity_event", None)
        await self.sdk.events_bus.publish([event] + ([identity_event] if identity_event else []))
        return result
