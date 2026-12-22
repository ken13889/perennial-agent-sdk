from __future__ import annotations

from sqlalchemy import select

from perennial_agent import schema as s
from perennial_agent.store import Store


async def test_empty_schema_is_current_and_repeatable(config):
    store = Store(config.database)
    try:
        await store.migrate()
        await store.migrate()
        await store.check_schema()
        assert await store.call(lambda c: c.scalar(select(s.schema_revision.c.revision))) == 34
    finally:
        await store.close()
