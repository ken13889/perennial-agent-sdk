"""Immutable cold history; manifests and watermarks commit together in SQL."""

from __future__ import annotations

import asyncio
import copy
import gzip
import hashlib
import json
import logging
import os
import tempfile
import time
from collections import OrderedDict
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

from sqlalchemy import delete, func, insert, or_, select, update
from sqlalchemy.engine import Connection
from sqlalchemy.exc import NoResultFound

from . import schema as s
from . import telemetry
from .config import ArchiveConfig
from .errors import ArchiveUnavailable, ConversationBusy
from .leases import run_leased
from .types import JSON, Lease

if TYPE_CHECKING:
    from .store import Store

logger = logging.getLogger("continuum_agent")


class BlobStore(Protocol):
    """Opaque byte storage shared by cold archive segments and attachments.

    A store must reject keys that escape its root and must be safe to call from the
    event loop's worker threads (the filesystem implementation fsyncs before replace).
    """

    def put(self, key: str, data: bytes) -> None: ...
    def get(self, key: str) -> bytes: ...
    def delete(self, key: str) -> None: ...


def _private(path: Path) -> None:
    if os.name != "nt":
        path.chmod(0o700 if path.is_dir() else 0o600)
        return
    import ctypes
    from ctypes import wintypes

    security = ctypes.WinDLL("advapi32", use_last_error=True)
    descriptor = wintypes.LPVOID()
    convert = security.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.LPVOID),
        ctypes.POINTER(wintypes.DWORD),
    ]
    apply = security.SetFileSecurityW
    apply.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID]
    # Protected owner-only ACLs prevent inherited broad permissions on new segments.
    if not convert("D:P(A;;FA;;;OW)", 1, ctypes.byref(descriptor), None):
        raise OSError("Cannot create private archive permissions")
    try:
        if not apply(str(path), 0x80000004, descriptor):
            raise OSError("Cannot set private archive permissions")
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [wintypes.LPVOID]
        free(descriptor)


class FilesystemArchiveStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if not key or path == self.root or not path.is_relative_to(self.root):
            raise ValueError("Archive key escapes root")
        return path

    def put(self, key: str, data: bytes) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        _private(path.parent)
        fd, temporary = tempfile.mkstemp(dir=path.parent)
        try:
            _private(Path(temporary))
            with os.fdopen(fd, "wb") as output:
                fd = -1
                output.write(data)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            if os.name != "nt":
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if fd >= 0:
                os.close(fd)
            Path(temporary).unlink(missing_ok=True)

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


def encode_segment(cid: str, stream: str, rows: list[JSON], tools: list[JSON]) -> bytes:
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
        table = s.messages if stream == "messages" else s.events
        stop = (
            conversation["summary_until"]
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
        for row in conn.execute(
            select(table)
            .where(table.c.conversation_id == cid, table.c.id >= start, table.c.id <= stop)
            .order_by(table.c.id)
            .limit(self.config.segment_max_messages)
        ).mappings():
            if row["created_at"] > cutoff or row["id"] != start + len(rows):
                break
            rows.append(dict(row))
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
            conversation, rows, tools = await self.store.call(
                lambda c: self.candidate(c, cid, stream), write=False
            )
            if not rows:
                return None
            while rows:
                tools = [t for t in tools if t["assistant_message_id"] <= rows[-1]["id"]]
                data = await asyncio.to_thread(encode_segment, cid, stream, rows, tools)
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
                    and [t for t in journals if t["assistant_message_id"] <= last] != tools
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
                table = s.messages if stream == "messages" else s.events
                conn.execute(
                    delete(table).where(
                        table.c.conversation_id == cid, table.c.id.between(first, last)
                    )
                )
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
                            after: str | None = None) -> list[str]:
        """Conversations with at least one potentially eligible row.

        Selection happens without a lease: taking the run lease merely to discover that
        nothing is eligible made a user's ``run()`` fail with ``ConversationBusy`` during
        a sweep. The exact reference/boundary checks still happen under the lease.
        """
        messages, events = s.messages, s.events
        message_ready = select(1).where(
            messages.c.conversation_id == s.conversations.c.id,
            messages.c.id > s.conversations.c.archived_until,
            messages.c.id <= s.conversations.c.summary_until,
            messages.c.created_at <= cutoff,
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
                return self.eligible_candidates(conn, cutoff, after)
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
