"""The timeline and realtime suites against PostgreSQL: row locks, concurrent claims and
appends, JSON columns and the revision feed on the production engine."""
from __future__ import annotations

import pytest_asyncio

from continuum_agent import DatabaseConfig
from continuum_agent.store import Store
from tests.test_realtime import *  # noqa: F403  (re-run every realtime test here)
from tests.test_timeline import *  # noqa: F403  (re-run every timeline test here)


@pytest_asyncio.fixture
async def store(isolated_database_url):
    instance = Store(DatabaseConfig(url=isolated_database_url, auto_migrate=True))
    await instance.migrate()
    yield instance
    await instance.close()
