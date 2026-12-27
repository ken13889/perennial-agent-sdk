"""Tool suggestions on PostgreSQL: paging, deletion and racing replays."""
from __future__ import annotations

import asyncio

import pytest

from perennial_agent import DatabaseConfig
from tests import test_suggestions as probes

pytestmark = pytest.mark.integration


@pytest.fixture
def pg_config(isolated_database_url, config):
    return config.model_copy(update={"database": DatabaseConfig(
        url=isolated_database_url, auto_migrate=True)})


@pytest.mark.parametrize("name", [
    "test_a_run_records_the_suggestion_and_goes_on",
    "test_code_that_mentions_a_nul_escape_is_accepted",
    "test_the_same_call_twice_writes_one_row_and_a_run_has_a_limit",
    "test_owners_read_their_own_across_agent_profiles_in_pages",
    "test_deleting_a_conversation_deletes_its_suggestions_only",
])
async def test_on_postgres(name, pg_config):
    await getattr(probes, name)(pg_config)


async def test_workers_racing_the_same_call_write_one_row(pg_config):
    async with probes.suggesting(pg_config) as sdk:
        await probes.conversation(sdk)
        results = await asyncio.gather(*(
            sdk.suggestions.call(probes.context("same"), probes.full()) for _ in range(6)))
        assert len({r.content for r in results}) == 1 and not results[0].is_error
        assert await probes.count(sdk) == 1
