from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import pytest_asyncio

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

# Blobs are always sealed at rest; tests use a fixed synthetic key unless one is set.
os.environ.setdefault("PERENNIAL_BLOB_KEYS", "test:" + "A" * 43)

from perennial_agent import (
    AgentConfig,
    ArchiveConfig,
    AttachmentConfig,
    DatabaseConfig,
    EmbeddingConfig,
    MemoryConfig,
    SDKConfig,
)
from perennial_agent.config import AsyncToolConfig
from perennial_agent.events import EventBus
from perennial_agent.memory import Memory
from perennial_agent.store import Store
from tests.helpers import FakeEmbedder, FakeIndex


@pytest.fixture
def config(tmp_path):
    return SDKConfig(
        database=DatabaseConfig(url="sqlite:///" + str(tmp_path / "agent.db"), auto_migrate=True),
        embedding=EmbeddingConfig(dimensions=4),
        memory=MemoryConfig(embedding_workers=0, chunk_chars=400, overlap_chars=40, retry_base_seconds=0),
        agent=AgentConfig(context_window=32768, max_output_tokens=1000, summary_output_tokens=2000, safety_tokens=100),
        # Blobs stay in the test's own directory, never the working directory.
        attachments=AttachmentConfig(directory=str(tmp_path / "attachments")),
        archive=ArchiveConfig(directory=str(tmp_path / "archive")),
        # The shared fixture keeps every call in the foreground, the mode most tests
        # describe; tests of supervised background work opt in (test_async_jobs.async_config).
        # The default is on (test_async_jobs::test_background_work_is_on_by_default).
        async_tools=AsyncToolConfig(enabled=False),
    )


@pytest_asyncio.fixture
async def store(config):
    instance = Store(config.database)
    await instance.migrate()
    yield instance
    await instance.close()


@pytest_asyncio.fixture
async def memory(store, config):
    index = FakeIndex()
    embedder = FakeEmbedder()
    service = Memory(store, index, embedder, config.memory, config.embedding, EventBus(store), 30)
    await service.initialize()
    yield service
    await service.close()


async def append_messages(store, conversation_id, texts):
    await store.create_conversation(conversation_id, "system", owner_id="test-owner")
    lease = await store.acquire("run:" + conversation_id, 30)
    assert lease is not None
    try:
        return [await store.append_message(lease, conversation_id, role="user", content=text) for text in texts]
    finally:
        await store.release(lease)

