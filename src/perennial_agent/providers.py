from __future__ import annotations

import asyncio
import hashlib
import json
import math
import random
import re
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol

import httpx

from . import telemetry
from .admission import normalized_endpoint
from .config import EmbeddingConfig, EndpointConfig
from .errors import (
    ProtocolError,
    ProviderConnectionError,
    ProviderContextOverflow,
    ProviderError,
    ProviderRateLimited,
)
from .types import JSON, ChatModel, Completion, json_text

# A host-supplied classifier for provider error shapes this adapter does not know.
# It must inspect the status code and parsed body only, and return ``None`` to defer to
# the built-in rules. It must not log or echo the body: error payloads can contain the
# prompt or credentials.
ErrorNormalizer = Callable[[int, object], ProviderError | None]

# Codes/type names that a provider uses for "the request did not fit". `type` is checked
# as well as `code` because the same condition is reported in either field by different
# OpenAI-compatible servers; recognising only one shape meant recovery never started and
# an overflow surfaced as a generic ProviderError.
CONTEXT_OVERFLOW_CODES = frozenset({
    "context_length_exceeded",
    "context_window_exceeded",
    "model_context_window_exceeded",
    "exceeded_context_length",
})
# Last-resort message match, deliberately narrow: it only fires for HTTP 400/413/422 and
# only for phrases that name context length. It must never classify every bad request as
# an overflow, because that would trigger a compaction loop on a malformed payload.
_CONTEXT_MESSAGE = re.compile(
    r"(?:maximum context length(?: is| of)?\s*\d+|"
    r"context (?:length|window).{0,80}(?:exceed|too (?:long|large)|limit)|"
    r"exceed.{0,80}context (?:length|window)|prompt (?:is )?too long|"
    r"input (?:is )?too long|reduce the length of the (?:messages|prompt))",
    re.IGNORECASE,
)
# Provider-reported capacity fields. Only integers are accepted: a provider that reports
# a string or an object here is telling us nothing usable, and guessing is worse than
# falling back to a geometric decrease.
_LIMIT_FIELDS = ("context_window", "context_length", "limit", "max_context_tokens")


def _mapping(value: object) -> JSON:
    return value if isinstance(value, dict) else {}


def _token_limit(*candidates: JSON) -> int | None:
    for candidate in candidates:
        for field in _LIMIT_FIELDS:
            value = candidate.get(field)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
    return None


def provider_error_from_body(status_code: int, body: object) -> ProviderError | None:
    """Classify a provider error body, or return ``None`` to use the status default.

    Only shapes are inspected; the body is never logged, echoed into an exception
    message, or persisted. A body that is not a JSON object, or that carries no
    recognisable shape, is treated as a plain rejection.
    """
    payload = _mapping(body)
    error = _mapping(payload.get("error")) or payload
    detail = (_mapping(error.get("details")) or _mapping(error.get("detail"))
              or _mapping(payload.get("details")) or _mapping(payload.get("detail")))
    codes = (error.get("code"), error.get("type"), detail.get("code"), detail.get("type"))
    if status_code in {400, 413, 422} and any(
            isinstance(code, str) and code.strip().lower() in CONTEXT_OVERFLOW_CODES
            for code in codes):
        return ProviderContextOverflow(
            "Provider rejected the context budget", status_code=status_code,
            limit_tokens=_token_limit(error, detail, payload))
    message = (error.get("message") or detail.get("message") or payload.get("message")
               or payload.get("detail") or "")
    if status_code in {400, 413, 422} and isinstance(message, str) \
            and _CONTEXT_MESSAGE.search(message):
        return ProviderContextOverflow(
            "Provider rejected the context budget", status_code=status_code,
            limit_tokens=_token_limit(error, detail, payload))
    return None


def provider_rejection(status_code: int, body: object) -> ProviderError:
    payload = _mapping(body)
    error = _mapping(payload.get("error")) or payload
    def string(name: str) -> str | None:
        value = error.get(name)
        return value if isinstance(value, str) else None
    return ProviderError("Model endpoint rejected request", status_code=status_code,
        error_type=string("type"), error_code=string("code"), provider_message=string("message"))


