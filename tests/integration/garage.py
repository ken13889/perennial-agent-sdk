"""Prepare a single-node Garage for the S3 tests: layout, access key and bucket.

Garage starts with no storage layout, so the first S3 call would fail. This uses its admin
API (``TEST_S3_ADMIN_URL``, token ``TEST_S3_ADMIN_TOKEN``) and is safe to run repeatedly.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request


def _call(base: str, token: str, name: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(
        f"{base.rstrip('/')}/v2/{name}", method="POST" if body is not None else "GET",
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.load(response)


def _ignore_conflict(*args: object) -> dict:
    try:
        return _call(*args)  # type: ignore[arg-type]
    except urllib.error.HTTPError as exc:
        if exc.code in {400, 409}:          # already exists
            return {}
        raise


def prepare(bucket: str, access_key: str, secret_key: str) -> None:
    base = os.environ["TEST_S3_ADMIN_URL"]
    token = os.getenv("TEST_S3_ADMIN_TOKEN", "test-only-admin-token")
    status = _call(base, token, "GetClusterStatus")
    if status["layoutVersion"] == 0:
        node = status["nodes"][0]["id"]
        _call(base, token, "UpdateClusterLayout", {"roles": [
            {"id": node, "zone": "dc1", "capacity": 1 << 30, "tags": []}]})
        _call(base, token, "ApplyClusterLayout", {"version": 1})
    _ignore_conflict(base, token, "ImportKey", {
        "name": "test", "accessKeyId": access_key, "secretAccessKey": secret_key})
    _ignore_conflict(base, token, "CreateBucket", {"globalAlias": bucket})
    bucket_id = _bucket_id(base, token, bucket)
    _call(base, token, "AllowBucketKey", {
        "bucketId": bucket_id, "accessKeyId": access_key,
        "permissions": {"read": True, "write": True, "owner": True}})


def _bucket_id(base: str, token: str, alias: str) -> str:
    for item in _call(base, token, "ListBuckets"):
        if alias in item.get("globalAliases", []):
            return item["id"]
    raise RuntimeError(f"Garage has no bucket {alias!r}")
