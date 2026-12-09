"""A self-contained harness so the orchestration examples run with no external services.

Real deployments use PostgreSQL, Qdrant and a model server (see the README). Here the
database is a throwaway SQLite file, history search is switched off per conversation (so
no vector index is touched), and the "model" is a script. Nothing below is part of the
SDK; it only exists to make the examples deterministic and runnable anywhere.
"""
from __future__ import annotations

import asyncio
import tempfile
from collections import deque
from pathlib import Path
from typing import Any

from perennial_agent import (
    AgentConfig,
    AgentSDK,
    Completion,
    DatabaseConfig,
    EmbeddingConfig,
    MemoryConfig,
    SDKConfig,
)

JSON = dict[str, Any]


def tool_call(name: str, arguments: JSON, call_id: str = "call-1") -> Completion:
    import json
    return Completion("", "", [{"id": call_id, "type": "function", "function": {
        "name": name, "arguments": json.dumps(arguments)}}], "tool_calls")


class ScriptedModel:
    """Replays a fixed list of replies; an exception in the list is raised."""

    def __init__(self, replies: list[Any]) -> None:
        self.replies = deque(replies)
        self.requests: list[list[JSON]] = []

    async def complete(self, messages: list[JSON], *, tools: Any = None,
                       max_output_tokens: int = 100, summarizing: bool = False) -> Completion:
        self.requests.append(messages)
        reply = self.replies.popleft()
        if isinstance(reply, BaseException):
            raise reply
        if callable(reply):
            reply = reply(messages)
        if asyncio.iscoroutine(reply):
            reply = await reply
        return reply


class NullEmbedder:
    infrastructure_identity = "example.offline.embedding.v1"
    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [[0.0] * 4 for _ in texts]


class NullIndex:
    infrastructure_identity = "example.offline.index.v1"
    """History search is disabled in the examples, so no method here is ever used."""

    async def initialize(self) -> None: ...
    async def close(self) -> None: ...
    async def upsert_lexical(self, conversation_id: str, chunks: list[JSON]) -> None: ...
    async def delete(self, conversation_id: str, ids: list[str]) -> None: ...
    async def update_dense(self, conversation_id: str, point_id: str, vector: list[float]) -> None: ...
    async def search(self, conversation_id: str, query: str, **kwargs: Any) -> list[JSON]:
        return []
    async def delete_conversation(self, conversation_id: str) -> None:
        pass

    async def point_ids(self, conversation_id: str) -> set[str]:
        return set()


class CharCounter:
    def count(self, messages: list[JSON], tools: list[JSON] | None = None) -> int:
        return sum(len(str(m)) for m in messages) // 4 + 8 * len(messages)


def make_config(directory: Path) -> SDKConfig:
    return SDKConfig(
        database=DatabaseConfig(url="sqlite:///" + (directory / "agent.db").as_posix(),
                                auto_migrate=True),
        embedding=EmbeddingConfig(dimensions=4),
        memory=MemoryConfig(embedding_workers=0, history_search=False),
        agent=AgentConfig(context_window=32768, max_output_tokens=1000,
                          summary_output_tokens=2000, safety_tokens=100))


def make_worker(config: SDKConfig, model: Any, **kwargs: Any) -> AgentSDK:
    """One worker process' SDK. Several of these over one database model several workers."""
    return AgentSDK(config, model=model, embedder=NullEmbedder(), index=NullIndex(),
                    token_counter=CharCounter(), **kwargs)


def scratch_directory() -> Path:
    return Path(tempfile.mkdtemp(prefix="perennial-example-"))
