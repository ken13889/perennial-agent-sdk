from __future__ import annotations

import json
from datetime import UTC

import httpx
import pytest
from pydantic import SecretStr

from continuum_agent.config import EmbeddingConfig, EndpointConfig
from continuum_agent.errors import ProtocolError, ProviderContextOverflow, ProviderError
from continuum_agent.providers import ConservativeTokenCounter, OpenAICompatible
from continuum_agent.tools import TOOL_SCHEMAS
from tests.helpers import call


def response(message=None, **extra):
    return {"choices": [{"message": message or {"role": "assistant", "content": "done"}, "finish_reason": "stop"}], **extra}


async def test_chat_wire_protocol_and_reasoning():
    seen = []
    raw = response({"role": "assistant", "content": "answer", "reasoning_content": "local reasoning", "tool_calls": [call("run_command", {"command": "pwd"}, "x")]}, usage={"total_tokens": 25})
    def handle(req):
        seen.append(req)
        return httpx.Response(200, json=raw)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatible(EndpointConfig(stream=False, base_url="http://model.test/v1/", api_key=SecretStr("private")), client)
        result = await provider.complete([{"role": "user", "content": "work"}], tools=TOOL_SCHEMAS, max_output_tokens=400)
        assert result.reasoning == "local reasoning" and result.raw == raw
        payload = json.loads(seen[0].content)
        assert payload["max_completion_tokens"] == 400
        assert "max_tokens" not in payload
        assert payload["tool_choice"] == "auto" and payload["stream"] is False
        assert seen[0].headers["authorization"] == "Bearer private"
        assert seen[0].url.path == "/v1/chat/completions"
        await provider.complete([], tools=TOOL_SCHEMAS, max_output_tokens=300, summarizing=True)
        summary = json.loads(seen[1].content)
        assert summary["temperature"] == 0 and summary["tool_choice"] == "none"
        await provider.complete([], max_output_tokens=300, summarizing=True)
        assert "tools" not in json.loads(seen[2].content)
        await provider.close()
        assert not client.is_closed  # Injected HTTP clients remain owned by the caller.


@pytest.mark.parametrize("status,code,error", [(401,"",ProviderError),(400,"context_length_exceeded",ProviderContextOverflow),(400,"context_window_exceeded",ProviderContextOverflow)])
async def test_nonretryable_errors(status, code, error):
    requests = []
    def handle(req):
        requests.append(req)
        return httpx.Response(status, json={"error": {"code": code, "message": "DO NOT LOG SECRET"}})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatible(EndpointConfig(stream=False, retry_base_seconds=0), client)
        with pytest.raises(error) as exc:
            await provider.complete([], max_output_tokens=20)
        assert len(requests) == 1
        assert "SECRET" not in str(exc.value)


async def test_transient_retries_and_exhaustion():
    requests = []
    def handle(req):
        requests.append(req)
        if len(requests) <= 2:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={})
        return httpx.Response(200, json=response())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatible(EndpointConfig(stream=False, retries=2, retry_base_seconds=0), client)
        assert (await provider.complete([], max_output_tokens=20)).content == "done"
        assert len(requests) == 3
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(503, text="unavailable"))) as client:
        with pytest.raises(ProviderError):
            await OpenAICompatible(EndpointConfig(stream=False, retries=1, retry_base_seconds=0), client).complete([], max_output_tokens=1)


@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow")])
async def test_chat_transport_failure_is_not_retried(failure):
    """The server may have finished the completion, so a retry could generate it twice."""
    count = 0
    def handle(req):
        nonlocal count
        count += 1
        raise failure
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatible(EndpointConfig(stream=False, retries=3, retry_base_seconds=0), client)
        with pytest.raises(ProviderError, match="may have been processed"):
            await provider.complete([], max_output_tokens=1)
        assert count == 1


async def test_chat_transport_retry_can_be_enabled():
    count = 0
    def handle(req):
        nonlocal count
        count += 1
        raise httpx.ReadTimeout("slow")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        config = EndpointConfig(stream=False, retries=2, retry_base_seconds=0, retry_ambiguous_transport=True)
        with pytest.raises(ProviderError, match="retries exhausted"):
            await OpenAICompatible(config, client).complete([], max_output_tokens=1)
        assert count == 3


async def test_embedding_transport_failure_is_retried_by_default():
    count = 0
    def handle(req):
        nonlocal count
        count += 1
        raise httpx.ConnectError("down", request=req)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatible(EmbeddingConfig(dimensions=2, retries=1, retry_base_seconds=0), client)
        with pytest.raises(ProviderError):
            await provider.embed(["one"])
        assert count == 2


