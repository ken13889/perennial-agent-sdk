"""Owner-scoped, encrypted files: the one registry for every file a conversation holds.

:class:`Files` works with only a :class:`Store` and a blob store, so a host that keeps its
conversations in timelines can store uploads, voice notes and images without running an
:class:`AgentSDK`. The SDK uses the same service for run attachments.

* Bytes are sealed at rest (:mod:`perennial_agent.blobcrypt`); the stored name is keyed,
  so the storage provider can neither read a file nor test whether a known one is there.
* The same bytes of one owner are stored once; every upload still gets its own file id.
* Each step is a short transaction; the blob is written with no transaction open.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from .async_utils import blocking
from .attachments import classify, clean_name, owner_prefix, spool
from .blobcrypt import EncryptedBlobStore, Keyring
from .blobstores import BlobStore, select_attachment_store
from .errors import ConfigurationError
from .scopes import validate_owner_id
from .types import JSON

if TYPE_CHECKING:
    from .config import AttachmentConfig, SDKConfig
    from .store import Store

# Checks a spooled upload before it is stored: (declared media type, path, size) ->
# the media type to store. Raise ValueError to refuse the file.
_FILE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
logger = logging.getLogger("perennial_agent")

Validator = Callable[[str, str, int], Awaitable[str] | str]

_SIGNATURES: tuple[tuple[bytes, int, str], ...] = (
    (b"\x89PNG\r\n\x1a\n", 0, "image/png"),
    (b"\xff\xd8\xff", 0, "image/jpeg"),
    (b"GIF87a", 0, "image/gif"),
    (b"GIF89a", 0, "image/gif"),
    (b"%PDF-", 0, "application/pdf"),
    (b"OggS", 0, "audio/ogg"),
    (b"fLaC", 0, "audio/flac"),
    (b"ID3", 0, "audio/mpeg"),
    (b"\x1aE\xdf\xa3", 0, "audio/webm"),
)


def sniff(head: bytes) -> str | None:
    """The media type the first bytes of a file prove, for common formats only."""
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if head[4:8] == b"ftyp":
        return "audio/mp4" if head[8:12] in {b"M4A ", b"M4B "} else "video/mp4"
    for signature, offset, media_type in _SIGNATURES:
        if head[offset:offset + len(signature)] == signature:
            return media_type
    return None


def intake_media_type(declared: str | None, head: bytes) -> str:
    """The media type to store. A declared type is kept unless it is missing or generic
    and the content proves a better one, or the content contradicts a declared image,
    audio or PDF type (a renamed file is stored as what it is)."""
    declared = (declared or "").split(";", 1)[0].strip().lower() or "application/octet-stream"
    found = sniff(head)
    if found is None:
        return declared
    if declared in {"application/octet-stream", "binary/octet-stream"}:
        return found
    family, found_family = declared.split("/", 1)[0], found.split("/", 1)[0]
    if family not in {"image", "audio", "video"} and declared != "application/pdf":
        return declared
    if found == declared or (family == "audio" and found_family in {"audio", "video"}):
        return declared      # audio containers have many names (audio/x-m4a, audio/aac, ...)
    return found


class Files:
    """Encrypted file storage for many owners. Use :meth:`as_owner` per request."""

    def __init__(self, store: Store, blobs: EncryptedBlobStore, config: AttachmentConfig, *,
                 validator: Validator | None = None) -> None:
        if not isinstance(blobs, EncryptedBlobStore):
            raise ConfigurationError("Files are stored only through an EncryptedBlobStore")
        self.store = store
        self.blobs = blobs
        self.config = config
        self.validator = validator

    @classmethod
    def open(cls, store: Store, config: SDKConfig, *, keyring: Keyring | None = None,
             inner: BlobStore | None = None, validator: Validator | None = None) -> Files:
        """The deployment's file storage: the attachment backend chosen by the environment
        (``PERENNIAL_ATTACHMENTS_BACKEND``) sealed with ``PERENNIAL_BLOB_KEYS``."""
        blobs = EncryptedBlobStore(inner if inner is not None else select_attachment_store(
            config.attachments.directory), keyring or Keyring.from_env())
        return cls(store, blobs, config.attachments, validator=validator)

    @property
    def keyring(self) -> Keyring:
        return self.blobs.keyring

    def as_owner(self, owner_id: str) -> OwnerFiles:
        return OwnerFiles(self, validate_owner_id(owner_id))

    async def owner_of(self, file_id: str) -> str | None:
        """The owner of a stored file, or None. For a host that authorizes its users
        itself and addresses files by id alone; read the file through :meth:`as_owner`."""
        from sqlalchemy import select

        from . import schema as s
        if not isinstance(file_id, str) or not _FILE_ID.match(file_id):
            return None
        return await self.store.call(lambda conn: conn.scalar(select(s.files.c.owner_id).where(
            s.files.c.id == file_id, s.files.c.state == "ready")), write=False)

    # The derivation worker's FileStore: media of a timeline part, by owner and file id.
    async def read(self, owner_id: str, ref: str) -> bytes:
        return await self.as_owner(owner_id).read(ref)

    async def upload(self, owner_id: str, data: bytes, *, media_type: str, filename: str | None) -> str:
        return str((await self.as_owner(owner_id).upload(data, media_type=media_type, filename=filename))["id"])

    # ---------------------------------------------------------------- writing
    async def store_upload(self, owner_id: str, *, media_type: str, filename: str | None, purpose: str,
                           data: bytes | None = None, path: str | None = None,
                           sha256: str | None = None, byte_size: int | None = None,
                           file_id: str | None = None, created_at: float | None = None) -> JSON:
        """Spool, check, classify, store and register one uploaded file.

        1. Insert a ``pending`` row (the quota check happens here, under a per-owner
           lock) so cleanup already sees a reference for this key.
        2. Seal and write the blob outside any transaction. Writing it twice is harmless.
        3. Mark the row ``ready``. A pending row is invisible to readers.
        """
        config = self.config
        if not config.enabled:
            raise ConfigurationError("File uploads are disabled; enable config.attachments")
        temporary: str | None = None
        try:
            if sha256 is None or byte_size is None:
                if data is None:
                    assert path is not None
                    size = await asyncio.to_thread(os.path.getsize, path)
                else:
                    size = len(data)
                if size > config.max_bytes_per_file:
                    raise ValueError(f"A file may be at most {config.max_bytes_per_file} bytes")
                def remove_spool(result: tuple[str, str, int]) -> None:
                    Path(result[0]).unlink(missing_ok=True)
                spooled: tuple[str, str, int] = await blocking(
                    spool, data, path, config.max_bytes_per_file,
                    on_cancel=remove_spool)
                temporary, sha256, byte_size = spooled
                source = temporary
            else:
                assert path is not None
                source = path
            assert source is not None and sha256 is not None and byte_size is not None
            if int(byte_size) > config.max_bytes_per_file:
                raise ValueError(f"A file may be at most {config.max_bytes_per_file} bytes")
            if config.max_total_bytes_per_owner is not None:
                # A cheap rejection before any work; the authoritative check runs in
                # the insert transaction below.
                existing = await self.store.owner_total_bytes(owner_id)
                if existing + int(byte_size) > config.max_total_bytes_per_owner:
                    raise ValueError("The owner's total upload quota would be exceeded")
            head = await blocking(_head, source)
            media_type = intake_media_type(media_type, head)
            if self.validator is not None:
                checked = self.validator(media_type, str(source), int(byte_size))
                media_type = await checked if asyncio.iscoroutine(checked) else checked  # type: ignore[assignment]
                if not isinstance(media_type, str) or not media_type:
                    raise ValueError("The file validator returned no media type")
            kind = await blocking(classify, media_type, source, config)
            key = self.keyring.blob_name(owner_prefix(owner_id), sha256)
            row = await self.store.create_pending_file(
                owner_id=owner_id, kind=kind, media_type=media_type,
                filename=clean_name(filename), purpose=purpose, sha256=sha256, key=key,
                byte_size=int(byte_size), max_total_bytes=config.max_total_bytes_per_owner,
                file_id=file_id)
            from .blob_lifecycle import write_pending

            async def ready() -> None:
                marked = (await self.store.mark_file_ready(row["id"]) if created_at is None else
                          await self.store.mark_file_ready(row["id"], created_at=created_at))
                if not marked:
                    raise RuntimeError("File upload reservation expired; retry the upload.")

            async def discard() -> None:
                discarded = await self._discard_uploads([row["id"]], expected_key=key)
                if row["id"] not in discarded:
                    await self._discard_unreserved(row)
            await write_pending(write=lambda: self.blobs.put_file(key, source), ready=ready, discard=discard)
            return {**row, "state": "ready", "created_at": created_at if created_at is not None else row["created_at"]}
        finally:
            if temporary is not None:
                await asyncio.to_thread(Path(temporary).unlink, missing_ok=True)

    async def remove_if_unreferenced(self, key: str) -> bool:
        """Delete one blob when no file row references it, atomically per key."""
        from . import schema as s
        from .blob_lifecycle import remove_unreferenced
        try:
            return await remove_unreferenced(self.store, self.blobs, s.files, key)
        except Exception:
            return False

    async def sweep_stale_uploads(self, limit: int = 100) -> int:
        """Collect pending rows left behind by a crash, after the configured grace."""
        rows = await self.store.stale_pending_files(self.config.pending_grace_seconds, limit=limit)
        removed = 0
        for row in rows:
            try:
                removed += int(await self._collect_pending(row["id"], row["key"], stale=True))
            except Exception as exc:
                logger.warning("file_cleanup_pending", extra={"error_type": type(exc).__name__})
        return removed

    async def _collect_pending(self, file_id: str, key: str, *, stale: bool = False) -> bool:
        from . import schema as s

        def collect(conn):
            row = conn.execute(select(s.files).where(s.files.c.id == file_id,
                s.files.c.key == key, s.files.c.state == "pending").with_for_update()).mappings().first()
            if row is None or (stale and row["created_at"] > self.store._now(conn) - self.config.pending_grace_seconds):
                return False
            referenced = any(conn.scalar(select(table.c.file_id).where(
                table.c.file_id == file_id).limit(1)) is not None
                for table in (s.run_request_files, s.response_input_files, s.attachments))
            if referenced:
                return False
            if conn.scalar(select(s.files.c.id).where(s.files.c.key == key,
                                                       s.files.c.id != file_id).limit(1)) is None:
                self.blobs.delete(key)
            conn.execute(delete(s.files).where(s.files.c.id == file_id))
            return True
        return await self.store.blob_guard(key, collect)

    async def _discard_unreserved(self, row: JSON) -> None:
        from . import schema as s

        def reserve(conn):
            if conn.scalar(select(s.files.c.id).where(s.files.c.key == row["key"]).limit(1)) is not None:
                return None
            return self.store.create_file_row(
                conn, owner_id=row["owner_id"], kind=row["kind"], media_type=row["media_type"],
                filename=row["filename"], purpose=row["purpose"], sha256=row["sha256"],
                key=row["key"], byte_size=row["byte_size"],
                created_at=self.store._now(conn) - self.config.pending_grace_seconds)["id"]
        file_id = await self.store.blob_guard(row["key"], reserve)
        if file_id is not None:
            await self._collect_pending(file_id, row["key"])

    async def _discard_uploads(self, file_ids: list[str], *, expected_key: str | None = None) -> set[str]:
        from . import schema as s

        def find(conn):
            query = select(s.files.c.id, s.files.c.key).where(s.files.c.id.in_(file_ids))
            if expected_key is not None:
                query = query.where(s.files.c.key == expected_key)
            return [dict(row) for row in conn.execute(query).mappings()]
        rows = await self.store.call(find, write=False)
        for row in rows:
            def mark(conn, file_id=row["id"], key=row["key"]):
                current = conn.execute(select(s.files.c.id).where(
                    s.files.c.id == file_id, s.files.c.key == key).with_for_update()).first()
                if current is None or any(conn.scalar(select(table.c.file_id).where(
                        table.c.file_id == file_id).limit(1)) is not None
                        for table in (s.run_request_files, s.response_input_files, s.attachments)):
                    return False
                conn.execute(update(s.files).where(s.files.c.id == file_id).values(
                    state="pending", created_at=self.store._now(conn) - self.config.pending_grace_seconds))
                return True
            if await self.store.blob_guard(row["key"], mark):
                try:
                    await self._collect_pending(row["id"], row["key"])
                except Exception as exc:
                    logger.warning("file_cleanup_pending", extra={"error_type": type(exc).__name__})
        return {row["id"] for row in rows}

    # ---------------------------------------------------------------- reading
    async def _row(self, owner_id: str, file_id: str) -> JSON:
        row = await self.store.get_file(file_id, owner_id)
        if row is None:
            raise LookupError("Unknown file")
        return row

    async def read_row(self, row: JSON) -> bytes:
        import hashlib

        from .attachments import AttachmentUnavailable
        try:
            data = await asyncio.to_thread(self.blobs.get, row["key"])
        except Exception as exc:
            raise AttachmentUnavailable("Stored file is unavailable") from exc
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            raise AttachmentUnavailable("Stored file failed its integrity check")
        return data

    async def stream_row(self, row: JSON, *, start: int = 0, chunk_size: int = 256 * 1024) -> AsyncIterator[bytes]:
        iterator = iter(self.blobs.iter_bytes(row["key"], chunk_size=chunk_size, start=start))
        done = object()

        def step() -> object:
            return next(iterator, done)
        while True:
            chunk = await asyncio.to_thread(step)
            if chunk is done:
                return
            yield chunk  # type: ignore[misc]


def _head(path: str) -> bytes:
    with open(path, "rb") as source:
        return source.read(16)


class OwnerFiles:
    """File operations authorized against one owner. Another owner's file is
    indistinguishable from one that does not exist."""

    def __init__(self, files: Files, owner_id: str) -> None:
        self._f = files
        self.owner_id = owner_id

    async def upload(self, data: bytes | None = None, *, path: str | None = None, media_type: str,
                     filename: str | None = None, purpose: str = "user_data") -> JSON:
        """Store bytes or a file on disk. The media type is checked against the content."""
        if (data is None) == (path is None):
            raise ValueError("Give exactly one of data or path")
        return await self._f.store_upload(self.owner_id, media_type=media_type, filename=filename,
                                          purpose=purpose, data=data, path=path)

    async def adopt(self, data: bytes, *, file_id: str, media_type: str, filename: str | None = None,
                    created_at: float | None = None, purpose: str = "user_data") -> JSON:
        """Store a file that already has an id elsewhere, keeping that id (and its creation
        time): for moving an existing record into the SDK without rewriting references.
        The same checks as :meth:`upload` apply. Raises ValueError for an id that is not
        ``[A-Za-z0-9_-]{1,64}`` or already taken."""
        if not isinstance(file_id, str) or not _FILE_ID.match(file_id):
            raise ValueError("Invalid file id")
        try:
            return await self._f.store_upload(self.owner_id, media_type=media_type, filename=filename,
                                              purpose=purpose, data=data, file_id=file_id,
                                              created_at=created_at)
        except IntegrityError:
            raise ValueError("The file id is already taken") from None

    async def get(self, file_id: str) -> JSON:
        return await self._f._row(self.owner_id, file_id)

    async def read(self, file_id: str) -> bytes:
        return await self._f.read_row(await self.get(file_id))

    async def stream(self, file_id: str, *, start: int = 0, chunk_size: int = 256 * 1024) -> AsyncIterator[bytes]:
        """The file's bytes from ``start``, decrypted and verified chunk by chunk (for
        HTTP range requests and large downloads)."""
        row = await self.get(file_id)
        if start < 0 or start > int(row["byte_size"]):
            raise ValueError("Range start is outside the file")
        async for chunk in self._f.stream_row(row, start=start, chunk_size=chunk_size):
            yield chunk

    async def list(self, *, limit: int = 20, after: str | None = None, order: str = "desc") -> list[JSON]:
        if order not in {"desc", "asc"}:
            raise ValueError("order must be desc or asc")
        try:
            return await self._f.store.list_files(self.owner_id, limit=max(1, min(int(limit), 100)),
                                                  after=after, order=order)
        except KeyError:
            raise LookupError("Unknown file") from None


__all__ = ["Files", "OwnerFiles", "Validator", "intake_media_type", "sniff"]
