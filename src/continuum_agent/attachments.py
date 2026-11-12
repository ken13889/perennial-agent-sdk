"""File validation, owner-scoped storage, classification and rendering.

Two boundaries are enforced here and nowhere else:

* The SDK never fetches a URL. The host passes bytes; a host with a URL downloads it
  itself. This is the server-side request-forgery boundary.
* Bytes and base64 never enter a token counter, an event, a hook snapshot, the search
  index, or a log. The model receives an image only when its endpoint declares the
  ``image`` modality; every other case degrades to a text notice or a handler note.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from .blobstores import BlobStore
from .config import AttachmentConfig
from .types import JSON, ExecutionIdentity, Message

_TEXT_TYPES = frozenset({"application/json", "application/xml", "application/yaml"})
_IMAGE_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": (b"RIFF",),
}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class AttachmentUnavailable(Exception):
    """A stored file's blob is missing or corrupt.

    The run pauses instead of silently sending the turn without the file: a model that
    cannot see an attached image must be told so, not asked to guess its contents.
    """


@dataclass(frozen=True, slots=True)
class AttachmentContext:
    """Metadata plus on-demand byte access handed to an ``attachment_handler``."""

    file_id: str
    filename: str | None
    media_type: str
    kind: str
    byte_size: int
    sha256: str
    owner_id: str
    conversation_id: str
    run_id: str
    identity: ExecutionIdentity | None
    read: Callable[[], Awaitable[bytes]]
    stream: Callable[[], AsyncIterator[bytes]]


AttachmentHandler = Callable[[AttachmentContext], Awaitable[str | None]]


@dataclass(frozen=True, slots=True)
class LoadedFile:
    id: str
    kind: str
    media_type: str
    filename: str | None
    # ``None`` means the bytes were deliberately not loaded: the selected endpoint will
    # not receive this file's content, so only its metadata and note are needed.
    data: bytes | None
    note: str | None = None
    byte_size: int = 0

    def __post_init__(self) -> None:
        if not self.byte_size and self.data is not None:
            object.__setattr__(self, "byte_size", len(self.data))


def clean_name(name: str | None) -> str | None:
    """Client-supplied display name. Never used in a storage key."""
    if name is None:
        return None
    cleaned = _CONTROL.sub("", name.replace("\\", "/").rsplit("/", 1)[-1]).strip()
    return cleaned[:200] or None


def owner_prefix(owner_id: str) -> str:
    return hashlib.sha256(owner_id.encode()).hexdigest()[:32]


def blob_key(owner_id: str, sha256: str) -> str:
    """A deterministic key derived only from stored values, never from caller input."""
    return f"{owner_prefix(owner_id)}/{sha256}"


def classify(media_type: str, path: str | Path, config: AttachmentConfig) -> str:
    """Return the kind from content; never reject on type."""
    lowered = media_type.split(";", 1)[0].strip().lower()
    size = os.path.getsize(path)
    with open(path, "rb") as source:
        head = source.read(16)
        if lowered in _IMAGE_SIGNATURES:
            if lowered == "image/webp":
                if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                    return "image"
            elif any(head.startswith(signature) for signature in _IMAGE_SIGNATURES[lowered]):
                return "image"
        if lowered == "application/pdf" and head.startswith(b"%PDF-"):
            return "document"
        if lowered.startswith("text/") or lowered in _TEXT_TYPES:
            # A text file is inlined only when it is genuinely valid UTF-8 and within
            # the configured character budget. Otherwise it is stored as "other".
            if size > config.max_text_chars * 4 + 1:
                return "other"
            source.seek(0)
            try:
                text = source.read().decode("utf-8")
            except UnicodeDecodeError:
                return "other"
            if len(text) > config.max_text_chars:
                return "other"
            return "text"
    return "other"


def spool(data: bytes | None, path: str | Path | None) -> tuple[str, str, int]:
    """Copy content to a temporary file while hashing it.

    Returns ``(temporary_path, sha256, byte_size)``. The caller owns deletion.
    """
    fd, temporary = tempfile.mkstemp()
    digest = hashlib.sha256()
    size = 0
    try:
        with os.fdopen(fd, "wb") as output:
            if data is not None:
                digest.update(data)
                size = len(data)
                output.write(data)
            else:
                assert path is not None
                with open(path, "rb") as source:
                    while True:
                        chunk = source.read(1024 * 1024)
                        if not chunk:
                            break
                        digest.update(chunk)
                        size += len(chunk)
                        output.write(chunk)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return temporary, digest.hexdigest(), size


class FileStore:
    """Owner-scoped file blobs. Rows are created by the store inside a transaction."""

    def __init__(self, blobs: BlobStore, config: AttachmentConfig) -> None:
        self.blobs = blobs
        self.config = config
        # An upload writes the blob before its row exists, and deletion removes a blob
        # after observing no rows. Without a per-key mutex, a concurrent upload and
        # deletion of the same bytes can leave a row whose blob was just removed.
        self._locks: dict[str, asyncio.Lock] = {}

    def lock(self, key: str) -> asyncio.Lock:
        """The process-wide mutex for one blob key.

        Serializes the write-blob-then-insert-row and row-check-then-delete-blob
        sequences. This is process-local; a multi-process deployment additionally
        relies on the object store's atomic put and on deletion being an operator
        action.
        """
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    async def store(self, owner_id: str, sha256: str, temporary: str) -> str:
        """Store spooled bytes. Returns the blob key. Integrity is verified on read."""
        key = blob_key(owner_id, sha256)
        await asyncio.to_thread(self.blobs.put_file, key, temporary)
        return key

    async def read(self, key: str, sha256: str) -> bytes:
        try:
            data = await asyncio.to_thread(self.blobs.get, key)
        except Exception as exc:
            raise AttachmentUnavailable("Stored file is unavailable") from exc
        if hashlib.sha256(data).hexdigest() != sha256:
            raise AttachmentUnavailable("Stored file failed its integrity check")
        return data

    async def iter_bytes(self, key: str, chunk_size: int = 1024 * 1024) -> AsyncIterator[bytes]:
        iterator = iter(self.blobs.iter_bytes(key, chunk_size))
        sentinel = object()

        def step() -> object:
            try:
                return next(iterator)
            except StopIteration:
                return sentinel

        while True:
            chunk = await asyncio.to_thread(step)
            if chunk is sentinel:
                return
            yield chunk  # type: ignore[misc]


def default_notice(identifier: str, filename: str | None, media_type: str, size: int) -> str:
    name = filename or "unnamed"
    return (f'[file {identifier} "{name}" ({media_type}, {size}) was uploaded and is stored. '
            "It cannot be read in this conversation: no tool is available to open this "
            "file type.]")


def message_parts(message: Message, loaded: dict[str, LoadedFile],
                  modalities: frozenset[str]) -> list[JSON] | None:
    """Render a message with attachments, or ``None`` when it has none."""
    if not message.attachments:
        return None
    parts: list[JSON] = []
    if message.content:
        parts.append({"type": "text", "text": message.content})
    for identifier in message.attachments:
        item = loaded.get(identifier)
        if item is None:
            parts.append({"type": "text", "text": f"[file {identifier}: unavailable]"})
            continue
        if item.kind == "text" and item.data is not None:
            try:
                text = item.data.decode("utf-8")
            except UnicodeDecodeError:
                parts.append({"type": "text", "text": item.note or default_notice(
                    item.id, item.filename, item.media_type, item.byte_size)})
                continue
            parts.append({"type": "text", "text": (
                f"[file {item.id}: {item.media_type}"
                + (f' "{item.filename}"' if item.filename else "") + "]\n" + text)})
            continue
        if item.kind == "image" and "image" in modalities and item.data is not None:
            encoded = base64.b64encode(item.data).decode("ascii")
            parts.append({"type": "image_url", "image_url": {
                "url": f"data:{item.media_type};base64,{encoded}"}})
            continue
        if item.kind == "document" and "document" in modalities and item.data is not None:
            encoded = base64.b64encode(item.data).decode("ascii")
            parts.append({"type": "file", "file": {
                "filename": item.filename or item.id,
                "file_data": f"data:{item.media_type};base64,{encoded}"}})
            continue
        parts.append({"type": "text", "text": item.note or default_notice(
            item.id, item.filename, item.media_type, item.byte_size)})
    return parts


def counting_view(prompt: list[JSON]) -> list[JSON]:
    """Replace image/document parts with text placeholders for token counting.

    Base64 image data is millions of bytes; counting it would look like a huge prompt
    and trigger a false overflow. The counting view is also the hook snapshot, so bytes
    never reach an observer.
    """
    view: list[JSON] = []
    for message in prompt:
        content = message.get("content")
        if not isinstance(content, list):
            view.append(message)
            continue
        texts = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                texts.append(str(part.get("text") or ""))
            elif isinstance(part, dict) and part.get("type") == "image_url":
                texts.append("[image attachment]")
            elif isinstance(part, dict) and part.get("type") == "file":
                texts.append("[document attachment]")
        view.append({**message, "content": "\n".join(texts)})
    return view


def token_estimate(prompt: list[JSON], config: AttachmentConfig) -> int:
    """Bounded estimate for image and document parts actually sent."""
    total = 0
    for message in prompt:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for part in content:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "image_url":
                total += config.image_tokens
            elif part.get("type") == "file":
                data_url = str((part.get("file") or {}).get("file_data") or "")
                encoded = "".join(data_url.split(",", 1)[-1].split())
                # Decode length from the base64 text rather than decoding the whole
                # document: the estimate must not allocate a second copy of the bytes.
                padding = len(encoded) - len(encoded.rstrip("="))
                raw_bytes = max(0, (len(encoded) * 3) // 4 - padding)
                total += min((raw_bytes + 3) // 4, config.document_tokens_max)
    return total
