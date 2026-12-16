"""The one-time pass that seals blobs written before encryption at rest (revision 25).

An upgraded database records ``sdk_state.blobs_sealed_at = NULL`` when it already holds
files, tool results or archive segments. The SDK refuses to start until this pass has
sealed every one of them, so nothing ever reads plaintext blobs at run time.

* File blobs move to keyed names (``owner/v1-<hmac>``): the old names held the content
  digest. Each move writes the sealed copy, repoints the rows, then removes the old blob.
* Tool results and archive segments are sealed in place (an atomic replace).
* Every step can be repeated: a blob that is already sealed is only verified. Stop the
  SDK processes first; run ``perennial-agent manage seal-blobs`` until it reports done.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy import select, update

from . import schema as s
from .blobcrypt import BlobIntegrityError, EncryptedBlobStore, is_sealed
from .errors import ConfigurationError

if TYPE_CHECKING:
    from .store import Store

logger = logging.getLogger("perennial_agent.sealing")


@dataclass
class SealReport:
    files: int = 0
    tool_results: int = 0
    archive_segments: int = 0
    already_sealed: int = 0
    missing: list[str] = field(default_factory=list)
    sealed_at: float | None = None

    def as_dict(self) -> dict[str, object]:
        return {"files": self.files, "tool_results": self.tool_results,
                "archive_segments": self.archive_segments, "already_sealed": self.already_sealed,
                "missing": len(self.missing), "missing_keys": self.missing,
                "done": self.sealed_at is not None}


async def blobs_sealed(store: Store) -> bool:
    return await store.call(lambda conn: conn.scalar(
        select(s.sdk_state.c.blobs_sealed_at).where(s.sdk_state.c.id == 1)) is not None, write=False)


async def require_sealed(store: Store) -> None:
    if not await blobs_sealed(store):
        raise ConfigurationError(
            "This database holds blobs written before encryption at rest. Stop every SDK process, "
            "set PERENNIAL_BLOB_KEYS, and run `perennial-agent manage seal-blobs` once.")


def _head(inner, key: str) -> bytes:
    for piece in inner.iter_bytes(key, chunk_size=64, start=0):
        return piece
    return b""


def _copy_to_temporary(inner, key: str) -> tuple[str, str]:
    fd, temporary = tempfile.mkstemp()
    digest = hashlib.sha256()
    try:
        with os.fdopen(fd, "wb") as output:
            for piece in inner.iter_bytes(key, chunk_size=1024 * 1024):
                digest.update(piece)
                output.write(piece)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return temporary, digest.hexdigest()


def _verify(sealed: EncryptedBlobStore, key: str) -> None:
    for _ in sealed.iter_bytes(key, chunk_size=1024 * 1024):
        pass


async def seal_blobs(store: Store, *, attachments: EncryptedBlobStore, archive: EncryptedBlobStore,
                     accept_missing: bool = False) -> SealReport:
    """Seal every blob the database references, then record ``blobs_sealed_at``."""
    report = SealReport()
    if await blobs_sealed(store):
        report.sealed_at = 0.0
        return report
    inner = attachments.inner

    # Files: one move per distinct key; rows sharing a key share the blob.
    keys = await store.call(lambda conn: [tuple(r) for r in conn.execute(
        select(s.files.c.key, s.files.c.sha256).distinct())], write=False)
    for key, sha256 in keys:
        prefix = key.rsplit("/", 1)[0] if "/" in key else ""
        target = attachments.keyring.blob_name(prefix, sha256)
        try:
            head = await asyncio.to_thread(_head, inner, key)
        except Exception:
            report.missing.append(key)
            continue
        if is_sealed(head):
            await asyncio.to_thread(_verify, attachments, key)
            report.already_sealed += 1
            continue
        temporary, digest = await asyncio.to_thread(_copy_to_temporary, inner, key)
        try:
            if digest != sha256:
                raise BlobIntegrityError(f"A stored file does not match its recorded digest ({key[:12]}…)")
            await asyncio.to_thread(attachments.put_file, target, temporary)
        finally:
            await asyncio.to_thread(Path(temporary).unlink, missing_ok=True)
        def repoint(conn, old: str = key, new: str = target) -> None:
            conn.execute(update(s.files).where(s.files.c.key == old).values(key=new))
        await store.call(repoint)
        if target != key:
            await asyncio.to_thread(inner.delete, key)
        report.files += 1

    async def in_place(table, blobs: EncryptedBlobStore) -> int:
        count = 0
        names = await store.call(lambda conn: [r[0] for r in conn.execute(select(table.c.key).distinct())],
                                 write=False)
        for key in names:
            try:
                head = await asyncio.to_thread(_head, blobs.inner, key)
            except Exception:
                report.missing.append(key)
                continue
            if is_sealed(head):
                await asyncio.to_thread(_verify, blobs, key)
                report.already_sealed += 1
                continue
            temporary, _ = await asyncio.to_thread(_copy_to_temporary, blobs.inner, key)
            try:
                await asyncio.to_thread(blobs.put_file, key, temporary)
            finally:
                await asyncio.to_thread(Path(temporary).unlink, missing_ok=True)
            count += 1
        return count

    report.tool_results = await in_place(s.tool_results, attachments)
    report.archive_segments = await in_place(s.archive_segments, archive)

    if report.missing:
        logger.warning("seal_blobs_missing", extra={"count": len(report.missing)})
        if not accept_missing:
            return report

    def finish(conn) -> float:
        now = store._now(conn)
        conn.execute(update(s.sdk_state).where(s.sdk_state.c.id == 1).values(blobs_sealed_at=now))
        return now
    report.sealed_at = await store.call(finish)
    return report
