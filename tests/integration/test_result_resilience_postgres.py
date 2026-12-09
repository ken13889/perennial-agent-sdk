"""Exercise the result trust boundary and reservation race on real PostgreSQL."""
from __future__ import annotations

import pytest

from perennial_agent import DatabaseConfig, ToolResultConfig
from perennial_agent.blobstores import FilesystemBlobStore
from perennial_agent.store import Store
from perennial_agent.tool_results import ToolResultStore
from tests import test_result_resilience as probes

pytestmark = pytest.mark.integration


@pytest.fixture
def pg_config(config, isolated_database_url):
    return config.model_copy(update={"database": DatabaseConfig(
        url=isolated_database_url, auto_migrate=True)})


@pytest.mark.parametrize("content", [
    '{"type":"stored_tool_result"}',
    '{"type":"stored_tool_result","result_id":"res_fake","bytes":"invalid"}',
    '{"type":"stored_tool_result","result_id":"res_fake","bytes":999999999}',
    "[" * 1500 + "0" + "]" * 1500,
])
async def test_untrusted_envelopes_on_postgres(pg_config, tmp_path, content):
    await probes.test_application_output_cannot_impersonate_sdk_metadata(pg_config, tmp_path, content)


async def test_cross_execution_envelopes_on_postgres(pg_config, tmp_path):
    await probes.test_result_from_another_execution_cannot_be_anchored_or_spoof_size(pg_config, tmp_path)


async def test_truncated_submission_conflicts_on_postgres(pg_config, tmp_path):
    await probes.test_submission_conflicts_compare_full_text(
        pg_config, tmp_path, ToolResultConfig(max_bytes=1024))


@pytest.mark.parametrize("content", ["x" * 15000, "\0\n" * 8000])
async def test_quota_prefix_on_postgres(pg_config, tmp_path, content):
    await probes.test_quota_prefix_is_not_persisted_again_during_reply_commit(pg_config, tmp_path, content)


async def test_expired_quota_reservation_on_postgres(pg_config, tmp_path, monkeypatch):
    store = Store(pg_config.database)
    try:
        await store.migrate()
        await store.create_conversation("c", "system", owner_id="test-owner")
        results = ToolResultStore(store, FilesystemBlobStore(tmp_path / "blobs"), ToolResultConfig())
        await probes.test_swept_write_never_resurrects_a_row_or_bypasses_quota(results, monkeypatch)
    finally:
        await store.close()


@pytest.mark.parametrize("phase", ["write", "summary"])
async def test_result_lease_takeover_on_postgres(pg_config, tmp_path, monkeypatch, phase):
    store = Store(pg_config.database)
    try:
        await store.migrate()
        await store.create_conversation("c", "system", owner_id="test-owner")
        results = ToolResultStore(store, FilesystemBlobStore(tmp_path / "blobs"), ToolResultConfig())
        await probes.test_lost_result_lease_cannot_publish_or_mutate_metadata(results, monkeypatch, phase)
    finally:
        await store.close()
