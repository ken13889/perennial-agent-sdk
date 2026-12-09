"""Streaming responses commit only after a finish reason and DONE marker."""
import asyncio
import json
import time

import httpx
import pytest

from perennial_agent import (
    EndpointConfig,
    OpenAICompatible,
    ProtocolError,
    ProviderConnectionError,
    ProviderError,
)


def delta(value, finish=None):
    return {"id": "completion-1", "model": "served-model", "choices": [
        {"index": 0, "delta": value, "finish_reason": finish}]}


def sse(chunks, done=True):
    return b"".join(("data: " + json.dumps(chunk) + "\n\n").encode() for chunk in chunks) + (
        b"data: [DONE]\n\n" if done else b"")


class Body(httpx.AsyncByteStream):
    def __init__(self, parts):
        self.parts = parts
        self.closed = False

    async def __aiter__(self):
        for delay, value in self.parts:
            if delay:
                await asyncio.sleep(delay)
            if isinstance(value, Exception):
                raise value
            yield value

    async def aclose(self):
        self.closed = True


async def test_stream_assembles_content_reasoning_parallel_tools_and_usage():
    chunks = [
        delta({"role": "assistant", "content": "hel", "reasoning_content": "think "}),
        delta({"content": "lo", "reasoning": "more", "tool_calls": [
            {"index": 1, "id": "b", "type": "function", "function": {"name": "second", "arguments": "{\"b\":"}},
            {"index": 0, "id": "a", "type": "function", "function": {"name": "first", "arguments": "{\"a\":"}}]}),
        delta({"tool_calls": [{"index": 0, "function": {"arguments": "1}"}},
                              {"index": 1, "function": {"arguments": "2}"}}]}, "tool_calls"),
        {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20}},
    ]
    seen = []
    def handle(request):
        seen.append(json.loads(request.content))
        # Fragment bytes independently of SSE events to exercise HTTP line buffering.
        payload = sse(chunks)
        return httpx.Response(200, stream=Body([(0, payload[:11]), (0, payload[11:])]))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        completion = await OpenAICompatible(EndpointConfig(), client).complete([], max_output_tokens=100)
    assert completion.content == "hello" and completion.reasoning == "think more"
    assert [c["id"] for c in completion.tool_calls] == ["a", "b"]
    assert [json.loads(c["function"]["arguments"]) for c in completion.tool_calls] == [{"a": 1}, {"b": 2}]
    assert completion.finish_reason == "tool_calls" and completion.usage["total_tokens"] == 20
    assert completion.raw["id"] == "completion-1" and completion.raw["model"] == "served-model"
    assert completion.raw["choices"][0]["message"]["role"] == "assistant"
    assert seen[0]["stream"] is True and seen[0]["stream_options"] == {"include_usage": True}


@pytest.mark.parametrize("chunks,done", [([delta({"content": "partial"}, "stop")], False),
                                         ([delta({"content": "partial"})], True)])
async def test_incomplete_stream_is_an_ambiguous_transport_failure(chunks, done):
    calls = []
    body = Body([(0, sse(chunks, done))])
    def handle(request):
        calls.append(request)
        return httpx.Response(200, stream=body)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ProviderError, match="may have been processed"):
            await OpenAICompatible(EndpointConfig(), client).complete([], max_output_tokens=10)
    assert len(calls) == 1 and body.closed


@pytest.mark.parametrize("idle", [False, True])
async def test_first_token_and_idle_timeouts_close_the_connection(idle):
    parts = [(0, sse([delta({"content": "partial"})], done=False))] if idle else []
    body = Body(parts + [(2, b"data: [DONE]\n\n")])
    started = time.monotonic()
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=body))) as client:
        config = EndpointConfig(first_token_timeout_seconds=0.03,
                                stream_idle_timeout_seconds=0.03, timeout_seconds=5)
        with pytest.raises(ProviderError, match="may have been processed"):
            await OpenAICompatible(config, client).complete([], max_output_tokens=10)
    assert body.closed and time.monotonic() - started < 1


