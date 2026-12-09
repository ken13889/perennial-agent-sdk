"""Real S3/MinIO storage for uploaded files (put, read, delete)."""
from __future__ import annotations

import os

import pytest

boto3 = pytest.importorskip("boto3")
from botocore.exceptions import ClientError  # noqa: E402

from perennial_agent import S3BlobStore  # noqa: E402

pytestmark = pytest.mark.integration


def _client():
    endpoint = os.getenv("TEST_S3_ENDPOINT_URL")
    if not endpoint:
        if os.getenv("REQUIRE_INTEGRATION") == "1":
            pytest.fail("REQUIRE_INTEGRATION=1 but TEST_S3_ENDPOINT_URL is missing")
        pytest.skip("MinIO/S3 endpoint not supplied")
    return boto3.client(
        "s3", endpoint_url=endpoint,
        aws_access_key_id=os.getenv("AWS_ACCESS_KEY_ID", "minio"),
        aws_secret_access_key=os.getenv("AWS_SECRET_ACCESS_KEY", "minio-secret"),
        region_name=os.getenv("TEST_S3_REGION", "us-east-1"))


def test_s3_blob_store_round_trip_against_minio(tmp_path):
    client = _client()
    bucket = os.getenv("TEST_S3_BUCKET", "agent-files")
    try:
        client.create_bucket(Bucket=bucket)
    except client.exceptions.BucketAlreadyOwnedByYou:
        pass
    store = S3BlobStore(bucket, prefix="live", client=client)
    store.put("one", b"hello minio")
    assert store.get("one") == b"hello minio"
    assert b"".join(store.iter_bytes("one")) == b"hello minio"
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
