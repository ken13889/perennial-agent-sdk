"""User-turn attachment validation, blob storage, and rendering.

Two boundaries are enforced here and nowhere else:

* The SDK never fetches a URL. The host passes bytes; a host with a URL downloads it
  itself. This is the server-side request-forgery boundary.
* Bytes and base64 never enter a token counter, an event, a hook snapshot, the search
  index, or a log. The model receives an image only when its endpoint declares the
  ``image`` modality; every other case degrades to a text placeholder.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import re
from collections import OrderedDict
from dataclasses import dataclass

from .archive import BlobStore
from .config import AttachmentConfig
from .errors import ConfigurationError
from .types import JSON, Attachment, Message

_TEXT_TYPES = frozenset({"application/json", "application/xml", "application/yaml"})
_IMAGE_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "image/webp": (b"RIFF",),
}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class AttachmentUnavailable(Exception):
    """A stored attachment's blob is missing or corrupt.

    The run pauses instead of silently sending the turn without the file: a model that
    cannot see an attached image must be told so, not asked to guess its contents.
    """


@dataclass(frozen=True, slots=True)
class LoadedAttachment:
    id: str
    kind: str
    media_type: str
    name: str | None
    data: bytes

    @property
    def byte_size(self) -> int:
        return len(self.data)


@dataclass(frozen=True, slots=True)
class PreparedAttachment:
    id: str
    kind: str
    media_type: str
    name: str | None
    byte_size: int
    sha256: str
    key: str


def _clean_name(name: str | None) -> str | None:
    if name is None:
        return None
    cleaned = _CONTROL.sub("", name.replace("\\", "/").rsplit("/", 1)[-1]).strip()
    return cleaned[:200] or None


def classify(media_type: str, data: bytes, config: AttachmentConfig) -> str:
    """Confirm the declared type from content and return the kind."""
    lowered = media_type.split(";", 1)[0].strip().lower()
    if lowered in _IMAGE_SIGNATURES:
        if lowered == "image/webp":
            if not (data[:4] == b"RIFF" and data[8:12] == b"WEBP"):
                raise ValueError(f"Attachment content does not match media type {media_type}")
        elif not any(data.startswith(signature) for signature in _IMAGE_SIGNATURES[lowered]):
            raise ValueError(f"Attachment content does not match media type {media_type}")
        return "image"
    if lowered == "application/pdf":
        if not data.startswith(b"%PDF-"):
            raise ValueError("Attachment content is not a PDF")
        return "document"
    if lowered.startswith("text/") or lowered in _TEXT_TYPES:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("Attachment is not valid UTF-8 text") from exc
        if len(text) > config.max_text_chars:
            raise ValueError(
                f"Text attachment is longer than {config.max_text_chars} characters")
        return "text"
    raise ValueError(f"Unsupported attachment media type: {media_type}")


def validate(attachments: list[Attachment], config: AttachmentConfig) -> list[tuple[str, str, str | None, bytes, str]]:
    """Validate a whole message's attachments before anything is stored.

    Returns ``(kind, media_type, name, raw_bytes, sha256)`` per attachment. Nothing is
    written until the whole message passes, so a bad file cannot leave partial state.
    """
    if not attachments:
        return []
    if not config.enabled:
        raise ConfigurationError(
            "Attachments are disabled; enable SDKConfig.attachments before sending files")
    if len(attachments) > config.max_files_per_message:
        raise ValueError(
            f"A message may carry at most {config.max_files_per_message} attachments")
    total = 0
    prepared = []
    for attachment in attachments:
        if len(attachment.data) > config.max_bytes_per_file:
            raise ValueError(
                f"Attachment exceeds the {config.max_bytes_per_file}-byte per-file limit")
        total += len(attachment.data)
        kind = classify(attachment.media_type, attachment.data, config)
        prepared.append((kind, attachment.media_type, _clean_name(attachment.name),
                         attachment.data, hashlib.sha256(attachment.data).hexdigest()))
    if total > config.max_bytes_per_message:
        raise ValueError(
            f"A message may carry at most {config.max_bytes_per_message} attachment bytes")
    return prepared


def blob_key(conversation_id: str, archive_namespace: str, sha256: str) -> str:
    """A deterministic key derived only from stored values, never from caller input."""
    prefix = hashlib.sha256(
        (conversation_id + ":" + archive_namespace).encode()).hexdigest()[:32]
    return f"{prefix}/{sha256}"


class AttachmentStore:
    """Bounded, SHA-verified blob access for user-turn attachments."""

    def __init__(self, blobs: BlobStore, config: AttachmentConfig) -> None:
        self.blobs = blobs
        self.config = config
        # Verified bytes only, keyed by blob key. Metadata (name, media type, kind) is
        # never cached: two owners may store identical bytes under different names, and
        # serving one owner's name to another would leak display metadata.
        self._cache: OrderedDict[str, bytes] = OrderedDict()
        self._cache_bytes = 0

    async def prepare(self, conversation_id: str, archive_namespace: str,
                      attachments: list[Attachment],
                      ) -> list[PreparedAttachment]:
        validated = validate(attachments, self.config)
        prepared: list[PreparedAttachment] = []
        for kind, media_type, name, data, digest in validated:
            key = blob_key(conversation_id, archive_namespace, digest)
            await asyncio.to_thread(self.blobs.put, key, data)
            stored = await asyncio.to_thread(self.blobs.get, key)
            if hashlib.sha256(stored).hexdigest() != digest:
                raise AttachmentUnavailable("Stored attachment failed its integrity check")
            prepared.append(PreparedAttachment(
                id="att_" + digest[:24], kind=kind, media_type=media_type,
                name=name, byte_size=len(data), sha256=digest, key=key))
        # The same file sent twice in one message is one row and one blob.
        unique: OrderedDict[str, PreparedAttachment] = OrderedDict()
        for item in prepared:
            unique.setdefault(item.id, item)
        return list(unique.values())

    async def load(self, conversation_id: str, archive_namespace: str,
                   rows: list[JSON]) -> dict[str, LoadedAttachment]:
        loaded: dict[str, LoadedAttachment] = {}
        for row in rows:
            identifier = row["id"]
            key = row.get("key") or blob_key(
                conversation_id, archive_namespace, row["sha256"])
            data = self._cache.get(key)
            if data is not None:
                self._cache.move_to_end(key)
            else:
                try:
                    data = await asyncio.to_thread(self.blobs.get, key)
                except Exception as exc:
                    raise AttachmentUnavailable(
                        f"Attachment {identifier} is unavailable") from exc
                if hashlib.sha256(data).hexdigest() != row["sha256"]:
                    raise AttachmentUnavailable(
                        f"Attachment {identifier} failed its integrity check")
                self._put_cache(key, data)
            # Built from this caller's own row on every load, never from cache metadata.
            loaded[identifier] = LoadedAttachment(
                identifier, row["kind"], row["media_type"], row.get("name"), data)
        return loaded

    def _put_cache(self, key: str, data: bytes) -> None:
        size = len(data)
        if size > self.config.cache_max_bytes:
            return
        while self._cache and self._cache_bytes + size > self.config.cache_max_bytes:
            _, evicted = self._cache.popitem(last=False)
            self._cache_bytes -= len(evicted)
        self._cache[key] = data
        self._cache_bytes += size


def placeholder(item: LoadedAttachment) -> str:
    label = f' "{item.name}"' if item.name else ""
    return (f"[attachment {item.id}: {item.media_type}{label}, {item.byte_size} bytes — "
            "not viewable by this model]")


def message_parts(message: Message, loaded: dict[str, LoadedAttachment],
                  modalities: frozenset[str]) -> list[JSON] | None:
    """Render a message with attachments, or ``None`` when it has none.

    The text part always comes first. A text attachment is inlined as text for every
    endpoint. An image or document becomes a structured part only when the endpoint
    declares the modality; otherwise a placeholder is sent, never an error.
    """
    if not message.attachments:
        return None
    parts: list[JSON] = []
    if message.content:
        parts.append({"type": "text", "text": message.content})
    for identifier in message.attachments:
        item = loaded.get(identifier)
        if item is None:
            # A missing row is an integrity problem, not a reason to silently drop the
            # turn: the caller's loader raises before this point in normal operation.
            parts.append({"type": "text", "text": f"[attachment {identifier}: unavailable]"})
            continue
        if item.kind == "text":
            try:
                text = item.data.decode("utf-8")
            except UnicodeDecodeError:
                parts.append({"type": "text", "text": placeholder(item)})
                continue
            parts.append({"type": "text", "text": (
                f"[attachment {item.id}: {item.media_type}"
                + (f' "{item.name}"' if item.name else "") + "]\n" + text)})
            continue
        if item.kind == "image" and "image" in modalities:
            encoded = base64.b64encode(item.data).decode("ascii")
            parts.append({"type": "image_url", "image_url": {
                "url": f"data:{item.media_type};base64,{encoded}"}})
            continue
        if item.kind == "document" and "document" in modalities:
            encoded = base64.b64encode(item.data).decode("ascii")
            parts.append({"type": "file", "file": {
                "filename": item.name or item.id,
                "file_data": f"data:{item.media_type};base64,{encoded}"}})
            continue
        parts.append({"type": "text", "text": placeholder(item)})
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
