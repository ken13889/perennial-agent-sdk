"""The timeline and realtime suites against PostgreSQL: row locks, concurrent claims and
appends, JSON columns and the revision feed on the production engine."""
from __future__ import annotations

import pytest_asyncio
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from perennial_agent import DatabaseConfig
from perennial_agent.store import Store
from tests.test_realtime import *  # noqa: F403  (re-run every realtime test here)
from tests.test_timeline import *  # noqa: F403  (re-run every timeline test here)


@pytest_asyncio.fixture
async def store(isolated_database_url):
    instance = Store(DatabaseConfig(url=isolated_database_url, auto_migrate=True))
    await instance.migrate()
    yield instance
    await instance.close()


async def test_host_schema_from_url_options_survives_the_store_deadlines(isolated_database_url):
    """A host keeps the SDK tables in its own schema with `options=-csearch_path=...`. The
    store's own connection options (deadlines) must add to that option, not replace it:
    otherwise the store sees the host's tables in `public` and refuses to migrate."""
    url = make_url(isolated_database_url)
    admin = create_engine(url)
    with admin.begin() as conn:
        conn.exec_driver_sql("CREATE SCHEMA host_sdk")
        conn.exec_driver_sql("CREATE TABLE public.host_table (id integer)")
    admin.dispose()
    scoped = url.update_query_dict({"options": "-csearch_path=host_sdk"})
    instance = Store(DatabaseConfig(url=scoped.render_as_string(hide_password=False),
                                    auto_migrate=True, statement_timeout_seconds=7))
    try:
        await instance.migrate()
        await instance.check_schema()
        with instance.engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT current_schema()").scalar() == "host_sdk"
            assert conn.exec_driver_sql("SHOW statement_timeout").scalar() == "7s"
            assert conn.exec_driver_sql("SHOW lock_timeout").scalar() == "7s"
            placed = dict(conn.exec_driver_sql(
                "SELECT table_schema, count(*) FROM information_schema.tables "
                "WHERE table_schema IN ('public', 'host_sdk') GROUP BY 1").all())
        assert placed["public"] == 1 and placed["host_sdk"] > 1
    finally:
        await instance.close()
