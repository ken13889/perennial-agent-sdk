from __future__ import annotations

import asyncio
import re
from typing import Protocol

import httpx

from .config import EmbeddingConfig, MemoryConfig
from .errors import ConfigurationError, IndexUnavailable, ProtocolError
from .types import JSON


class HistoryIndex(Protocol):
    async def initialize(self) -> None: ...
    async def close(self) -> None: ...
    async def upsert_lexical(self, conversation_id: str, chunks: list[JSON]) -> None: ...
    async def delete(self, conversation_id: str, ids: list[str]) -> None: ...
    async def delete_conversation(self, conversation_id: str) -> None: ...
    async def update_dense(self, conversation_id: str, point_id: str, vector: list[float]) -> None: ...
    async def search(self, scopes: list[tuple[str, int | None]], query: str, *,
                     vector: list[float] | None,
                     mode: str, include_reasoning: bool, limit: int) -> list[JSON]: ...
    async def point_ids(self, conversation_id: str) -> set[str]: ...


class QdrantIndex:
    """Qdrant >= 1.20 native payload BM25 + named dense vectors + native RRF.

    This deliberately does not substitute a full-text filter for BM25 scoring, or
    recompute a separate lexical corpus inside each Python agent.
    """

    def __init__(self, config: MemoryConfig, embedding: EmbeddingConfig, client: httpx.AsyncClient | None = None) -> None:
        self.config = config
        self.embedding = embedding
        self.vector_name = embedding.vector_name
        self._owned = client is None
        self.client = client or httpx.AsyncClient(timeout=config.qdrant_timeout_seconds, follow_redirects=False)
        self.base = config.qdrant_url.rstrip("/")
        self.collection_path = "/collections/" + config.collection

    async def close(self) -> None:
        if self._owned:
            await self.client.aclose()

    async def _request(self, method: str, path: str, body: JSON | None = None, *, allow: set[int] | None = None) -> tuple[int, JSON]:
        headers = {}
        if self.config.qdrant_api_key:
            headers["api-key"] = self.config.qdrant_api_key.get_secret_value()
        for attempt in range(3):
            try:
                response = await self.client.request(method, self.base + path, json=body, headers=headers,
                                                     timeout=self.config.qdrant_timeout_seconds)
                if response.status_code in (allow or set()):
                    return response.status_code, {}
                if response.status_code >= 400:
                    if response.status_code in {408, 429, 500, 502, 503, 504} and attempt < 2:
                        await asyncio.sleep(0.1 * 2**attempt)
                        continue
                    raise IndexUnavailable(f"Qdrant request failed with HTTP {response.status_code}")
                result = response.json()
                if not isinstance(result, dict):
                    raise ProtocolError("Qdrant response must be an object")
                return response.status_code, result
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                if attempt == 2:
                    raise IndexUnavailable("Qdrant transport retries exhausted") from exc
                await asyncio.sleep(0.1 * 2**attempt)
            except ValueError as exc:
                raise ProtocolError("Qdrant returned invalid JSON") from exc
        raise AssertionError("unreachable")

    async def initialize(self) -> None:
        _, info = await self._request("GET", "/")
        numbers = re.match(r"^(\d+)\.(\d+)\.(\d+)", str(info.get("version", "")))
        if not numbers or tuple(map(int, numbers.groups())) < (1, 20, 0):
            raise ConfigurationError("Native payload BM25 requires Qdrant >= 1.20.0")
        status, _ = await self._request("GET", self.collection_path, allow={404})
        if status == 404:
            await self._request("PUT", self.collection_path, {
                "vectors": {self.vector_name: {"size": self.embedding.dimensions, "distance": "Cosine"}},
                "on_disk_payload": True,
            }, allow={409})
        _, info = await self._request("GET", self.collection_path)
        result = info["result"]
        vectors = result["config"]["params"]["vectors"]
        vector = vectors.get(self.vector_name) if isinstance(vectors, dict) else None
        if not vector or vector.get("size") != self.embedding.dimensions or vector.get("distance", "").lower() != "cosine":
            raise ConfigurationError("Qdrant collection embedding identity/dimensions differ; use a new collection or explicit reindex")
        existing = result.get("payload_schema", {})
        expected: JSON = {
            "conversation_id": {"type": "keyword", "is_tenant": True},
            "message_id": "integer",
            "channel": "keyword",
            "text": {"type": "text", "tokenizer": "word", "lowercase": True, "min_token_len": 1, "scoring": True},
        }
        for name, schema in expected.items():
            if name in existing:
                expected_type = schema if isinstance(schema, str) else schema["type"]
                field = existing[name]
                if field.get("data_type") != expected_type:
                    raise ConfigurationError(f"Qdrant payload index type mismatch: {name}")
                if name == "text" and not field.get("params", {}).get("scoring"):
                    raise ConfigurationError("Qdrant text index exists without BM25 scoring; recreate it explicitly")
            else:
                await self._request("PUT", self.collection_path + "/index?wait=true", {"field_name": name, "field_schema": schema})

    @staticmethod
    def scope(conversation_id: str, include_reasoning: bool = True) -> JSON:
        must: list[JSON] = [{"key": "conversation_id", "match": {"value": conversation_id}}]
        result: JSON = {"must": must}
        if not include_reasoning:
            result["must_not"] = [{"key": "channel", "match": {"value": "reasoning"}}]
        return result

    @staticmethod
    def lineage_filter(scopes: list[tuple[str, int | None]], include_reasoning: bool) -> JSON:
        """A branch searches each ancestor up to its own branch point."""
        should: list[JSON] = []
        for conversation_id, max_message_id in scopes:
            must: list[JSON] = [{"key": "conversation_id", "match": {"value": conversation_id}}]
            if max_message_id is not None:
                must.append({"key": "message_id", "range": {"lte": int(max_message_id)}})
            should.append({"must": must})
        result: JSON = {"should": should}
        if not include_reasoning:
            result["must_not"] = [{"key": "channel", "match": {"value": "reasoning"}}]
        return result

    async def upsert_lexical(self, conversation_id: str, chunks: list[JSON]) -> None:
        points = []
        for chunk in chunks:
            if chunk["conversation_id"] != conversation_id:
                raise ProtocolError("Cross-conversation point rejected")
            payload = {key: chunk[key] for key in ("conversation_id", "message_id", "channel", "ordinal", "start_char", "end_char", "text")}
            payload["schema_version"] = 1
            points.append({"id": chunk["id"], "vector": {}, "payload": payload})
        if points:
            await self._request("PUT", self.collection_path + "/points?wait=true", {"points": points})

    async def delete(self, conversation_id: str, ids: list[str]) -> None:
        if ids:
            scope = self.scope(conversation_id)
            scope["must"].append({"has_id": ids})
            await self._request("POST", self.collection_path + "/points/delete?wait=true", {"filter": scope})

    async def delete_conversation(self, conversation_id: str) -> None:
        await self._request("POST", self.collection_path + "/points/delete?wait=true",
                            {"filter": self.scope(conversation_id)})

    async def update_dense(self, conversation_id: str, point_id: str, vector: list[float]) -> None:
        # Update-only operation cannot recreate an evicted point. The filter is checked
        # by retrieval before this write; caller holds the per-conversation memory lease.
        _, response = await self._request("POST", self.collection_path + "/points", {
            "ids": [point_id], "with_payload": ["conversation_id"], "with_vector": False,
        })
        points = response.get("result", [])
        if len(points) != 1 or points[0].get("payload", {}).get("conversation_id") != conversation_id:
            raise ProtocolError("Dense update rejected for missing or foreign point")
        await self._request("PUT", self.collection_path + "/points/vectors?wait=true", {
            "points": [{"id": point_id, "vector": {self.vector_name: vector}}],
        })

    async def search(self, scopes: list[tuple[str, int | None]], query: str, *,
                     vector: list[float] | None,
                     mode: str, include_reasoning: bool, limit: int) -> list[JSON]:
        scope = self.lineage_filter(scopes, include_reasoning)
        body: JSON = {"filter": scope, "limit": limit, "with_payload": True, "with_vector": False}
        if vector is not None and mode == "hybrid":
            body.update(prefetch=[
                {"query": {"text": query}, "using": "text", "filter": scope, "limit": max(limit * 2, 20)},
                {"query": vector, "using": self.vector_name, "filter": scope, "limit": max(limit * 2, 20)},
            ], query={"fusion": "rrf"})
        elif vector is not None and mode == "semantic":
            body.update(query=vector, using=self.vector_name)
        else:
            body.update(query={"text": query}, using="text")
        _, response = await self._request("POST", self.collection_path + "/points/query", body)
        points = response.get("result", {}).get("points", [])
        allowed = {cid: maximum for cid, maximum in scopes}
        for point in points:
            payload = point.get("payload", {})
            owner = payload.get("conversation_id")
            if owner not in allowed:
                raise ProtocolError(
                    "Qdrant returned a foreign conversation despite the mandatory filter")
            maximum = allowed[owner]
            if maximum is not None and int(payload.get("message_id") or 0) > maximum:
                raise ProtocolError(
                    "Qdrant returned history beyond the branch point")
        return points

    async def point_ids(self, conversation_id: str) -> set[str]:
        found: set[str] = set()
        offset = None
        while True:
            body: JSON = {"filter": self.scope(conversation_id), "limit": 256, "with_payload": False, "with_vector": False}
            if offset is not None:
                body["offset"] = offset
            _, response = await self._request("POST", self.collection_path + "/points/scroll", body)
            result = response["result"]
            found.update(str(p["id"]) for p in result["points"])
            offset = result.get("next_page_offset")
            if offset is None:
                return found
