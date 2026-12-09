from __future__ import annotations

import asyncio
import copy
import hashlib
import math
import re
from collections import Counter, deque
from typing import Any

from continuum_agent import Completion
from continuum_agent.errors import IndexUnavailable, ProtocolError
from continuum_agent.types import JSON, json_text

SUMMARY = """<analysis>Internal summarizer work must not enter the active handoff.</analysis>
<summary>
1. Conversation Overview: Complete the user's implementation task; preserve the original requirements.
2. Technical Foundation: Python application with persisted tool outputs and an external executor.
3. Codebase Status: Work is in progress; inspect the original transcript for exact source.
4. Problem Resolution: Keep confirmed results separate from hypotheses.
5. Progress Tracking: Earlier commands completed; remaining steps still require verification.
6. Active Work State: Continue the latest pending operation without repeating completed effects.
7. Recent Operations: The terminal and skill callbacks returned results preserved in history.
8. Continuation Plan: Use the retained latest round, retrieve exact details as needed, then verify.
</summary>"""


def call(name: str, arguments: JSON | str, call_id: str = "call_1") -> JSON:
    return {"id": call_id, "type": "function", "function": {
        "name": name, "arguments": json_text(arguments) if isinstance(arguments, dict) else arguments,
    }}


def tool_completion(name: str, arguments: JSON | str, call_id: str = "call_1", *, reasoning: str = "") -> Completion:
    calls = [call(name, arguments, call_id)]
    return Completion("", reasoning, calls, "tool_calls", {}, {"test_provider": True, "reasoning_content": reasoning})


def job_call(code: str, call_id: str = "call_1", *, action: str = "status", **arguments: Any) -> Completion:
    """The model calls ``background_jobs`` on one job, by its short code."""
    return tool_completion("background_jobs", {"action": action, "ids": [code], **arguments}, call_id)


def job_entry(content: str) -> JSON:
    """The first job of a ``background_jobs`` reply."""
    import json
    return json.loads(content)["jobs"][0]


async def code_of(sdk: Any, job_id: str, conversation_id: str = "c") -> str:
    """The short code the model sees for a job."""
    return (await sdk.store.get_job(conversation_id, job_id))["code"]


class TestCounter:
    __test__ = False
    def count(self, messages: list[JSON], tools: list[JSON] | None = None) -> int:
        # Deterministic synthetic tokenizer for tests, NOT the production fallback.
        return (len(json_text({"messages": messages, "tools": tools or []}).encode()) + 3) // 4 + 8 * len(messages)


class ScriptedModel:
    def __init__(self, responses: list[Any], summaries: list[Any] | None = None) -> None:
        self.responses = deque(responses)
        self.summaries = deque(summaries or [])
        self.calls: list[JSON] = []

    async def complete(self, messages: list[JSON], *, tools=None, max_output_tokens: int, summarizing: bool = False) -> Completion:
        self.calls.append(copy.deepcopy({"messages": messages, "tools": tools, "summarizing": summarizing, "max_output_tokens": max_output_tokens}))
        if summarizing:
            value = self.summaries.popleft() if self.summaries else Completion(SUMMARY, "summary reasoning", raw={"content": SUMMARY, "reasoning_content": "summary reasoning"})
        else:
            if not self.responses:
                raise AssertionError("Unexpected model request: no scripted response remains")
            value = self.responses.popleft()
        if isinstance(value, Exception):
            raise value
        if callable(value):
            value = value(messages)
        if asyncio.iscoroutine(value):
            value = await value
        return value


class EchoModel:
    async def complete(self, messages, *, tools=None, max_output_tokens=100, summarizing=False):
        if summarizing:
            return Completion(SUMMARY)
        await asyncio.sleep(0)
        user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        return Completion("answer: " + user)


class FakeEmbedder:
    infrastructure_identity = "test.shared.FakeEmbedder"
    def __init__(self, dimensions: int = 4) -> None:
        self.dimensions = dimensions
        self.calls: list[list[str]] = []
        self.failure: Exception | None = None
        self.started: asyncio.Event | None = None
        self.release: asyncio.Event | None = None

    async def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls.append(texts)
        if self.started:
            self.started.set()
        if self.release:
            await self.release.wait()
        if self.failure:
            raise self.failure
        vectors = []
        for text in texts:
            vector = [0.01] * self.dimensions
            for word in re.findall(r"\w+", text.lower()):
                normalized = {"scarlet": "red", "crimson": "red", "automobile": "car"}.get(word, word)
                index = int(hashlib.sha256(normalized.encode()).hexdigest()[:8], 16) % self.dimensions
                vector[index] += 1
            norm = math.sqrt(sum(v * v for v in vector))
            vectors.append([v / norm for v in vector])
        return vectors


