"""The revision-25 conversation record suite against PostgreSQL: row locks on the head and
root, the shared revision counter, lineage reads and the file registry."""
from __future__ import annotations

import pytest_asyncio

from continuum_agent import DatabaseConfig
from continuum_agent.store import Store
from tests.test_conversation_record import *  # noqa: F403  (re-run every test here)


@pytest_asyncio.fixture
async def store(isolated_database_url):
    instance = Store(DatabaseConfig(url=isolated_database_url, auto_migrate=True))
    await instance.migrate()
    yield instance
    await instance.close()
