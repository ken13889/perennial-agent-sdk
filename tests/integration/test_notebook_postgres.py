"""The notebook on PostgreSQL: deletion cascades, row locks and racing replays."""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import func, select

from perennial_agent import DatabaseConfig
from perennial_agent import schema as s
from tests import test_notebook as probes
from tests.helpers import ScriptedModel
from tests.orch import make_sdk

pytestmark = pytest.mark.integration


@pytest.fixture
def pg_config(isolated_database_url, config):
    return config.model_copy(update={"database": DatabaseConfig(
        url=isolated_database_url, auto_migrate=True)})


@pytest.mark.parametrize("name", [
    "test_deleting_a_conversation_removes_its_own_notes_only",
    "test_a_stale_revision_is_refused_and_writes_nothing",
    "test_the_same_call_twice_writes_one_version",
    "test_host_api_lists_reads_and_deletes_protected_notes",
])
async def test_on_postgres(name, pg_config):
    await getattr(probes, name)(pg_config)


async def test_two_workers_racing_the_same_call_write_one_version(pg_config):
    async with make_sdk(probes.enabled(pg_config), ScriptedModel([])) as sdk:
        await probes.conversation(sdk)
        results = await asyncio.gather(*(
            sdk.notebook.call(probes.context("same"), probes.write()) for _ in range(6)))
        assert len({r.content for r in results}) == 1 and not results[0].is_error
        counts = await sdk.store.call(lambda c: (
            c.scalar(select(func.count()).select_from(s.notebook_entries)),
            c.scalar(select(func.count()).select_from(s.notebook_versions))), write=False)
        assert tuple(counts) == (1, 1)


async def test_two_editors_with_the_same_revision_cannot_both_win(pg_config):
    async with make_sdk(probes.enabled(pg_config), ScriptedModel([])) as sdk:
        await probes.conversation(sdk)
        nid = probes.note_id(await sdk.notebook.call(probes.context("k0"), probes.write()))
        edits = await asyncio.gather(*(sdk.notebook.call(
            probes.context(f"e{i}"), {"action": "edit", "id": nid, "expected_revision": 1,
                                       "body": f"edit {i}"}) for i in range(4)))
        assert sum(not r.is_error for r in edits) == 1
        assert await sdk.store.call(lambda c: c.scalar(
            select(s.notebook_entries.c.revision)), write=False) == 2