async def _retry_after_sleep(monkeypatch, header: str) -> float:
    """Return the delay slept after one 429 carrying ``Retry-After: header``."""
    from continuum_agent import providers
    slept: list[float] = []

    async def fake_sleep(delay):
        slept.append(delay)

    monkeypatch.setattr(providers.asyncio, "sleep", fake_sleep)
    count = 0
    def handle(req):
        nonlocal count
        count += 1
        if count == 1:
            return httpx.Response(429, headers={"Retry-After": header}, json={})
        return httpx.Response(200, json=response())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatible(EndpointConfig(stream=False, retries=1, retry_base_seconds=7), client)
        await provider.complete([], max_output_tokens=1)
    assert len(slept) == 1
    return slept[0]


def _http_date(offset_seconds: float) -> str:
    from datetime import datetime, timedelta
    from email.utils import format_datetime
    return format_datetime(datetime.now(UTC) + timedelta(seconds=offset_seconds), usegmt=True)


async def test_retry_after_accepts_an_http_date(monkeypatch):
    # The date has one-second resolution and a ~10% jitter is applied on top.
    delay = await _retry_after_sleep(monkeypatch, _http_date(5))
    assert 3.0 <= delay <= 5.6


async def test_retry_after_in_the_past_clamps_to_zero(monkeypatch):
    assert await _retry_after_sleep(monkeypatch, _http_date(-60)) == 0


async def test_retry_after_is_capped(monkeypatch):
    assert await _retry_after_sleep(monkeypatch, _http_date(3600)) <= 33.0
    assert await _retry_after_sleep(monkeypatch, "9999") <= 33.0


async def test_unparseable_retry_after_uses_exponential_backoff(monkeypatch):
    # retry_base_seconds=7 and attempt 0, so the fallback delay is 7 s plus jitter.
    delay = await _retry_after_sleep(monkeypatch, "soon")
    assert 7.0 <= delay <= 7.8


@pytest.mark.parametrize("data", [[], {}, {"choices": []}, response({"role":"user","content":"oops"}), response({"role":"assistant","content":[{"text":"unsupported"}]}), response({"role":"assistant","tool_calls":[call("run_command",{},"x"),call("run_command",{},"x")]}), response({"role":"assistant","tool_calls":[{"id":"x", "type":"not_function"}]})])
async def test_rejects_malformed_responses(data):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json=data))) as client:
        with pytest.raises(ProtocolError):
            await OpenAICompatible(EndpointConfig(stream=False, ), client).complete([], max_output_tokens=1)


async def test_non_json_response():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="not json"))) as client:
        with pytest.raises(ProtocolError):
            await OpenAICompatible(EndpointConfig(stream=False, ), client).complete([], max_output_tokens=1)


async def test_embedding_order_and_request():
    seen = []
    def handle(req):
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"data":[{"index":1,"embedding":[0,1]},{"index":0,"embedding":[1,0]}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        provider = OpenAICompatible(EmbeddingConfig(dimensions=2), client)
        assert await provider.embed(["one", "two"]) == [[1.,0.],[0.,1.]]
        assert seen[0]["encoding_format"] == "float" and seen[0]["input"] == ["one","two"]
        assert await provider.embed([]) == []
        assert len(seen) == 1
        with pytest.raises(TypeError):
            await OpenAICompatible(EndpointConfig(stream=False, ), client).embed(["one"])


@pytest.mark.parametrize("data", [[], [{"index":1,"embedding":[1,0]}], [{"index":0,"embedding":[1]}], [{"index":0,"embedding":[0,0]}], [{"index":0,"embedding":[True,0]}], [{"index":0,"embedding":["bad",0]}]])
async def test_invalid_embeddings(data):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"data":data}))) as client:
        with pytest.raises(ProtocolError):
            await OpenAICompatible(EmbeddingConfig(dimensions=2), client).embed(["one"])


async def test_nonfinite_embedding():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text='{"data":[{"index":0,"embedding":[NaN,1]}]}'))) as client:
        with pytest.raises(ProtocolError):
            await OpenAICompatible(EmbeddingConfig(dimensions=2), client).embed(["one"])


def test_byte_counter_accounts_for_tools_and_unicode():
    counter = ConservativeTokenCounter()
    prompt=[{"role":"user","content":"abc"}]
    assert counter.count(prompt, TOOL_SCHEMAS) > counter.count(prompt)
    assert counter.count([{"role":"user","content":"\U0001f600"}]) > counter.count(prompt)
