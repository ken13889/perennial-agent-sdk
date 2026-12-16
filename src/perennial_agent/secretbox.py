"""Secrets sealed with envelope encryption, under a master key kept outside the database.

Every secret gets its own random data key (AES-256-GCM); the data key is wrapped by the
master key. The master key is read from a mounted secret file (Docker or Kubernetes
secrets) named by ``PERENNIAL_SECRETS_KEY_FILE``: one ``id:base64url`` 32-byte key per
line, the first one seals new secrets and all of them can open.

Both layers are bound to a ``context`` string. Opening with another context fails, so a
sealed value copied to another row, or whose endpoint URL was edited, is unusable.
"""
from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .blobcrypt import Keyring
from .errors import ConfigurationError

KEY_FILE_VARIABLE = "PERENNIAL_SECRETS_KEY_FILE"
_VERSION = "v1"
_NONCE = 12


def _encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _encrypt(key: bytes, data: bytes, aad: str) -> str:
    nonce = os.urandom(_NONCE)
    return _encode(nonce + AESGCM(key).encrypt(nonce, data, aad.encode()))


def _decrypt(key: bytes, sealed: str, aad: str) -> bytes:
    raw = _decode(sealed)
    return AESGCM(key).decrypt(raw[:_NONCE], raw[_NONCE:], aad.encode())


class SecretKeeper(Protocol):
    """What the vendor registry needs to keep keys. ``SecretBox`` is the built-in one;
    a host can put a KMS or Vault behind the same three calls."""

    def seal(self, secret: str, context: str) -> str: ...
    def open(self, sealed: str, context: str) -> str: ...
    def rewrap(self, sealed: str, context: str) -> str: ...


class SecretBox:
    def __init__(self, keys: Keyring) -> None:
        self._keys = keys

    @classmethod
    def from_file(cls, path: str | os.PathLike[str]) -> SecretBox:
        try:
            lines = Path(path).read_text(encoding="utf-8-sig").split()
            return cls(Keyring.parse(",".join(lines)))
        except (OSError, UnicodeDecodeError, ConfigurationError) as exc:
            raise ConfigurationError(
                f"The secrets key file cannot be used ({type(exc).__name__}): it holds one "
                "id:base64url 32-byte key per line") from None

    @classmethod
    def from_env(cls) -> SecretBox | None:
        """The box for ``PERENNIAL_SECRETS_KEY_FILE``, or ``None`` when it is not set."""
        path = os.getenv(KEY_FILE_VARIABLE, "").strip()
        return cls.from_file(path) if path else None

    def seal(self, secret: str, context: str) -> str:
        data_key = AESGCM.generate_key(bit_length=256)
        key_id = self._keys.active
        wrapped = _encrypt(self._keys.keys[key_id], data_key, f"{_VERSION}|{key_id}|{context}")
        return ".".join((_VERSION, key_id, wrapped, _encrypt(data_key, secret.encode(), context)))

    def open(self, sealed: str, context: str) -> str:
        key_id, data_key, body = self._unwrap(sealed, context)
        try:
            return _decrypt(data_key, body, context).decode()
        except (InvalidTag, ValueError):
            raise ConfigurationError("A stored secret is damaged") from None

    def rewrap(self, sealed: str, context: str) -> str:
        """The same secret with its data key wrapped by the active master key."""
        key_id, data_key, body = self._unwrap(sealed, context)
        active = self._keys.active
        if key_id == active:
            return sealed
        wrapped = _encrypt(self._keys.keys[active], data_key, f"{_VERSION}|{active}|{context}")
        return ".".join((_VERSION, active, wrapped, body))

    def _unwrap(self, sealed: str, context: str) -> tuple[str, bytes, str]:
        parts = sealed.split(".")
        if len(parts) != 4 or parts[0] != _VERSION or parts[1] not in self._keys.keys:
            raise ConfigurationError("A stored secret was sealed with a key that is not configured")
        _, key_id, wrapped, body = parts
        try:
            data_key = _decrypt(self._keys.keys[key_id], wrapped, f"{_VERSION}|{key_id}|{context}")
        except (InvalidTag, ValueError):
            raise ConfigurationError(
                "A stored secret does not open: wrong master key, or it was saved for "
                "another endpoint") from None
        return key_id, data_key, body


def write_key_file(path: str | os.PathLike[str], *, key_id: str = "main") -> None:
    """Create a new master key file, readable by its owner only. Never overwrites."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(f"{key_id}:{Keyring.generate_key()}\n")
