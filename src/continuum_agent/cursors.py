"""Opaque scope-bound keyset tokens; authorization always remains server-side."""
from __future__ import annotations

import base64
import json


def _invalid_constant(value):
    raise ValueError("Non-finite cursor value")


def encode(scope: str, key: list) -> str:
    return base64.urlsafe_b64encode(json.dumps([1, scope, key], separators=(",", ":")).encode()).decode()


def decode(value: str, scope: str) -> list:
    try:
        if not isinstance(value, str) or len(value) > 8192:
            raise ValueError
        version, bound, key = json.loads(base64.b64decode(value, altchars=b"-_", validate=True), parse_constant=_invalid_constant)
        if version != 1 or bound != scope or not isinstance(key, list):
            raise ValueError
        return key
    except (ValueError, TypeError, UnicodeError, RecursionError) as exc:
        raise ValueError("Invalid cursor or cursor scope changed") from exc
