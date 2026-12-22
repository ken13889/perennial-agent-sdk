"""Real S3 storage (Garage) for uploaded files: put, read, delete."""
from __future__ import annotations

import os

import pytest

boto3 = pytest.importorskip("boto3")
from botocore.exceptions import ClientError  # noqa: E402

from perennial_agent import S3BlobStore  # noqa: E402
from tests.integration import garage  # noqa: E402

pytestmark = pytest.mark.integration


def _store() -> S3BlobStore:
    """The store as the SDK builds it: its own client, credentials from the environment."""
    endpoint = os.getenv("TEST_S3_ENDPOINT_URL")
    if not endpoint:
        if os.getenv("REQUIRE_INTEGRATION") == "1":
            pytest.fail("REQUIRE_INTEGRATION=1 but TEST_S3_ENDPOINT_URL is missing")
        pytest.skip("S3 endpoint not supplied")
    bucket = os.getenv("TEST_S3_BUCKET", "agent-files")
    if os.getenv("TEST_S3_ADMIN_URL"):
        garage.prepare(bucket, os.environ["AWS_ACCESS_KEY_ID"], os.environ["AWS_SECRET_ACCESS_KEY"])
    # Garage reports a multipart object's checksum without S3's "-N" suffix; the store must
    # still read such an object back.
    return S3BlobStore(bucket, prefix="live", endpoint_url=endpoint,
                       region=os.getenv("TEST_S3_REGION", "us-east-1"))


def test_s3_blob_store_round_trip_against_garage(tmp_path):
    store = _store()
    store.put("one", b"hello garage")
    assert store.get("one") == b"hello garage"
    assert b"".join(store.iter_bytes("one")) == b"hello garage"
    large = tmp_path / "large.bin"
    large.write_bytes(b"x" * 200_000)
    store.put_file("large", large)
    assert store.get("large") == b"x" * 200_000
    # Above the 8 MiB multipart threshold: a whole-object ChecksumSHA256 in
    # ExtraArgs is rejected here by CreateMultipartUpload, so this path is what
    # proves the checksum mechanism is valid for a multipart upload.
    multipart = tmp_path / "multipart.bin"
    payload = b"y" * (20 * 1024 * 1024)
    multipart.write_bytes(payload)
    store.put_file("multipart", multipart)
    assert store.get("multipart") == payload
    store.delete("one")
    store.delete("large")
    store.delete("multipart")
    with pytest.raises(ClientError):
        store.get("one")
