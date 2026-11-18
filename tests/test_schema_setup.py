from __future__ import annotations

import pytest
from sqlalchemy import inspect, select

from continuum_agent import ConfigurationError
from continuum_agent import schema as s
from continuum_agent.store import Store


async def test_empty_schema_is_current_and_repeatable(config):
    store = Store(config.database)
    try:
        await store.migrate()
        await store.migrate()
        await store.check_schema()
        assert await store.call(lambda c: c.scalar(select(s.schema_revision.c.revision))) == 23
    finally:
        await store.close()


@pytest.mark.parametrize("ddl", [
    ["CREATE TABLE sdk_schema_revision (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL)",
     "INSERT INTO sdk_schema_revision VALUES (1, 22)"],
    ["CREATE TABLE schema_versions (version INTEGER)", "INSERT INTO schema_versions VALUES (19)"],
    ["CREATE TABLE sample (value TEXT)", "INSERT INTO sample VALUES ('unchanged')"],
    ["CREATE TABLE sdk_schema_revision (partial INTEGER)", "INSERT INTO sdk_schema_revision VALUES (1)"],
])
async def test_noncurrent_database_is_refused_without_modification(config, ddl):
    store = Store(config.database)
    try:
        def create(conn):
            for statement in ddl:
                conn.exec_driver_sql(statement)
        await store.call(create)
        def snapshot(conn):
            names = inspect(conn).get_table_names()
            return [(name, list(conn.exec_driver_sql('SELECT * FROM "' + name + '"'))) for name in names]
        before = await store.call(snapshot, write=False)
        with pytest.raises(ConfigurationError, match="23.*does not migrate.*dropped and recreated"):
            await store.migrate()
        assert await store.call(snapshot, write=False) == before
    finally:
        await store.close()