class FakeIndex:
    infrastructure_identity = "test.shared.FakeIndex"
    """Test double only. It is never imported by the production package."""
    def __init__(self) -> None:
        self.points: dict[str, JSON] = {}
        self.operations: list[tuple] = []
        self.fail_upsert = False
        self.fail_delete = False
        self.initialized = False

    async def initialize(self) -> None:
        self.initialized = True

    async def close(self) -> None:
        pass

    async def upsert_lexical(self, conversation_id: str, chunks: list[JSON]) -> None:
        if self.fail_upsert:
            raise IndexUnavailable("synthetic upsert failure")
        for chunk in chunks:
            assert chunk["conversation_id"] == conversation_id
            self.points[chunk["id"]] = {"id": chunk["id"], "payload": copy.deepcopy(chunk), "vector": None}
        self.operations.append(("lexical", conversation_id, [c["id"] for c in chunks]))

    async def delete(self, conversation_id: str, ids: list[str]) -> None:
        if self.fail_delete:
            raise IndexUnavailable("synthetic delete failure")
        for point_id in ids:
            if point_id in self.points and self.points[point_id]["payload"]["conversation_id"] == conversation_id:
                del self.points[point_id]
        self.operations.append(("delete", conversation_id, ids))

    async def delete_conversation(self, conversation_id: str) -> None:
        await self.delete(conversation_id, list(await self.point_ids(conversation_id)))

    async def update_dense(self, conversation_id: str, point_id: str, vector: list[float]) -> None:
        if point_id not in self.points or self.points[point_id]["payload"]["conversation_id"] != conversation_id:
            raise ProtocolError("missing/foreign point")
        self.points[point_id]["vector"] = vector
        self.operations.append(("dense", conversation_id, point_id))

    async def point_ids(self, conversation_id: str) -> set[str]:
        return {key for key, value in self.points.items() if value["payload"]["conversation_id"] == conversation_id}

    async def search(self, scopes: list[tuple[str, int | None]], query: str, *, vector, mode, include_reasoning, limit):
        self.operations.append(("search", scopes, mode, include_reasoning))
        allowed = {cid: maximum for cid, maximum in scopes}

        def in_scope(point: JSON) -> bool:
            payload = point["payload"]
            owner = payload["conversation_id"]
            if owner not in allowed:
                return False
            maximum = allowed[owner]
            return maximum is None or int(payload["message_id"]) <= maximum

        candidates = [p for p in self.points.values() if in_scope(p)
                      and (include_reasoning or p["payload"]["channel"] != "reasoning")]
        terms = set(re.findall(r"\w+", query.lower()))
        tokenized = {p["id"]: Counter(re.findall(r"\w+", p["payload"]["text"].lower())) for p in candidates}
        avg = sum(sum(v.values()) for v in tokenized.values()) / max(1, len(candidates)) or 1
        lexical = []
        dense = []
        for point in candidates:
            counts = tokenized[point["id"]]
            score = 0.0
            for term in terms:
                tf = counts[term]
                if tf:
                    df = sum(term in counts_ for counts_ in tokenized.values())
                    idf = math.log(1 + (len(candidates) - df + 0.5) / (df + 0.5))
                    score += idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * sum(counts.values()) / avg))
            if score:
                lexical.append((point["id"], score))
            if vector is not None and point["vector"] is not None:
                dense.append((point["id"], sum(a * b for a, b in zip(vector, point["vector"], strict=True))))
        lexical.sort(key=lambda x: -x[1])
        dense.sort(key=lambda x: -x[1])
        if mode == "hybrid" and vector is not None:
            scores: dict[str, float] = {}
            for ranking in (lexical, dense):
                for rank, (point_id, _) in enumerate(ranking):
                    scores[point_id] = scores.get(point_id, 0) + 1 / (rank + 2)
            ranking = sorted(scores.items(), key=lambda x: -x[1])
        else:
            ranking = dense if mode == "semantic" and vector is not None else lexical
        return [{"id": point_id, "score": score, "payload": copy.deepcopy(self.points[point_id]["payload"])} for point_id, score in ranking[:limit]]
