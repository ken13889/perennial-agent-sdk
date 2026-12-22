"""Byte storage shared by cold-archive segments and uploaded files.

The backend for user files is selected only by the process environment
(``PERENNIAL_ATTACHMENTS_BACKEND``); no public constructor argument chooses it. The
cold archive keeps its own store, unchanged.
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import tempfile
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, Protocol

from .errors import ConfigurationError


class BlobStore(Protocol):
    """Opaque byte storage.

    A store must reject keys that escape its root and must be safe to call from the
    event loop's worker threads. Large files are spooled to a temporary path and stored
    with ``put_file``; ``iter_bytes`` streams them back without loading everything into
    memory.
    """

    def put(self, key: str, data: bytes) -> None: ...
    def put_file(self, key: str, path: str | Path) -> None: ...
    def get(self, key: str) -> bytes: ...
    def iter_bytes(self, key: str, chunk_size: int = 1024 * 1024, start: int = 0) -> Iterator[bytes]: ...
    def delete(self, key: str) -> None: ...


def _private(path: Path) -> None:
    if os.name != "nt":
        path.chmod(0o700 if path.is_dir() else 0o600)
        return
    import ctypes
    from ctypes import wintypes

    # WinDLL is defined by typeshed only on Windows; _private only reaches this branch on nt.
    win_dll = getattr(ctypes, "WinDLL")  # noqa: B009 -- platform-specific attribute
    security = win_dll("advapi32", use_last_error=True)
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
        raise OSError("Cannot create private blob permissions")
    try:
        if not apply(str(path), 0x80000004, descriptor):
            raise OSError("Cannot set private blob permissions")
    finally:
        free = win_dll("kernel32").LocalFree
        free.argtypes = [wintypes.LPVOID]
        free(descriptor)


class _KeyedLocks:
    """Per-key thread locks that are released when no caller holds or awaits one.

    A plain dictionary of locks keeps one entry per distinct key forever, which grows
    without bound on a long-lived process. Each acquisition increments a refcount and
    the entry is removed when the last holder releases it, so the table is empty again
    after the work drains.
    """

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: dict[str, tuple[threading.Lock, int]] = {}

    def __len__(self) -> int:
        with self._guard:
            return len(self._entries)

    @contextlib.contextmanager
    def hold(self, key: str) -> Iterator[None]:
        with self._guard:
            lock, count = self._entries.get(key, (threading.Lock(), 0))
            self._entries[key] = (lock, count + 1)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._guard:
                current = self._entries.get(key)
                if current is not None:
                    held_lock, held_count = current
                    if held_count <= 1:
                        del self._entries[key]
                    else:
                        self._entries[key] = (held_lock, held_count - 1)


# Backslash, colon and NUL never appear in a blob key.
BAD_KEY_CHARS = frozenset("\\:" + chr(0))


class FilesystemBlobStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()
        # ``os.replace`` to one destination is not safe to run concurrently on
        # Windows (one writer can get ACCESS_DENIED while another replaces the file).
        # Writes of the same key are therefore serialized inside the store. Entries are
        # released when the last writer of a key finishes.
        self._locks = _KeyedLocks()

    @property
    def lock_count(self) -> int:
        """Live per-key lock entries; zero when no write is in flight."""
        return len(self._locks)

    def _path(self, key: str) -> Path:
        # Validate the key's components instead of resolving the destination: resolving a
        # file another writer is replacing at that moment can fail on Windows, and a colon
        # would name an NTFS alternate data stream.
        names = key.split("/") if isinstance(key, str) else []
        if not names or any(name in {"", ".", ".."} or not BAD_KEY_CHARS.isdisjoint(name) for name in names):
            raise ValueError("Blob key escapes root")
        return self.root.joinpath(*names)

    def _write_atomic(self, key: str, write: Callable[[Any], None]) -> None:
        """Write to a unique temporary file, fsync, then atomically replace.

        A per-destination fixed name let two concurrent writers of the same key
        unlink each other's temporary file, and a partially written file could be
        replaced into place. The temporary file is unique, created exclusively, and
        removed in every failure path; writers of one key are serialized.
        """
        with self._locks.hold(key):
            destination = self._path(key)
            destination.parent.mkdir(parents=True, exist_ok=True)
            _private(destination.parent)
            fd, temporary = tempfile.mkstemp(dir=destination.parent)
            try:
                _private(Path(temporary))
                with os.fdopen(fd, "wb") as output:
                    fd = -1
                    write(output)
                    output.flush()
                    os.fsync(output.fileno())
                try:
                    os.replace(temporary, destination)
                except PermissionError:
                    # Another process holds the destination open (Windows). The key is
                    # content-addressed, so the existing object is the same bytes.
                    if not self._accept_existing(destination, temporary):
                        raise
                if os.name != "nt":
                    directory = os.open(destination.parent, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
            finally:
                if fd >= 0:
                    os.close(fd)
                Path(temporary).unlink(missing_ok=True)

    @staticmethod
    def _accept_existing(destination: Path, temporary: str) -> bool:
        """Whether a failed replace already left the correct object in place.

        Writers of one key are serialized inside one store, but not across processes.
        On Windows ``os.replace`` fails while another handle has the destination open.
        The key is content-addressed, so the file already there holds the same bytes:
        compare the size (and the digest, when it differs) before accepting it.
        """
        try:
            if destination.stat().st_size != os.path.getsize(temporary):
                return False
            if destination.read_bytes() == Path(temporary).read_bytes():
                return True
        except OSError:
            return False
        return False

    def put(self, key: str, data: bytes) -> None:
        self._write_atomic(key, lambda output: output.write(data))

    def put_file(self, key: str, path: str | Path) -> None:
        def write(output: Any) -> None:
            with open(path, "rb") as source:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    output.write(chunk)

        self._write_atomic(key, write)

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def iter_bytes(self, key: str, chunk_size: int = 1024 * 1024, start: int = 0) -> Iterator[bytes]:
        if start < 0 or chunk_size < 1:
            raise ValueError("Invalid blob range")
        with open(self._path(key), "rb") as source:
            source.seek(start)
            while True:
                chunk = source.read(chunk_size)
                if not chunk:
                    return
                yield chunk

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


# Object metadata key holding the hex SHA-256 of the whole object, written by the SDK.
SHA256_METADATA = "sha256"


class S3BlobStore:
    """S3 backend (any S3-compatible service). Credentials come from the standard AWS chain, never config.

    Large files are uploaded through the transfer manager, which switches to a
    multipart upload above the threshold. A precomputed whole-object ``ChecksumSHA256``
    is invalid for a multipart upload, so the whole-object checksum is requested with
    ``ChecksumAlgorithm="SHA256"``, which the transfer manager applies per part and
    reassembles. Objects are not read back for verification.
    """

    def __init__(self, bucket: str, *, prefix: str = "", region: str | None = None,
                 endpoint_url: str | None = None, client: Any | None = None) -> None:
        if not bucket:
            raise ConfigurationError("PERENNIAL_ATTACHMENTS_S3_BUCKET is required for the s3 backend")
        if client is None:
            try:
                import boto3
            except ImportError as exc:  # pragma: no cover - exercised via a fake client
                raise ConfigurationError(
                    "The s3 attachments backend requires the 's3' extra (boto3)") from exc
            # The SDK verifies every object itself (see ``_verify``): servers differ in
            # what checksum they report for a multipart object (Garage omits S3's "-N"
            # suffix), and boto3 would reject a correct download.
            from botocore.config import Config
            client = boto3.client(
                "s3", region_name=region, endpoint_url=endpoint_url,
                config=Config(response_checksum_validation="when_required"))
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.client = client

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def put(self, key: str, data: bytes) -> None:
        digest = hashlib.sha256(data)
        self.client.put_object(
            Bucket=self.bucket, Key=self._key(key), Body=data,
            ChecksumSHA256=base64.b64encode(digest.digest()).decode(),
            Metadata={SHA256_METADATA: digest.hexdigest()})

    def put_file(self, key: str, path: str | Path) -> None:
        # ``ChecksumSHA256`` in ``ExtraArgs`` is rejected by ``CreateMultipartUpload``
        # ("Invalid checksum provided") for any object above the multipart threshold.
        # ``ChecksumAlgorithm`` is valid for both a single PUT and a multipart upload.
        digest = hashlib.sha256()
        with open(path, "rb") as source:
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
        self.client.upload_file(
            str(path), self.bucket, self._key(key),
            ExtraArgs={"ChecksumAlgorithm": "SHA256",
                       "Metadata": {SHA256_METADATA: digest.hexdigest()}})

    @staticmethod
    def _verify(response: Any, digest: Any) -> None:
        """Compare what was read with the SHA-256 the SDK stored with the object.

        This holds for single and multipart objects and for any server, because it does not
        depend on how the server reports a checksum. An object written by something else
        has no stored digest and is not checked here.
        """
        expected = (response.get("Metadata") or {}).get(SHA256_METADATA)
        if expected is not None and digest.hexdigest() != expected:
            from .blobcrypt import BlobIntegrityError  # blobcrypt imports this module
            raise BlobIntegrityError("Stored object does not match its SHA-256")

    def get(self, key: str) -> bytes:
        response = self.client.get_object(Bucket=self.bucket, Key=self._key(key))
        data = response["Body"].read()
        self._verify(response, hashlib.sha256(data))
        return data

    def iter_bytes(self, key: str, chunk_size: int = 1024 * 1024, start: int = 0) -> Iterator[bytes]:
        if start < 0 or chunk_size < 1:
            raise ValueError("Invalid blob range")
        response = self.client.get_object(Bucket=self.bucket, Key=self._key(key),
                                          Range=f"bytes={start}-")
        body = response["Body"]
        # A range that starts inside the object cannot be checked against its whole digest.
        digest = hashlib.sha256() if start == 0 else None
        try:
            while True:
                chunk = body.read(chunk_size)
                if not chunk:
                    if digest is not None:
                        self._verify(response, digest)
                    return
                if digest is not None:
                    digest.update(chunk)
                yield chunk
        finally:
            close = getattr(body, "close", None)
            if close is not None:
                close()

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._key(key))


def select_attachment_store(directory: str) -> BlobStore:
    """Read the backend from the process environment. Fail closed; never fall back."""
    backend = (os.getenv("PERENNIAL_ATTACHMENTS_BACKEND") or "local").strip().lower()
    if backend == "local":
        return FilesystemBlobStore(directory)
    if backend == "s3":
        bucket = (os.getenv("PERENNIAL_ATTACHMENTS_S3_BUCKET") or "").strip()
        if not bucket:
            raise ConfigurationError(
                "PERENNIAL_ATTACHMENTS_S3_BUCKET is required when the s3 backend is selected")
        return S3BlobStore(
            bucket,
            prefix=os.getenv("PERENNIAL_ATTACHMENTS_S3_PREFIX", ""),
            region=os.getenv("PERENNIAL_ATTACHMENTS_S3_REGION") or None,
            endpoint_url=os.getenv("PERENNIAL_ATTACHMENTS_S3_ENDPOINT_URL") or None,
        )
    raise ConfigurationError(
        f"Unknown PERENNIAL_ATTACHMENTS_BACKEND {backend!r}; use 'local' or 's3'")
