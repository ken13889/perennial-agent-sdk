"""Immutable cold history; manifests and watermarks commit together in SQL."""

from __future__ import annotations

import asyncio
import copy
import gzip
import hashlib
import json
import logging
import time
from collections import OrderedDict
from typing import TYPE_CHECKING, Any

from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import NoResultFound

from . import history, isolation, telemetry
from . import schema as s
from .blobstores import BlobStore
from .config import ArchiveConfig
from .errors import ArchiveUnavailable, ConversationBusy
from .leases import run_leased
from .types import JSON, Lease

if TYPE_CHECKING:
    from .store import Store

logger = logging.getLogger("continuum_agent")


def archivable_until(conn: Connection, conversation: Any) -> int:
    """The last position of a conversation whose history may go to cold storage: the end
    of what the second-last summary covers. What only the current summary covers stays
    hot, because hosts still show it right after a compaction and a refinement of the
    current summary reads it back."""
    current, previous = s.summaries.alias("current_summary"), s.summaries.alias("previous_summary")
    found = conn.scalar(select(previous.c.through_id).select_from(
        current.join(previous, previous.c.id == current.c.previous_id)).where(
        current.c.id == conversation["summary_id"]))
    return int(found or 0)


def _kept_until() -> Any:
    """:func:`archivable_until` as a correlated SQL expression over ``conversations``."""
    current, previous = s.summaries.alias("current_summary"), s.summaries.alias("previous_summary")
    return func.coalesce(select(previous.c.through_id).select_from(
        current.join(previous, previous.c.id == current.c.previous_id)).where(
        current.c.id == s.conversations.c.summary_id).scalar_subquery(), 0)


def beat_texts(conn: Connection, timeline_id: str, first: int, last: int) -> list[JSON]:
    """The text of the beats at positions ``first..last``: what an archive segment keeps
    of them. A beat's parts (file descriptors, data) stay hot; only its text moves. The
    parts are copied too, as the layout the text is read back with."""
    b = s.timeline_beats
    return [{"seq": int(r["seq"]), "parts": r["parts"], "text": r["text"]} for r in conn.execute(
        select(b.c.seq, b.c.parts, b.c.text).where(b.c.timeline_id == timeline_id, b.c.seq.between(first, last),
                                        b.c.text != "").order_by(b.c.seq)).mappings()]


def encode_segment(cid: str, stream: str, rows: list[JSON], tools: list[JSON],
                   beats: list[JSON] | None = None) -> bytes:
    values = [
        {
            "format": 1,
            "conversation_id": cid,
            "stream": stream,
            "first_id": rows[0]["id"],
            "last_id": rows[-1]["id"],
        }
    ]
    values.extend({"type": stream, "row": row} for row in rows)
    values.extend({"type": "tool_executions", "row": row} for row in tools)
    values.extend({"type": "beats", "row": row} for row in beats or [])
    return gzip.compress(
        (
            "\n".join(
                json.dumps(value, ensure_ascii=False, separators=(",", ":")) for value in values
            )
            + "\n"
        ).encode(),
        mtime=0,
    )


