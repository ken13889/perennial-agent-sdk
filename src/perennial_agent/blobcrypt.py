"""Encryption at rest for every blob the SDK stores: files, tool results, archive segments.

Format v1, per blob::

    header  = b"CAE1" | key-id length (1 byte) | key id (ASCII) | salt (16 bytes)
    body    = chunk_0 | chunk_1 | ... | chunk_n      (each: ciphertext + 16-byte tag)

* The blob key (its name in the store) and the header are authenticated with every chunk,
  so a blob cannot be moved to another name or have its key id swapped.
* The blob's data key is HKDF-SHA256(master key, salt). The salt is derived from the
  blob name and the plaintext digest, so the same bytes under the same name always give
  the same ciphertext. Content-addressed writes stay idempotent, and different content
  never reuses a data key.
* Plaintext is cut into 64 KiB chunks. Chunk ``i`` uses the nonce ``i`` (11 bytes, big
  endian) followed by a final-chunk flag, so truncation and reordering are detected and a
  byte range can be read without decrypting the whole blob.

Master keys come from the process environment (``PERENNIAL_BLOB_KEYS`` and
``PERENNIAL_BLOB_KEY_ACTIVE``). They are never stored with the data: losing them makes the
blobs unreadable.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .blobstores import BlobStore
from .errors import ConfigurationError

MAGIC = b"CAE1"
CHUNK = 64 * 1024
TAG = 16
SALT = 16
_KEY_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_MAX_HEADER = len(MAGIC) + 1 + 32 + SALT


# Key-derivation labels of every sealed blob already stored: they keep the SDK's former
# name, because changing them would make existing attachments unreadable.
_SEAL_LABEL = b"continuum-blob-v1"
_NAME_LABEL = b"continuum-blob-names-v1"


class BlobIntegrityError(Exception):
    """A stored blob is not a valid sealed blob for its name and the configured keys."""


@dataclass(frozen=True)
class Keyring:
    """Master keys by id; ``active`` encrypts new blobs, every key can decrypt."""

    keys: dict[str, bytes]
    active: str

    def __post_init__(self) -> None:
        if self.active not in self.keys:
            raise ConfigurationError("The active blob key id is not among the configured keys")
        for key_id, key in self.keys.items():
            if not _KEY_ID.match(key_id):
                raise ConfigurationError("Blob key ids are 1-32 characters of letters, digits, _ and -")
            if len(key) != 32:
                raise ConfigurationError("Each blob key must be 32 bytes")

    @classmethod
    def parse(cls, keys: str, active: str | None = None) -> Keyring:
        """``id:base64url,id2:base64url``; the active id defaults to the first one."""
        parsed: dict[str, bytes] = {}
        for item in (keys or "").split(","):
            item = item.strip()
            if not item:
                continue
            key_id, sep, encoded = item.partition(":")
            if not sep:
                raise ConfigurationError("PERENNIAL_BLOB_KEYS entries are id:base64url-key")
            try:
                parsed[key_id.strip()] = base64.urlsafe_b64decode(encoded.strip() + "=" * (-len(encoded.strip()) % 4))
            except ValueError:
                raise ConfigurationError("A blob key is not valid base64url") from None
        if not parsed:
            raise ConfigurationError(
                "Blob encryption keys are required: set PERENNIAL_BLOB_KEYS (id:base64url 32-byte key)")
        return cls(parsed, (active or "").strip() or next(iter(parsed)))

    @classmethod
    def from_env(cls) -> Keyring:
        return cls.parse(os.getenv("PERENNIAL_BLOB_KEYS", ""), os.getenv("PERENNIAL_BLOB_KEY_ACTIVE"))

    @staticmethod
    def generate_key() -> str:
        """A new random master key in the configuration format (base64url)."""
        return base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip("=")

    def blob_name(self, owner_prefix: str, sha256: str) -> str:
        """The stored name of an owner's file content. Keyed, so the storage provider
        cannot test whether a known file is present; stable for one active key, so the
        same bytes of one owner are stored once."""
        name_key = _hkdf(self.keys[self.active], b"", _NAME_LABEL)
        mac = hmac.new(name_key, f"{owner_prefix}|{sha256}".encode(), hashlib.sha256).hexdigest()
        return f"{owner_prefix}/v1-{mac}"


def _hkdf(master: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt or None, info=info).derive(master)


def _nonce(index: int, last: bool) -> bytes:
    return index.to_bytes(11, "big") + (b"\x01" if last else b"\x00")


def _header(key_id: str, salt: bytes) -> bytes:
    encoded = key_id.encode()
    return MAGIC + bytes([len(encoded)]) + encoded + salt


def _parse_header(raw: bytes) -> tuple[str, bytes, int]:
    if not raw.startswith(MAGIC) or len(raw) < len(MAGIC) + 1:
        raise BlobIntegrityError("Blob is not sealed")
    size = raw[len(MAGIC)]
    end = len(MAGIC) + 1 + size + SALT
    if not 0 < size <= 32 or len(raw) < end:
        raise BlobIntegrityError("Blob header is damaged")
    key_id = raw[len(MAGIC) + 1:len(MAGIC) + 1 + size].decode("ascii", "replace")
    return key_id, raw[end - SALT:end], end


def is_sealed(prefix: bytes) -> bool:
    return prefix.startswith(MAGIC)


class _Sealer:
    def __init__(self, keyring: Keyring, name: str, digest: bytes) -> None:
        master = keyring.keys[keyring.active]
        salt = hmac.new(master, b"salt|" + name.encode() + b"|" + digest, hashlib.sha256).digest()[:SALT]
        self.header = _header(keyring.active, salt)
        self.aead = AESGCM(_hkdf(master, salt, _SEAL_LABEL))
        self.aad = self.header + name.encode()

    def chunk(self, index: int, data: bytes, last: bool) -> bytes:
        return self.aead.encrypt(_nonce(index, last), data, self.aad)


def _opener(keyring: Keyring, name: str, raw_header: bytes) -> tuple[AESGCM, bytes, int]:
    key_id, salt, end = _parse_header(raw_header)
    master = keyring.keys.get(key_id)
    if master is None:
        raise BlobIntegrityError(f"Blob is sealed with unknown key id {key_id!r}")
    return AESGCM(_hkdf(master, salt, _SEAL_LABEL)), raw_header[:end] + name.encode(), end


def seal(keyring: Keyring, name: str, data: bytes) -> bytes:
    sealer = _Sealer(keyring, name, hashlib.sha256(data).digest())
    out = [sealer.header]
    count = max(1, -(-len(data) // CHUNK))
    for index in range(count):
        out.append(sealer.chunk(index, data[index * CHUNK:(index + 1) * CHUNK], index == count - 1))
    return b"".join(out)


def unseal(keyring: Keyring, name: str, blob: bytes) -> bytes:
    aead, aad, at = _opener(keyring, name, blob[:_MAX_HEADER])
    out, index = [], 0
    while True:
        piece = blob[at:at + CHUNK + TAG]
        last = at + len(piece) >= len(blob)
        try:
            out.append(aead.decrypt(_nonce(index, last), piece, aad))
        except InvalidTag:
            raise BlobIntegrityError("Blob failed its integrity check") from None
        if last:
            return b"".join(out)
        at += len(piece)
        index += 1


def _blocks(stream: Iterator[bytes], size: int) -> Iterator[bytes]:
    """Re-cut an arbitrary byte stream into blocks of exactly ``size`` (the last shorter)."""
    buffer = bytearray()
    for piece in stream:
        buffer += piece
        while len(buffer) >= size:
            yield bytes(buffer[:size])
            del buffer[:size]
    if buffer:
        yield bytes(buffer)


class EncryptedBlobStore:
    """A :class:`BlobStore` that seals on write and verifies on read.

    ``inner`` holds only sealed bytes. Reading a blob that is not sealed, sealed for
    another name, truncated or altered raises :class:`BlobIntegrityError`.
    """

    def __init__(self, inner: BlobStore, keyring: Keyring) -> None:
        self.inner = inner
        self.keyring = keyring

    def put(self, key: str, data: bytes) -> None:
        self.inner.put(key, seal(self.keyring, key, data))

    def put_file(self, key: str, path: str | Path) -> None:
        digest = hashlib.sha256()
        with open(path, "rb") as source:
            for piece in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(piece)
        sealer = _Sealer(self.keyring, key, digest.digest())
        size = os.path.getsize(path)
        count = max(1, -(-size // CHUNK))
        fd, temporary = tempfile.mkstemp()
        try:
            with os.fdopen(fd, "wb") as output, open(path, "rb") as source:
                output.write(sealer.header)
                for index in range(count):
                    output.write(sealer.chunk(index, source.read(CHUNK), index == count - 1))
                output.flush()
                os.fsync(output.fileno())
            self.inner.put_file(key, temporary)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def get(self, key: str) -> bytes:
        return unseal(self.keyring, key, self.inner.get(key))

    def iter_bytes(self, key: str, chunk_size: int = 1024 * 1024, start: int = 0) -> Iterator[bytes]:
        if start < 0 or chunk_size < 1:
            raise ValueError("Invalid blob range")
        head = b""
        for piece in self.inner.iter_bytes(key, chunk_size=_MAX_HEADER, start=0):
            head += piece
            if len(head) >= _MAX_HEADER:
                break
        aead, aad, header_size = _opener(self.keyring, key, head)
        first = start // CHUNK
        skip = start - first * CHUNK
        blocks = _blocks(self.inner.iter_bytes(key, chunk_size=CHUNK + TAG,
                                               start=header_size + first * (CHUNK + TAG)), CHUNK + TAG)
        index, pending = first, next(blocks, None)
        if pending is None:
            if first:
                return
            raise BlobIntegrityError("Blob failed its integrity check")
        out = bytearray()
        while pending is not None:
            following = next(blocks, None)
            try:
                plain = aead.decrypt(_nonce(index, following is None), pending, aad)
            except InvalidTag:
                raise BlobIntegrityError("Blob failed its integrity check") from None
            if skip:
                plain, skip = plain[skip:], 0
            out += plain
            while len(out) >= chunk_size:
                yield bytes(out[:chunk_size])
                del out[:chunk_size]
            pending, index = following, index + 1
        if out:
            yield bytes(out)

    def delete(self, key: str) -> None:
        self.inner.delete(key)