@pytest.mark.parametrize("stream", [False, True])
async def test_connect_errors_retry_even_when_ambiguous_retries_are_disabled(stream):
    calls = []
    def handle(request):
        calls.append(request)
        if len(calls) < 3:
            raise httpx.ConnectError("PRIVATE_CONNECT_ERROR", request=request)
        if stream:
            return httpx.Response(200, content=sse([delta({"content": "done"}, "stop")]))
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "done"}}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        config = EndpointConfig(stream=stream, retries=2, retry_base_seconds=0)
        assert (await OpenAICompatible(config, client).complete([], max_output_tokens=10)).content == "done"
    assert len(calls) == 3


async def test_connect_exhaustion_is_distinct_from_ambiguous_transport():
    calls = 0
    def handle(request):
        nonlocal calls
        calls += 1
        raise httpx.ConnectTimeout("PRIVATE_CONNECT_TIMEOUT", request=request)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(ProviderConnectionError) as error:
            await OpenAICompatible(EndpointConfig(retries=2, retry_base_seconds=0), client).complete([], max_output_tokens=10)
    assert calls == 3 and "PRIVATE" not in str(error.value)


@pytest.mark.parametrize("retry", [False, True])
async def test_dropped_stream_retries_only_with_explicit_ambiguous_opt_in(retry):
    calls = []
    def handle(request):
        calls.append(request)
        return httpx.Response(200, stream=Body([(0, sse([delta({"content": "partial"})], done=False)),
                                               (0, httpx.ReadError("PRIVATE_DROP"))]))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        config = EndpointConfig(retries=1, retry_base_seconds=0, retry_ambiguous_transport=retry)
        with pytest.raises(ProviderError):
            await OpenAICompatible(config, client).complete([], max_output_tokens=10)
    assert len(calls) == (2 if retry else 1)


@pytest.mark.parametrize("fragment", [
    {}, {"index": True}, {"index": -1}, {"index": 0, "function": []},
    {"index": 0, "id": 12}, {"index": 0, "function": {"arguments": 1}},
    {"index": 0, "id": "a", "type": "unsupported", "function": {"name": "x", "arguments": "{}"}},
])
async def test_malformed_tool_fragments_raise_protocol_errors(fragment):
    payload = sse([delta({"tool_calls": [fragment]}, "tool_calls")])
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=payload))) as client:
        with pytest.raises(ProtocolError):
            await OpenAICompatible(EndpointConfig(), client).complete([], max_output_tokens=10)


async def test_streaming_429_preserves_retry_after(monkeypatch):
    sleeps, calls = [], []
    async def sleep(delay):
        sleeps.append(delay)
    monkeypatch.setattr("perennial_agent.providers.asyncio.sleep", sleep)
    def handle(request):
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "2"}, json={})
        return httpx.Response(200, content=sse([delta({"content": "done"}, "stop")]))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        assert (await OpenAICompatible(EndpointConfig(), client).complete([], max_output_tokens=10)).content == "done"
    assert len(calls) == 2 and len(sleeps) == 1 and 2 <= sleeps[0] <= 2.2


async def test_max_generation_seconds_bounds_an_otherwise_live_stream():
    """A stream is bounded only by the optional total cap, not by timeout_seconds."""
    body = Body([(0.02, sse([delta({"content": "x"})], done=False))] * 100)
    started = time.monotonic()
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=body))) as client:
        config = EndpointConfig(timeout_seconds=1, first_token_timeout_seconds=1,
                                stream_idle_timeout_seconds=1, max_generation_seconds=0.08)
        with pytest.raises(ProviderError, match="may have been processed"):
            await OpenAICompatible(config, client).complete([], max_output_tokens=10)
    assert body.closed and time.monotonic() - started < 1


def test_first_token_timeout_defaults_to_no_fixed_deadline():
    """A local model may legitimately spend longer than a minute before its first token."""
    config = EndpointConfig()
    assert config.first_token_timeout_seconds is None
    assert config.stream_idle_timeout_seconds == 30