@dataclass(frozen=True, slots=True)
class KeyLease:
    """The API key of one request. ``secret`` is ``None`` for an endpoint without keys."""

    id: str
    secret: str | None = dataclass_field(repr=False)
    label: str = ""


class KeySource(Protocol):
    """Several API keys for one endpoint (``vendors.VendorKeys``)."""

    async def acquire(self, excluded: set[str]) -> KeyLease | None: ...
    async def limited(self, lease: KeyLease, retry_after_seconds: float | None) -> None: ...
    async def refused(self, lease: KeyLease) -> None: ...
    async def wait_seconds(self) -> float | None: ...


@dataclass(frozen=True, slots=True)
class VendorBinding:
    """The vendor behind one endpoint of an SDK: its name for usage and, for API
    endpoints, its keys."""

    name: str
    keys: KeySource | None = None


def _retry_after_seconds(header: str, cap: float = 30.0) -> float | None:
    """Parse ``Retry-After`` (delta-seconds or HTTP-date), capped at ``cap`` seconds.

    An unparseable value returns ``None`` so the caller falls back to its own backoff
    instead of trusting a header it cannot interpret.
    """
    try:
        return min(cap, max(0.0, float(header)))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(header)
    except (TypeError, ValueError, IndexError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    return min(cap, max(0.0, (when - datetime.now(UTC)).total_seconds()))


class OpenAICompatible:
    """Small asynchronous Chat Completions / Embeddings adapter; no hosted service dependency."""

    def __init__(self, config: EndpointConfig, client: httpx.AsyncClient | None = None,
                 error_normalizer: ErrorNormalizer | None = None, *,
                 defer_rate_limits: bool = False, keys: KeySource | None = None) -> None:
        self.config = config
        self.keys = keys
        self.defer_rate_limits = defer_rate_limits
        self._owned = client is None
        # Host extension point: a deployment whose server reports overflow in a shape
        # this adapter does not recognise can supply its own classifier. Returning None
        # defers to the built-in rules, so an extension cannot accidentally swallow a
        # normal rejection.
        self.error_normalizer = error_normalizer
        self.client = client or httpx.AsyncClient(
            timeout=httpx.Timeout(config.timeout_seconds, connect=min(10, config.timeout_seconds)),
            follow_redirects=False,
        )

    async def close(self) -> None:
        if self._owned:
            await self.client.aclose()

    async def _post(self, path: str, payload: JSON) -> JSON:
        return (await self._post_keyed(path, payload))[0]

    async def _post_keyed(self, path: str, payload: JSON) -> tuple[JSON, str]:
        """The response and the label of the key that served it."""
        if self.keys is None:
            key = self.config.api_key
            return await self._request(path, payload, key.get_secret_value() if key else None), ""
        # A rate-limited or refused key was not served, so another one can take the request.
        tried: set[str] = set()
        rounds = 0
        last: ProviderError | None = None
        while True:
            lease = await self.keys.acquire(tried)
            if lease is None:
                wait = await self.keys.wait_seconds()
                if wait is None:
                    raise last or ProviderError("No usable API key for this endpoint")
                if self.defer_rate_limits:
                    raise ProviderRateLimited(min(30.0, wait))
                if rounds >= self.config.retries:
                    raise ProviderError("Model endpoint transient failures exhausted retries",
                                        status_code=429)
                rounds += 1
                await asyncio.sleep(min(30.0, wait))
                tried.clear()
                continue
            try:
                return (await self._request(path, payload, lease.secret, keyed=bool(lease.id)),
                        lease.label)
            except ProviderRateLimited as exc:
                if not lease.id:
                    raise
                await self.keys.limited(lease, exc.retry_after_seconds)
                last = exc
            except ProviderError as exc:
                if not lease.id or exc.status_code not in {401, 403}:
                    raise
                await self.keys.refused(lease)
                last = exc
            tried.add(lease.id)

    async def _request(self, path: str, payload: JSON, api_key: str | None, *,
                       keyed: bool = False) -> JSON:
        headers = {"Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = "Bearer " + api_key
        streaming = bool(payload.get("stream"))
        for attempt in range(self.config.retries + 1):
            retry_after = None
            attempt_started = time.monotonic()
            loop_started = asyncio.get_running_loop().time()
            try:
                # A streamed request is bounded by ``timeout_seconds`` only until its
                # first chunk; the guard is rescheduled afterwards (see
                # ``_stream_deltas``) so a long generation is not cut off mid-stream.
                # A non-streamed request, and an embedding, keep the total budget.
                async with asyncio.timeout(self.config.timeout_seconds) as guard:
                    async with self.client.stream("POST",
                            self.config.base_url.rstrip("/") + path,
                            json=payload, headers=headers,
                            timeout=(httpx.Timeout(
                                None, connect=min(10, self.config.timeout_seconds))
                                if streaming else self.config.timeout_seconds)) as response:
                        if response.status_code >= 400:
                            await response.aread()
                            try:
                                body: object = response.json()
                            except ValueError:
                                # A non-JSON error page is a generic rejection, not a crash.
                                body = {}
                            normalised = provider_error_from_body(response.status_code, body)
                            if normalised is None and self.error_normalizer is not None:
                                normalised = self.error_normalizer(response.status_code, body)
                            if normalised is not None:
                                raise normalised
                            if response.status_code not in {408, 425, 429, 500, 502, 503, 504}:
                                raise provider_rejection(response.status_code, body)
                            header = response.headers.get("Retry-After", "")
                            if response.status_code == 429 and keyed:
                                # Another key may be free now; this one waits as long as told.
                                raise ProviderRateLimited(_retry_after_seconds(header, cap=86400.0))
                            retry_after = _retry_after_seconds(header)
                            if response.status_code == 429 and self.defer_rate_limits:
                                raise ProviderRateLimited(retry_after)
                            if attempt == self.config.retries:
                                raise ProviderError("Model endpoint transient failures exhausted retries", status_code=response.status_code)
                        else:
                            if streaming:
                                return await self._accumulate_stream(
                                    response, started=attempt_started, guard=guard,
                                    loop_started=loop_started)
                            await response.aread()
                            try:
                                result = response.json()
                            except ValueError as exc:
                                raise ProtocolError("Model endpoint returned invalid JSON") from exc
                            if not isinstance(result, dict):
                                raise ProtocolError("Model response must be a JSON object")
                            return result
            except TimeoutError as exc:
                if not self.config.retry_ambiguous_transport:
                    raise ProviderError("Model endpoint transport failure; the request may have been processed") from exc
                if attempt == self.config.retries:
                    raise ProviderError("Model endpoint transport retries exhausted") from exc
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                connecting = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
                if connecting and attempt == self.config.retries:
                    raise ProviderConnectionError("Model endpoint connection retries exhausted") from exc
                if not connecting and not self.config.retry_ambiguous_transport:
                    # The server may have finished generating before the connection
                    # failed; a retry could bill and record a second full completion.
                    raise ProviderError(
                        "Model endpoint transport failure; the request may have been processed"
                    ) from exc
                if attempt == self.config.retries:
                    raise ProviderError("Model endpoint transport retries exhausted") from exc
            delay = retry_after if retry_after is not None else self.config.retry_base_seconds * 2**attempt
            await asyncio.sleep(delay * (1 + random.random() * 0.1))
        raise AssertionError("unreachable")

    async def _stream_deltas(self, response: httpx.Response,
                             guard: asyncio.Timeout | None = None,
                             started: float | None = None,
                             loop_started: float | None = None) -> AsyncIterator[JSON]:
        """Only a DONE marker completes a stream; EOF must never commit partial output."""
        lines = response.aiter_lines().__aiter__()
        pending: list[str] = []
        first = self.config.first_token_timeout_seconds
        deadline = time.monotonic() + first if first is not None else None
        awaiting_first_chunk = True
        while True:
            ended = False
            try:
                # ``timeout(None)`` applies no local deadline. The enclosing request
                # guard bounds the wait for the first chunk; after that only this idle
                # gap and the optional generation cap apply.
                timeout = max(0, deadline - time.monotonic()) if deadline is not None else None
                async with asyncio.timeout(timeout):
                    line = await anext(lines)
            except StopAsyncIteration:
                line, ended = "", True
            except TimeoutError as exc:
                raise httpx.ReadTimeout("Model stream stalled") from exc
            if line.startswith("data:"):
                pending.append(line[5:].lstrip(" "))
            elif not line and pending:
                data = "\n".join(pending)
                pending.clear()
                if data.strip() == "[DONE]":
                    return
                try:
                    chunk = json.loads(data)
                except ValueError as exc:
                    raise ProtocolError("Malformed streaming response") from exc
                if not isinstance(chunk, dict):
                    raise ProtocolError("Streaming chunk must be an object")
                yield chunk
                if awaiting_first_chunk and guard is not None:
                    # The first chunk proves the endpoint is generating. From here the
                    # idle timeout proves liveness, so the whole-request budget is
                    # replaced by the optional total generation cap (or removed).
                    # ``reschedule`` expects an ABSOLUTE event-loop time, so elapsed
                    # time is measured on that same clock; mixing it with the monotonic
                    # clock put the deadline in the past and aborted every stream.
                    awaiting_first_chunk = False
                    cap = self.config.max_generation_seconds
                    if cap is None:
                        guard.reschedule(None)
                    else:
                        loop_now = asyncio.get_running_loop().time()
                        base = loop_now if loop_started is None else loop_started
                        guard.reschedule(loop_now + max(0.0, cap - (loop_now - base)))
                deadline = time.monotonic() + self.config.stream_idle_timeout_seconds
            if ended:
                raise httpx.ReadError("Model stream ended without DONE")

    async def _accumulate_stream(self, response: httpx.Response, *, started: float | None = None,
                                 guard: asyncio.Timeout | None = None,
                                 loop_started: float | None = None) -> JSON:
        content: list[str] = []
        reasoning: list[str] = []
        calls: dict[int, JSON] = {}
        result: JSON = {"id": None, "model": self.config.model}
        usage: JSON = {}
        finish_reason: str | None = None
        started = time.monotonic() if started is None else started
        first_token = True
        async for chunk in self._stream_deltas(
                response, guard=guard, started=started, loop_started=loop_started):
            if chunk.get("id") is not None:
                result["id"] = chunk["id"]
            if chunk.get("model") is not None:
                result["model"] = chunk["model"]
            if chunk.get("service_tier") is not None:
                result["service_tier"] = chunk["service_tier"]
            if chunk.get("usage") is not None:
                if not isinstance(chunk["usage"], dict):
                    raise ProtocolError("Malformed streaming usage")
                usage = chunk["usage"]
            choices = chunk.get("choices", [])
            if not isinstance(choices, list):
                raise ProtocolError("Malformed streaming choices")
            for choice in choices:
                if not isinstance(choice, dict) or choice.get("index", 0) != 0:
                    raise ProtocolError("Only one streaming choice is supported")
                if choice.get("finish_reason") is not None:
                    finish_reason = choice["finish_reason"]
                    if not isinstance(finish_reason, str) or not finish_reason:
                        raise ProtocolError("Malformed streaming finish reason")
                delta = choice.get("delta", {})
                if not isinstance(delta, dict) or delta.get("role", "assistant") != "assistant":
                    raise ProtocolError("Malformed streaming delta")
                if first_token and any(delta.get(key) for key in ("content", "reasoning_content", "reasoning", "tool_calls")):
                    telemetry.observe("generation.first_token", time.monotonic() - started,
                                      endpoint=normalized_endpoint(self.config.base_url))
                    first_token = False
                for value, target in ((delta.get("content"), content),
                                      (delta.get("reasoning_content") or delta.get("reasoning"), reasoning)):
                    if value is not None:
                        if not isinstance(value, str):
                            raise ProtocolError("Streaming response must contain text")
                        target.append(value)
                fragments = delta.get("tool_calls")
                if fragments is None:
                    fragments = []
                if not isinstance(fragments, list):
                    raise ProtocolError("Malformed streaming tool calls")
                for fragment in fragments:
                    if not isinstance(fragment, dict):
                        raise ProtocolError("Malformed streaming tool fragment")
                    index = fragment.get("index")
                    if isinstance(index, bool) or not isinstance(index, int) or index < 0:
                        raise ProtocolError("Malformed streaming tool index")
                    call = calls.setdefault(index, {"function": {"name": "", "arguments": ""}})
                    for field in ("id", "type"):
                        value = fragment.get(field)
                        if value is not None:
                            if not isinstance(value, str) or (field in call and call[field] != value):
                                raise ProtocolError("Conflicting streaming tool identity")
                            call[field] = value
                    function = fragment.get("function", {})
                    if not isinstance(function, dict):
                        raise ProtocolError("Malformed streaming function")
                    for field in ("name", "arguments"):
                        value = function.get(field)
                        if value is not None:
                            if not isinstance(value, str):
                                raise ProtocolError("Malformed streaming function fragment")
                            call["function"][field] += value
        if finish_reason is None:
            raise httpx.ReadError("Model stream ended without a finish reason")
        result.update(usage=usage, choices=[{"index": 0, "finish_reason": finish_reason,
            "message": {"role": "assistant", "content": "".join(content),
                        "reasoning_content": "".join(reasoning),
                        "tool_calls": [calls[index] for index in sorted(calls)]}}])
        return result

    async def complete(
        self,
        messages: list[JSON],
        *,
        tools: list[JSON] | None = None,
        max_output_tokens: int,
        summarizing: bool = False,
    ) -> Completion:
        payload: JSON = {
            **self.config.extra_body,
            "model": self.config.model,
            "messages": messages,
            "stream": self.config.stream,
            "max_completion_tokens": max_output_tokens,
        }
        if self.config.stream:
            payload["stream_options"] = {"include_usage": True}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "none" if summarizing else "auto"
        if summarizing:
            payload["temperature"] = 0
        data, key = await self._post_keyed("/chat/completions", payload)
        try:
            choice = data["choices"][0]
            message = choice["message"]
            if message.get("role") != "assistant":
                raise ValueError("role")
            content = message.get("content") or ""
            reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
            if not isinstance(content, str) or not isinstance(reasoning, str):
                raise ValueError("text-only endpoint required")
            tool_calls = message.get("tool_calls") or []
            if not isinstance(tool_calls, list):
                raise ValueError("tool_calls")
            ids: set[str] = set()
            for call in tool_calls:
                if call.get("type") != "function" or not isinstance(call.get("id"), str) or not call["id"]:
                    raise ValueError("tool call identifier")
                if call["id"] in ids:
                    raise ValueError("duplicate tool call identifier")
                ids.add(call["id"])
                if not isinstance(call["function"]["name"], str) or not call["function"]["name"] or not isinstance(call["function"]["arguments"], str):
                    raise ValueError("tool call fields")
            finish_reason = choice.get("finish_reason") or "stop"
            if not isinstance(finish_reason, str):
                raise ValueError("finish_reason")
            # Preserve the complete provider response, including any extra reasoning fields.
            return Completion(content, reasoning, tool_calls, finish_reason, data.get("usage") or {},
                              data, key)
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
            raise ProtocolError("Malformed Chat Completions response") from exc

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not isinstance(self.config, EmbeddingConfig):
            raise TypeError("EmbeddingConfig is required for embedding requests")
        if not texts:
            return []
        data = await self._post("/embeddings", {
            **self.config.extra_body,
            "model": self.config.model,
            "input": texts,
            "encoding_format": "float",
        })
        try:
            entries = data["data"]
            if not isinstance(entries, list) or len(entries) != len(texts):
                raise ValueError("batch length")
            by_index = {entry["index"]: entry["embedding"] for entry in entries}
            if set(by_index) != set(range(len(texts))):
                raise ValueError("indices")
            vectors = [by_index[i] for i in range(len(texts))]
            for vector in vectors:
                if len(vector) != self.config.dimensions:
                    raise ValueError("dimensions")
                if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in vector):
                    raise ValueError("non-finite component")
                if not any(v != 0 for v in vector):
                    raise ValueError("zero vector")
            return [[float(v) for v in vector] for vector in vectors]
        except (KeyError, TypeError, ValueError) as exc:
            raise ProtocolError("Invalid embedding batch, indices, dimensions, or numeric values") from exc


def _responses_content(content: object) -> object:
    """Translate one chat message's content into Responses-API input content.

    A string stays a string. A list of SDK-rendered parts is mapped one-for-one: text
    to ``input_text``, an image data URL to ``input_image``, and a PDF file part to
    ``input_file``. The SDK only emits those three part types.
    """
    if not isinstance(content, list):
        return content
    parts: list[JSON] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            parts.append({"type": "input_text", "text": part.get("text") or ""})
        elif kind == "image_url":
            url = _mapping(part.get("image_url")).get("url")
            if isinstance(url, str):
                parts.append({"type": "input_image", "image_url": url})
        elif kind == "file":
            file = _mapping(part.get("file"))
            data = file.get("file_data")
            if isinstance(data, str):
                item: JSON = {"type": "input_file", "file_data": data}
                if isinstance(file.get("filename"), str):
                    item["filename"] = file["filename"]
                parts.append(item)
    return parts


def _responses_input(messages: list[JSON]) -> list[JSON]:
    """Translate the SDK's chat transcript into Responses-API input items.

    Tool replies become ``function_call_output`` items and assistant tool calls become
    ``function_call`` items, which is the same conversation expressed in the other
    dialect. Replayed reasoning is not sent: raw reasoning cannot be reconstructed
    statelessly, and the provider rejects invented reasoning items.
    """
    items: list[JSON] = []
    for message in messages:
        role = message.get("role")
        if role == "tool":
            call_id = message.get("tool_call_id")
            if call_id:
                items.append({"type": "function_call_output", "call_id": call_id,
                              "output": str(message.get("content") or "")})
            continue
        content = _responses_content(message.get("content"))
        calls = message.get("tool_calls") or []
        if role == "assistant" and calls:
            if content:
                items.append({"role": "assistant", "content": content})
            for call in calls:
                function = _mapping(call.get("function"))
                items.append({
                    "type": "function_call",
                    "call_id": call.get("id") or "",
                    "name": function.get("name") or "",
                    "arguments": function.get("arguments") or "{}",
                })
            continue
        items.append({"role": role or "user", "content": content})
    return items


def _responses_tools(tools: list[JSON]) -> list[JSON]:
    """Chat tool schemas share the function shape; only the envelope differs."""
    converted: list[JSON] = []
    for tool in tools:
        function = _mapping(tool.get("function"))
        if not function:
            continue
        definition: JSON = {"type": "function", "name": function.get("name") or "",
                            "parameters": function.get("parameters") or {"type": "object"}}
        if function.get("description"):
            definition["description"] = function["description"]
        converted.append(definition)
    return converted


def _completion_from_responses(data: JSON) -> Completion:
    """Parse Responses output items into the SDK's ``Completion``.

    ``finish_reason`` is derived from the item types and ``status``: a function call
    maps to ``tool_calls`` (the agent loop's trigger), an incomplete response maps to
    ``length`` (so the truncation policy applies), anything else is ``stop``.
    """
    texts: list[str] = []
    reasoning: list[str] = []
    calls: list[JSON] = []
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "message":
            for part in item.get("content") or []:
                if not isinstance(part, dict):
                    continue
                if part.get("type") == "output_text":
                    texts.append(str(part.get("text") or ""))
                elif part.get("type") == "refusal":
                    texts.append(str(part.get("refusal") or ""))
        elif kind == "function_call":
            call_id = item.get("call_id") or item.get("id")
            if not isinstance(call_id, str) or not call_id:
                raise ValueError("function_call without an id")
            calls.append({"id": call_id, "type": "function", "function": {
                "name": str(item.get("name") or ""),
                "arguments": str(item.get("arguments") or "{}")}})
        elif kind == "reasoning":
            for part in item.get("summary") or []:
                if isinstance(part, dict) and part.get("type") == "summary_text":
                    reasoning.append(str(part.get("text") or ""))
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in {"reasoning_text", "text"}:
                    reasoning.append(str(part.get("text") or ""))
    status = str(data.get("status") or "completed")
    finish = "tool_calls" if calls else ("length" if status == "incomplete" else "stop")
    usage = _mapping(data.get("usage"))
    mapped: JSON = {}
    for source, target in (("input_tokens", "prompt_tokens"),
                           ("output_tokens", "completion_tokens"),
                           ("total_tokens", "total_tokens")):
        value = usage.get(source)
        if isinstance(value, int) and not isinstance(value, bool):
            mapped[target] = value
    # Kept whole: cache writes, lifetimes and audio counts are read from them.
    for source, target in (("input_tokens_details", "prompt_tokens_details"),
                           ("output_tokens_details", "completion_tokens_details")):
        if _mapping(usage.get(source)):
            mapped[target] = usage[source]
    return Completion(
        content="".join(texts), reasoning="\n".join(text for text in reasoning if text),
        tool_calls=calls, finish_reason=finish, usage=mapped, raw=data)


class OpenAIResponses(OpenAICompatible):
    """``ChatModel`` over the OpenAI Responses API (``POST /responses``).

    Some reasoning models reject function tools on ``/chat/completions`` unless reasoning
    is disabled. Their ``/responses`` endpoint accepts tools and a reasoning effort, so
    this adapter lets a host use a capable model without turning reasoning off. Set it
    per endpoint with ``EndpointConfig(api_style="responses")`` and pass
    ``extra_body={"reasoning": {"effort": "low"}}`` (or ``medium``/``high``).

    Requests are non-streaming: the provider's streaming events are a second protocol
    with its own assembly rules, and a host that needs streaming can inject its own
    ``ChatModel``. ``timeout_seconds`` is therefore the whole generation budget, so raise
    it for a slow high-effort model. Error classification, retries, admission feedback
    and context-overflow recovery are inherited unchanged.
    """

    async def complete(
        self,
        messages: list[JSON],
        *,
        tools: list[JSON] | None = None,
        max_output_tokens: int,
        summarizing: bool = False,
    ) -> Completion:
        payload: JSON = {
            **self.config.extra_body,
            "model": self.config.model,
            "input": _responses_input(messages),
            "max_output_tokens": max_output_tokens,
            # The SDK keeps the transcript; the provider must not retain a second copy.
            "store": False,
            "stream": False,
        }
        if tools:
            converted = _responses_tools(tools)
            if converted:
                payload["tools"] = converted
                payload["tool_choice"] = "none" if summarizing else "auto"
        data, key = await self._post_keyed("/responses", payload)
        try:
            if not isinstance(data, dict):
                raise ValueError("response")
            return replace(_completion_from_responses(data), key=key)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise ProtocolError("Malformed Responses API response") from exc


class OwnedChatModel(ChatModel, Protocol):
    """A model the SDK constructed and therefore closes."""

    async def close(self) -> None: ...


def build_chat_model(endpoint: EndpointConfig, *,
                     error_normalizer: ErrorNormalizer | None = None,
                     defer_rate_limits: bool = False,
                     keys: KeySource | None = None) -> OwnedChatModel:
    """The adapter an endpoint's ``api_style`` selects."""
    if endpoint.api_style == "claude_code":
        # Imported here: it needs the optional ``claude-code`` extra.
        from .claude_code import ClaudeCodeModel
        return ClaudeCodeModel(endpoint)
    factory = OpenAIResponses if endpoint.api_style == "responses" else OpenAICompatible
    return factory(endpoint, error_normalizer=error_normalizer,
                   defer_rate_limits=defer_rate_limits, keys=keys)


class ConservativeTokenCounter:
    """Pessimistic UTF-8 byte budgeting; replace with your server's exact tokenizer/template.

    This deliberately does not pretend that a generic characters/4 estimate is exact.
    The extra framing reserve is still model-dependent; configure a safety margin.
    """

    def count(self, messages: list[JSON], tools: list[JSON] | None = None) -> int:
        return len(json_text({"messages": messages, "tools": tools or []}).encode("utf-8")) + 32 * len(messages) + 64


class HuggingFaceTokenCounter:
    """Local-only tokenizer with the same chat template as the inference server.

    No remote code is trusted and no model/tokenizer is downloaded. Construct off the
    request path; loading a tokenizer is synchronous. Install the `tokenizer` extra.
    """

    def __init__(self, local_path: str, **template_kwargs: Any) -> None:
        from transformers import AutoTokenizer
        self.tokenizer = AutoTokenizer.from_pretrained(local_path, local_files_only=True, trust_remote_code=False)
        self.template_kwargs = template_kwargs
        self.context_profile = hashlib.sha256(json_text({
            "path": str(Path(local_path).resolve()),
            "template": getattr(self.tokenizer, "chat_template", None),
            "options": template_kwargs,
        }).encode()).hexdigest()

    def count(self, messages: list[JSON], tools: list[JSON] | None = None) -> int:
        tokens = self.tokenizer.apply_chat_template(
            messages,
            tools=tools or None,
            tokenize=True,
            add_generation_prompt=True,
            **self.template_kwargs,
        )
        return len(tokens)
