"""Shared guards for the integration tests.

A dependency or service that is missing while ``REQUIRE_INTEGRATION=1`` is a failure,
not a skip: an integration gate must not report success while silently running nothing.
"""
from __future__ import annotations

import importlib
import os

import pytest


def require_module(name: str) -> None:
    try:
        importlib.import_module(name)
    except ImportError as exc:
        if os.getenv("REQUIRE_INTEGRATION") == "1":
            pytest.fail(f"REQUIRE_INTEGRATION=1 but {name} is not installed: {exc}")
        pytest.skip(f"{name} is not installed")


def require_env(name: str) -> str:
    value = os.getenv(name)
    if value:
        return value
    if os.getenv("REQUIRE_INTEGRATION") == "1":
        pytest.fail(f"REQUIRE_INTEGRATION=1 but {name} is missing")
    pytest.skip(f"{name} is required")
    raise AssertionError("unreachable")
