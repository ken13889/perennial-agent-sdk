"""Each integration case owns its database, including immutable profile registrations."""
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url

from tests.integration.guards import require_env, require_module


@pytest.fixture
def isolated_database_url():
    require_module("psycopg")
    base = make_url(require_env("TEST_DATABASE_URL"))
    engine = create_engine(base, isolation_level="AUTOCOMMIT")
    name = "perennial_case_" + uuid4().hex
    with engine.connect() as conn:
        conn.exec_driver_sql('CREATE DATABASE "' + name + '"')
    try:
        yield base.set(database=name).render_as_string(hide_password=False)
    finally:
        with engine.connect() as conn:
            conn.exec_driver_sql('DROP DATABASE "' + name + '" WITH (FORCE)')
        engine.dispose()