class ArchiveReader:
    def __init__(self, blobs: BlobStore, cache_max_bytes: int = 64 * 1024 * 1024) -> None:
        self.blobs = blobs
        self.capacity = cache_max_bytes
        # Cached records are immutable: callers copy the rows they return instead of
        # deep-copying the whole segment. A decoded 8 MiB segment is much larger than
        # its compressed form, so bounding by segment count did not bound memory.
        self.cache: OrderedDict[
            tuple[str, str, int], tuple[str, tuple[JSON, ...], int]
        ] = OrderedDict()
        self._cache_bytes = 0

    async def load(self, manifest: JSON) -> list[JSON]:
        cache_key = (manifest["conversation_id"], manifest["stream"], manifest["first_id"])
        cached = self.cache.get(cache_key)
        if cached is not None and cached[0] == manifest["sha256"]:
            self.cache.move_to_end(cache_key)
            return list(cached[1])
        try:
            data = await asyncio.to_thread(self.blobs.get, manifest["key"])
            if hashlib.sha256(data).hexdigest() != manifest["sha256"]:
                raise ValueError("Checksum mismatch")

            def decode() -> tuple[list[JSON], int]:
                raw = gzip.decompress(data)
                lines = raw.decode().splitlines()
                header = json.loads(lines[0])
                if header["format"] != 1 or header["stream"] != manifest["stream"]:
                    raise ValueError("Unsupported segment")
                records: list[JSON] = [json.loads(line) for line in lines[1:]]
                rows = [r["row"] for r in records if r["type"] == manifest["stream"]]
                expected = list(range(header["first_id"], header["last_id"] + 1))
                if [r["id"] for r in rows] != expected:
                    raise ValueError("Incomplete segment")
                return records, len(raw)

            records, decoded_bytes = await asyncio.to_thread(decode)
        except Exception as exc:
            logger.warning("archive_segment_unavailable", extra={
                "error_type": type(exc).__name__,
                "key_digest": hashlib.sha256(manifest["key"].encode()).hexdigest()[:16],
            })
            raise ArchiveUnavailable("History archive is unavailable or corrupt") from None
        frozen = tuple(records)
        # A segment larger than the whole cache is served uncached rather than evicting
        # every other entry for something that cannot fit.
        if self.capacity and decoded_bytes <= self.capacity:
            previous = self.cache.pop(cache_key, None)
            if previous is not None:
                self._cache_bytes -= previous[2]
            self.cache[cache_key] = (manifest["sha256"], frozen, decoded_bytes)
            self._cache_bytes += decoded_bytes
            while self._cache_bytes > self.capacity and self.cache:
                _, (_, _, evicted) = self.cache.popitem(last=False)
                self._cache_bytes -= evicted
        return list(frozen)

    async def rows(
        self, manifests: list[JSON], cid: str, stream: str, start: int, end: int
    ) -> list[JSON]:
        rows: list[JSON] = []
        for manifest in manifests:
            for record in await self.load(manifest):
                if record["type"] != stream:
                    continue
                source = record["row"]
                if max(start, manifest["first_id"]) <= source["id"] <= min(
                    end, manifest["last_id"]
                ):
                    # Copy only the rows actually returned, and copy them deeply: a
                    # shallow copy would share nested values (tool_calls, raw) with the
                    # cached record, so a caller mutating one would corrupt later reads.
                    row = copy.deepcopy(source)
                    row["conversation_id"] = cid
                    if manifest.get("clear_run_ids") and stream == "messages":
                        row["run_id"] = None
                    rows.append(row)
        expected = list(range(start, end + 1))
        if [row["id"] for row in rows] != expected:
            raise ArchiveUnavailable("History archive has an incomplete manifest")
        return rows


