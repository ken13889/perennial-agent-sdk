from __future__ import annotations

from sqlalchemy import select

from continuum_agent import schema as s
from continuum_agent.store import Store


async def test_empty_schema_is_current_and_repeatable(config):
    store = Store(config.database)
    try:
        await store.migrate()
        await store.migrate()
        await store.check_schema()
        assert await store.call(lambda c: c.scalar(select(s.schema_revision.c.revision))) == 27
    finally:
        await store.close()
