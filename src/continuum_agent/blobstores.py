"""Byte storage shared by cold-archive segments and uploaded files.

The backend for user files is selected only by the process environment
(``CONTINUUM_ATTACHMENTS_BACKEND``); no public constructor argument chooses it. The
cold archive keeps its own store, unchanged.
"""
from __future__ import annotations

import base64
import hashlib
import os
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

from .errors import ConfigurationError

if TYPE_CHECKING:
    pass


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
    def iter_bytes(self, key: str, chunk_size: int = 1024 * 1024) -> Iterator[bytes]: ...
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
        raise OSError("Cannot create private blob permissions")
    try:
        if not apply(str(path), 0x80000004, descriptor):
            raise OSError("Cannot set private blob permissions")
    finally:
        free = ctypes.WinDLL("kernel32").LocalFree
        free.argtypes = [wintypes.LPVOID]
        free(descriptor)


class FilesystemBlobStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).resolve()

    def _path(self, key: str) -> Path:
        path = (self.root / key).resolve()
        if not key or path == self.root or not path.is_relative_to(self.root):
            raise ValueError("Blob key escapes root")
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

    def put_file(self, key: str, path: str | Path) -> None:
        path_dest = self._path(key)
        path_dest.parent.mkdir(parents=True, exist_ok=True)
        _private(path_dest.parent)
        temporary = path_dest.parent / (path_dest.name + ".tmp")
        try:
            if os.path.exists(temporary):
                temporary.unlink()
            # Write a private copy, fsync, then atomically replace.
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                with os.fdopen(fd, "wb", closefd=True) as output:
                    fd = -1
                    with open(path, "rb") as source:
                        while True:
                            chunk = source.read(1024 * 1024)
                            if not chunk:
                                break
                            output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
            finally:
                if fd >= 0:
                    os.close(fd)
            os.replace(temporary, path_dest)
            if os.name != "nt":
                directory = os.open(path_dest.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def get(self, key: str) -> bytes:
        return self._path(key).read_bytes()

    def iter_bytes(self, key: str, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
        with open(self._path(key), "rb") as source:
            while True:
                chunk = source.read(chunk_size)
                if not chunk:
                    return
                yield chunk

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


class S3BlobStore:
    """S3/MinIO backend. Credentials come from the standard AWS chain, never config.

    The bytes are sent with a SHA-256 checksum and are not read back: the upload is
    verified by the provider's response, not by an extra GET.
    """

    def __init__(self, bucket: str, *, prefix: str = "", region: str | None = None,
                 endpoint_url: str | None = None, client: Any | None = None) -> None:
        if not bucket:
            raise ConfigurationError("CONTINUUM_ATTACHMENTS_S3_BUCKET is required for the s3 backend")
        if client is None:
            try:
                import boto3
            except ImportError as exc:  # pragma: no cover - exercised via a fake client
                raise ConfigurationError(
                    "The s3 attachments backend requires the 's3' extra (boto3)") from exc
            client = boto3.client("s3", region_name=region, endpoint_url=endpoint_url)
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.client = client

    def _key(self, key: str) -> str:
        return f"{self.prefix}/{key}" if self.prefix else key

    def _sha256(self, path: str | Path) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as source:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        return base64.b64encode(digest.digest()).decode()

    def put(self, key: str, data: bytes) -> None:
        self.client.put_object(
            Bucket=self.bucket, Key=self._key(key), Body=data,
            ChecksumSHA256=base64.b64encode(
                hashlib.sha256(data).digest()).decode())

    def put_file(self, key: str, path: str | Path) -> None:
        self.client.upload_file(
            str(path), self.bucket, self._key(key),
            ExtraArgs={"ChecksumSHA256": self._sha256(path)})

    def get(self, key: str) -> bytes:
        response = self.client.get_object(Bucket=self.bucket, Key=self._key(key))
        return response["Body"].read()

    def iter_bytes(self, key: str, chunk_size: int = 1024 * 1024) -> Iterator[bytes]:
        response = self.client.get_object(Bucket=self.bucket, Key=self._key(key))
        body = response["Body"]
        try:
            while True:
                chunk = body.read(chunk_size)
                if not chunk:
                    return
                yield chunk
        finally:
            close = getattr(body, "close", None)
            if close is not None:
                close()

    def delete(self, key: str) -> None:
        self.client.delete_object(Bucket=self.bucket, Key=self._key(key))


def select_attachment_store(directory: str) -> BlobStore:
    """Read the backend from the process environment. Fail closed; never fall back."""
    backend = (os.getenv("CONTINUUM_ATTACHMENTS_BACKEND") or "local").strip().lower()
    if backend == "local":
        return FilesystemBlobStore(directory)
    if backend == "s3":
        bucket = (os.getenv("CONTINUUM_ATTACHMENTS_S3_BUCKET") or "").strip()
        if not bucket:
            raise ConfigurationError(
                "CONTINUUM_ATTACHMENTS_S3_BUCKET is required when the s3 backend is selected")
        return S3BlobStore(
            bucket,
            prefix=os.getenv("CONTINUUM_ATTACHMENTS_S3_PREFIX", ""),
            region=os.getenv("CONTINUUM_ATTACHMENTS_S3_REGION") or None,
            endpoint_url=os.getenv("CONTINUUM_ATTACHMENTS_S3_ENDPOINT_URL") or None,
        )
    raise ConfigurationError(
        f"Unknown CONTINUUM_ATTACHMENTS_BACKEND {backend!r}; use 'local' or 's3'")