def stream_segment(value, finish=None):
    return ("data: " + json.dumps(delta(value, finish)) + "\n\n").encode()


async def test_a_long_stream_is_not_cut_off_by_the_first_chunk_timeout():
    """timeout_seconds bounds the first chunk, not a whole generation still streaming."""
    parts = [
        (0, stream_segment({"content": "a"})),
        (0.08, stream_segment({"content": "b"})),
        (0.08, stream_segment({"content": "c"}, "stop")),
        (0, b"data: [DONE]\n\n"),
    ]
    body = Body(parts)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=body))) as client:
        config = EndpointConfig(timeout_seconds=0.1, stream_idle_timeout_seconds=1)
        completion = await OpenAICompatible(config, client).complete([], max_output_tokens=10)
    assert completion.content == "abc" and body.closed


async def test_max_generation_seconds_caps_a_streamed_generation():
    """An optional total cap aborts a stream that would otherwise keep going."""
    parts = [
        (0, stream_segment({"content": "a"})),
        (0.2, stream_segment({"content": "b"}, "stop")),
        (0, b"data: [DONE]\n\n"),
    ]
    body = Body(parts)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=body))) as client:
        config = EndpointConfig(timeout_seconds=5, stream_idle_timeout_seconds=5,
                                max_generation_seconds=0.08)
        with pytest.raises(ProviderError, match="may have been processed"):
            await OpenAICompatible(config, client).complete([], max_output_tokens=10)
    assert body.closed


async def test_no_first_chunk_within_timeout_seconds_aborts():
    """The first-chunk wait is still bounded when no first-token timeout is set."""
    parts = [(0.2, stream_segment({"content": "late"}, "stop")), (0, b"data: [DONE]\n\n")]
    body = Body(parts)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=body))) as client:
        config = EndpointConfig(timeout_seconds=0.05, stream_idle_timeout_seconds=5)
        with pytest.raises(ProviderError, match="may have been processed"):
            await OpenAICompatible(config, client).complete([], max_output_tokens=10)
    assert body.closed


async def test_idle_gap_after_the_first_chunk_still_aborts():
    """Once data flows, the idle timeout is what bounds a stalled stream."""
    parts = [
        (0, stream_segment({"content": "a"})),
        (0.2, stream_segment({"content": "b"}, "stop")),
        (0, b"data: [DONE]\n\n"),
    ]
    body = Body(parts)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=body))) as client:
        config = EndpointConfig(timeout_seconds=5, stream_idle_timeout_seconds=0.05)
        with pytest.raises(ProviderError, match="may have been processed"):
            await OpenAICompatible(config, client).complete([], max_output_tokens=10)
    assert body.closed


async def test_a_stream_finishing_inside_max_generation_seconds_completes():
    """A set cap must not abort a stream that finishes well inside it."""
    parts = [
        (0, stream_segment({"content": "a"})),
        (0.2, stream_segment({"content": "b"}, "stop")),
        (0, b"data: [DONE]\n\n"),
    ]
    body = Body(parts)
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=body))) as client:
        config = EndpointConfig(timeout_seconds=5, stream_idle_timeout_seconds=5,
                                max_generation_seconds=600)
        completion = await OpenAICompatible(config, client).complete([], max_output_tokens=10)
    assert completion.content == "ab" and body.closed


async def test_max_generation_seconds_aborts_at_the_cap_not_at_the_first_chunk():
    """The abort happens when the cap elapses, not right after the first chunk."""
    parts = [
        (0, stream_segment({"content": "a"})),
        (0.5, stream_segment({"content": "b"}, "stop")),
        (0, b"data: [DONE]\n\n"),
    ]
    body = Body(parts)
    started = time.monotonic()
    async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, stream=body))) as client:
        config = EndpointConfig(timeout_seconds=5, stream_idle_timeout_seconds=5,
                                max_generation_seconds=0.2)
        with pytest.raises(ProviderError, match="may have been processed"):
            await OpenAICompatible(config, client).complete([], max_output_tokens=10)
    elapsed = time.monotonic() - started
    assert body.closed and elapsed >= 0.15
