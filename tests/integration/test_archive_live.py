from uuid import uuid4

import pytest

from perennial_agent.store import Store
from tests.conftest import append_messages
from tests.integration.test_orchestration_live import pg_config as pg_config
from tests.test_archive import age, setup_archive

pytestmark = pytest.mark.integration


async def test_postgres_cold_ranges_and_watermarks(pg_config):
    store = Store(pg_config.database)
    try:
        await store.migrate()
        cid = "cold-" + uuid4().hex
        archive, _ = setup_archive(store, segment_max_messages=2)
        await append_messages(store, cid, ["one", "two", "hot"])
        await age(store, cid, 2)
        expected = await store.read_messages(cid)
        await archive.archive(cid, "messages")
        assert await store.read_messages(cid) == expected
        assert await store.read_messages(cid, 2, 3) == expected[1:]
        assert (await store.conversation(cid))["archived_until"] == 2
    finally:
        await store.close()