class ArchiveRepository:
    def __init__(
        self, store: Store, reader: ArchiveReader, config: ArchiveConfig, ttl: float
    ) -> None:
        self.store, self.reader, self.config, self.ttl = store, reader, config, ttl
        # Rotates between sweeps so a conversation that is persistently busy or failing
        # cannot starve every conversation ordered after it.
        self.cursor = ""

    def candidate(
        self, conn: Connection, cid: str, stream: str
    ) -> tuple[JSON, list[JSON], list[JSON]]:
        conversation = dict(
            conn.execute(select(s.conversations).where(s.conversations.c.id == cid))
            .mappings()
            .one()
        )
        watermark = "archived_until" if stream == "messages" else "events_archived_until"
        start = conversation[watermark] + 1
        cutoff = self.store._now(conn) - self.config.cold_after_days * 86400
        stop = (
            archivable_until(conn, conversation)
            if stream == "messages"
            else conversation["next_event_id"] - 1
        )
        if conversation["status"] == "deleting":
            stop = 0
        if stream == "messages":
            referenced: list[int] = []
            tools = (
                conn.execute(
                    select(s.tool_executions).where(s.tool_executions.c.conversation_id == cid)
                )
                .mappings()
                .all()
            )
            job_keys = set(
                conn.scalars(
                    select(s.async_jobs.c.execution_key).where(
                        s.async_jobs.c.conversation_id == cid
                    )
                )
            )
            waiting = set(
                conn.scalars(
                    select(s.tool_continuations.c.execution_key).where(
                        s.tool_continuations.c.conversation_id == cid,
                        s.tool_continuations.c.state.in_(["waiting", "submitted"]),
                    )
                )
            )
            for tool in tools:
                if (
                    tool["status"] != "completed"
                    or tool["key"] in job_keys
                    or tool["key"] in waiting
                ):
                    referenced.append(tool["assistant_message_id"])
                    if tool["result_message_id"] is not None:
                        referenced.append(tool["result_message_id"])
            for ref_table, column in [
                (s.async_jobs, "transcript_message_id"),
                (s.async_job_deliveries, "message_id"),
            ]:
                referenced.extend(
                    conn.scalars(
                        select(ref_table.c[column]).where(
                            ref_table.c.conversation_id == cid, ref_table.c[column].is_not(None)
                        )
                    )
                )
            if referenced:
                stop = min(stop, min(referenced) - 1)
            # A beat that is still pending can change; it stays hot with all after it.
            pending = conn.scalar(select(func.min(s.timeline_beats.c.seq)).where(
                s.timeline_beats.c.timeline_id == conversation["timeline_id"],
                s.timeline_beats.c.seq >= start, s.timeline_beats.c.state == "pending"))
            if pending is not None:
                stop = min(stop, int(pending) - 1)
        else:
            unfinished = select(s.runs.c.id).where(
                s.runs.c.conversation_id == cid,
                s.runs.c.status.not_in(["completed", "cancelled"]),
            )
            boundaries = [
                conn.scalar(
                    select(func.min(s.events.c.id)).where(
                        s.events.c.conversation_id == cid, s.events.c.run_id.in_(unfinished)
                    )
                ),
                conn.scalar(
                    select(func.min(s.async_job_outbox.c.event_id)).where(
                        s.async_job_outbox.c.conversation_id == cid,
                        s.async_job_outbox.c.published_at.is_(None),
                    )
                ),
            ]
            for boundary in boundaries:
                if boundary is not None:
                    stop = min(stop, boundary - 1)
        rows: list[JSON] = []
        if stream == "messages":
            # The model's view of each position (beat and run item together).
            found = history.rows(conn, conversation_id=cid, timeline_id=conversation["timeline_id"], start=start,
                                 stop=min(stop, start + self.config.segment_max_messages - 1))
        else:
            found = [dict(row) for row in conn.execute(
                select(s.events)
                .where(s.events.c.conversation_id == cid, s.events.c.id >= start, s.events.c.id <= stop)
                .order_by(s.events.c.id)
                .limit(self.config.segment_max_messages)
            ).mappings()]
        for row in found:
            if row["created_at"] > cutoff or row["id"] != start + len(rows):
                break
            rows.append(row)
        journals = []
        if rows and stream == "messages":
            journals = [
                dict(row)
                for row in conn.execute(
                    select(s.tool_executions).where(
                        s.tool_executions.c.conversation_id == cid,
                        s.tool_executions.c.assistant_message_id.between(start, rows[-1]["id"]),
                    )
                ).mappings()
            ]
        return conversation, rows, journals

    async def archive(self, cid: str, stream: str, *, dry_run: bool = False) -> JSON | None:
        async def work(lease: Lease) -> JSON | None:
            def read(conn: Connection) -> tuple[JSON, list[JSON], list[JSON], list[JSON]]:
                conversation, rows, tools = self.candidate(conn, cid, stream)
                beats = beat_texts(conn, conversation["timeline_id"], rows[0]["id"], rows[-1]["id"])                     if rows and stream == "messages" else []
                return conversation, rows, tools, beats
            conversation, rows, tools, all_beats = await self.store.call(read, write=False)
            if not rows:
                return None
            while rows:
                tools = [t for t in tools if t["assistant_message_id"] <= rows[-1]["id"]]
                beats = [b for b in all_beats if b["seq"] <= rows[-1]["id"]]
                data = await asyncio.to_thread(encode_segment, cid, stream, rows, tools, beats)
                if len(data) <= self.config.segment_max_bytes:
                    break
                if len(rows) == 1:
                    # A single row cannot be split. Refusing it left the prefix blocked
                    # forever with no user-visible signal, so it is archived alone as an
                    # oversized segment. Only identifiers and sizes are logged.
                    logger.warning("archive_segment_oversized", extra={
                        "conversation_id": cid, "stream": stream,
                        "first_id": rows[0]["id"], "last_id": rows[0]["id"],
                        "bytes": len(data), "limit_bytes": self.config.segment_max_bytes,
                    })
                    break
                rows = rows[: len(rows) // 2]
            if not rows:
                return None
            first, last = rows[0]["id"], rows[-1]["id"]
            result = {
                "conversation_id": cid,
                "stream": stream,
                "first_id": first,
                "last_id": last,
                "bytes": len(data),
            }
            if dry_run:
                return result
            namespace = hashlib.sha256(
                (cid + ":" + conversation["archive_namespace"]).encode()
            ).hexdigest()[:32]
            key = f"{namespace}/{stream}/{first}.jsonl.gz"
            digest = hashlib.sha256(data).hexdigest()
            try:
                await asyncio.to_thread(self.reader.blobs.put, key, data)
                verified = await asyncio.to_thread(self.reader.blobs.get, key)
                if hashlib.sha256(verified).hexdigest() != digest:
                    raise ValueError("Checksum mismatch")
            except Exception as exc:
                logger.warning("archive_write_failed", extra={
                    "error_type": type(exc).__name__,
                    "key_digest": hashlib.sha256(key.encode()).hexdigest()[:16],
                })
                raise ArchiveUnavailable(
                    "History archive could not be written or verified"
                ) from None

            def commit(conn: Connection) -> bool:
                conn.execute(select(s.conversations.c.id).where(s.conversations.c.id == cid).with_for_update())
                self.store._assert_scope(conn, lease, cid)
                current, fresh, journals = self.candidate(conn, cid, stream)
                if (
                    current["archive_namespace"] != conversation["archive_namespace"]
                    or fresh[: len(rows)] != rows
                ):
                    return False
                if (
                    stream == "messages"
                    and ([t for t in journals if t["assistant_message_id"] <= last] != tools
                         or beat_texts(conn, current["timeline_id"], first, last) != beats)
                ):
                    return False
                conn.execute(
                    insert(s.archive_segments).values(
                        conversation_id=cid,
                        stream=stream,
                        first_id=first,
                        last_id=last,
                        key=key,
                        sha256=digest,
                        byte_size=len(data),
                        row_count=len(rows),
                        created_at=self.store._now(conn),
                    )
                )
                if stream == "messages":
                    conn.execute(
                        delete(s.tool_executions).where(
                            s.tool_executions.c.conversation_id == cid,
                            s.tool_executions.c.assistant_message_id.between(first, last),
                        )
                    )
                if stream == "messages":
                    # The run detail and the beats' text move to the segment. A beat keeps
                    # its row and parts, so it is still listed and its files still count;
                    # reads take its text back from the segment (Timelines restores it).
                    conn.execute(delete(s.run_items).where(
                        s.run_items.c.timeline_id == current["timeline_id"],
                        s.run_items.c.seq.between(first, last)))
                    conn.execute(update(s.timeline_beats).where(
                        s.timeline_beats.c.timeline_id == current["timeline_id"],
                        s.timeline_beats.c.seq.between(first, last)).values(text=""))
                else:
                    conn.execute(delete(s.events).where(
                        s.events.c.conversation_id == cid, s.events.c.id.between(first, last)))
                watermark = "archived_until" if stream == "messages" else "events_archived_until"
                conn.execute(
                    update(s.conversations)
                    .where(s.conversations.c.id == cid)
                    .values(**{watermark: last})
                )
                self.store._event(
                    conn,
                    cid,
                    "history.archived",
                    {k: v for k, v in result.items() if k != "conversation_id"},
                    None,
                )
                return True

            committed = await self.store.call(commit)
            if committed:
                telemetry.count("archive.segments", stream=stream)
                telemetry.count("archive.bytes", len(data), stream=stream)
            return result if committed else None

        try:
            return await run_leased(self.store, "run:" + cid, self.ttl, work)
        except ConversationBusy:
            return None

    @staticmethod
    def eligible_candidates(conn: Connection, cutoff: float,
                            after: str | None = None, *, predicate: Any = None) -> list[str]:
        """Conversations with at least one potentially eligible row.

        Selection happens without a lease: taking the run lease merely to discover that
        nothing is eligible made a user's ``run()`` fail with ``ConversationBusy`` during
        a sweep. The exact reference/boundary checks still happen under the lease.
        """
        items, events = s.run_items, s.events
        message_ready = select(1).where(
            items.c.timeline_id == s.conversations.c.timeline_id,
            items.c.seq > s.conversations.c.archived_until,
            items.c.seq <= _kept_until(),
            items.c.created_at <= cutoff,
        ).exists()
        event_ready = select(1).where(
            events.c.conversation_id == s.conversations.c.id,
            events.c.id > s.conversations.c.events_archived_until,
            events.c.id <= s.conversations.c.next_event_id - 1,
            events.c.created_at <= cutoff,
        ).exists()
        statement = select(s.conversations.c.id).where(
            s.conversations.c.status != "deleting",
            or_(message_ready, event_ready),
        )
        if predicate is not None:
            statement = statement.where(predicate)
        if after:
            statement = statement.where(s.conversations.c.id > after)
        return list(conn.scalars(statement.order_by(s.conversations.c.id)))

    async def _eligible(self, cid: str, stream: str) -> bool:
        """Whether ``candidate`` would produce rows, checked without a lease."""
        def check(conn: Connection) -> bool:
            try:
                _, rows, _ = self.candidate(conn, cid, stream)
            except NoResultFound:
                return False
            return bool(rows)
        return await self.store.call(check, write=False)

    @telemetry.traced('agent.archive.sweep', fields=('conversation_id',))
    async def sweep(
        self, conversation_id: str | None = None, *, dry_run: bool = False
    ) -> list[JSON]:
        deadline = time.monotonic() + self.config.sweep_budget_seconds
        if conversation_id is None:
            def query(conn: Connection, after: str | None) -> list[str]:
                cutoff = self.store._now(conn) - self.config.cold_after_days * 86400
                return self.eligible_candidates(conn, cutoff, after, predicate=isolation.clause(self.store))
            # Resume after the last conversation processed previously, then wrap around
            # to the ones before the cursor in the same sweep. Without the wrap-around a
            # conversation that became eligible at a lower ID waited a full interval.
            ids = await self.store.call(
                lambda conn: query(conn, self.cursor or None), write=False)
            if self.cursor:
                wrapped = await self.store.call(lambda conn: query(conn, None), write=False)
                ids += [cid for cid in wrapped if cid <= self.cursor]
        else:
            ids = [conversation_id]
        results: list[JSON] = []
        visited: str | None = None
        seen: set[str] = set()
        for cid in ids:
            if time.monotonic() >= deadline:
                break
            if cid in seen:
                continue
            seen.add(cid)
            visited = cid
            try:
                for stream in ("messages", "events"):
                    # Keep going while this conversation has eligible segments, so a
                    # backlog drains several segments per sweep instead of one per
                    # interval.
                    while time.monotonic() < deadline and await self._eligible(cid, stream):
                        result = await self.archive(cid, stream, dry_run=dry_run)
                        if not result:
                            break
                        results.append(result)
                        if dry_run:
                            break
            except Exception as exc:
                # One conversation's blob or manifest failure must not stop the sweep;
                # the rotating cursor moves past it so it cannot starve the rest.
                logger.warning("archive_sweep_conversation_failed", extra={
                    "conversation_id": cid, "error_type": type(exc).__name__})
        # A dry run inspects without committing, so it must not advance the rotation.
        if conversation_id is None and visited is not None and not dry_run:
            self.cursor = visited
        return results

    async def stats(self, cid: str) -> JSON:
        return await self.store.call(
            lambda c: {
                "segments": c.scalar(
                    select(func.count())
                    .select_from(s.archive_segments)
                    .where(s.archive_segments.c.conversation_id == cid)
                )
            },
            write=False,
        )
