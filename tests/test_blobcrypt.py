"""Blob encryption at rest: format, integrity, ranges, rotation and configuration."""
from __future__ import annotations

import os

import pytest

from perennial_agent.blobcrypt import (
    CHUNK,
    BlobIntegrityError,
    EncryptedBlobStore,
    Keyring,
    is_sealed,
    seal,
    unseal,
)
from perennial_agent.blobstores import FilesystemBlobStore
from perennial_agent.errors import ConfigurationError

SIZES = [0, 1, CHUNK - 1, CHUNK, CHUNK + 1, 3 * CHUNK, 3 * CHUNK + 17]


def ring(active="k1", **extra):
    keys = {"k1": b"\x01" * 32, **{name: value for name, value in extra.items()}}
    return Keyring(keys, active)


@pytest.mark.parametrize("size", SIZES)
def test_round_trip_at_chunk_boundaries(size):
    data = os.urandom(size)
    sealed = seal(ring(), "owner/name", data)
    assert is_sealed(sealed) and (size < 16 or data not in sealed)
    assert unseal(ring(), "owner/name", sealed) == data


def test_same_bytes_same_name_seal_identically_and_differ_otherwise():
    data = b"identical content"
    assert seal(ring(), "a/x", data) == seal(ring(), "a/x", data)
    assert seal(ring(), "a/x", data) != seal(ring(), "a/y", data)
    assert seal(ring(), "a/x", data) != seal(ring(), "a/x", data + b"!")


def test_a_blob_cannot_move_to_another_name_or_be_altered():
    sealed = seal(ring(), "a/x", b"secret" * 1000)
    with pytest.raises(BlobIntegrityError):
        unseal(ring(), "a/y", sealed)
    altered = bytearray(sealed)
    altered[-5] ^= 1
    with pytest.raises(BlobIntegrityError):
        unseal(ring(), "a/x", bytes(altered))
    with pytest.raises(BlobIntegrityError):
        unseal(ring(), "a/x", b"plain bytes, never sealed")


def test_truncation_after_a_whole_chunk_is_detected():
    data = os.urandom(2 * CHUNK + 10)
    sealed = seal(ring(), "a/x", data)
    header = len(sealed) - (len(data) + 3 * 16)
    whole_chunks = sealed[:header + 2 * (CHUNK + 16)]
    with pytest.raises(BlobIntegrityError):
        unseal(ring(), "a/x", whole_chunks)


def test_rotation_reads_old_blobs_and_writes_with_the_active_key():
    old = seal(ring(), "a/x", b"written before rotation")
    rotated = ring("k2", k2=b"\x02" * 32)
    assert unseal(rotated, "a/x", old) == b"written before rotation"
    assert unseal(rotated, "a/x", seal(rotated, "a/x", b"new")) == b"new"
    with pytest.raises(BlobIntegrityError, match="unknown key id"):
        unseal(Keyring({"k2": b"\x02" * 32}, "k2"), "a/x", old)


def test_keyring_configuration():
    key = Keyring.generate_key()
    parsed = Keyring.parse(f"main:{key}, old:{Keyring.generate_key()}")
    assert parsed.active == "main" and set(parsed.keys) == {"main", "old"}
    assert Keyring.parse(f"main:{key},old:{Keyring.generate_key()}", "old").active == "old"
    for bad in ("", "nokey", "k:short", f"bad id:{key}"):
        with pytest.raises(ConfigurationError):
            Keyring.parse(bad)
    with pytest.raises(ConfigurationError, match="active"):
        Keyring.parse(f"main:{key}", "missing")


def test_blob_names_are_keyed_and_stable():
    first = ring().blob_name("ownerprefix", "ab" * 32)
    assert first == ring().blob_name("ownerprefix", "ab" * 32)
    assert first.startswith("ownerprefix/v1-") and "ab" * 32 not in first
    assert first != Keyring({"k1": b"\x09" * 32}, "k1").blob_name("ownerprefix", "ab" * 32)


@pytest.mark.parametrize("size", [0, 5, CHUNK, 2 * CHUNK + 3])
def test_store_put_file_get_and_ranges(tmp_path, size):
    inner = FilesystemBlobStore(tmp_path / "blobs")
    store = EncryptedBlobStore(inner, ring())
    data = os.urandom(size)
    source = tmp_path / "source"
    source.write_bytes(data)
    store.put_file("o/file", source)
    assert data == store.get("o/file")
    raw = inner.get("o/file")
    assert is_sealed(raw) and (size == 0 or data[:64] not in raw)
    for start in sorted({0, 1, CHUNK - 1, CHUNK, CHUNK + 5, size - 1, size, size + 10} - {-1}):
        if start < 0:
            continue
        for chunk_size in (7, 4096, 10 * CHUNK):
            assert b"".join(store.iter_bytes("o/file", chunk_size=chunk_size, start=start)) == data[start:]
    store.put("o/other", data)
    assert inner.get("o/other") == seal(ring(), "o/other", data)
    assert store.get("o/other") == data


def test_store_refuses_plain_and_foreign_blobs(tmp_path):
    inner = FilesystemBlobStore(tmp_path / "blobs")
    store = EncryptedBlobStore(inner, ring())
    inner.put("o/plain", b"never sealed")
    with pytest.raises(BlobIntegrityError):
        store.get("o/plain")
    with pytest.raises(BlobIntegrityError):
        list(store.iter_bytes("o/plain"))
    store.put("o/a", b"data of a")
    inner.put("o/b", inner.get("o/a"))
    with pytest.raises(BlobIntegrityError):
        store.get("o/b")
