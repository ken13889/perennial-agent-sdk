"""The Responses-API chat-model adapter: request translation and output parsing."""
from __future__ import annotations

import json

import httpx
import pytest

from perennial_agent import EndpointConfig
from perennial_agent.errors import ProtocolError, ProviderContextOverflow
from perennial_agent.providers import OpenAIResponses, build_chat_model


def endpoint(**overrides) -> EndpointConfig:
    values = {"base_url": "https://provider.test/v1", "model": "reasoner",
              "api_style": "responses", "stream": True,
              "extra_body": {"reasoning": {"effort": "high"}}}
    values.update(overrides)
    return EndpointConfig(**values)


def response_body(**overrides) -> dict:
    values = {
        "id": "resp_1", "status": "completed",
        "output": [{"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "hello"}]}],
        "usage": {"input_tokens": 11, "output_tokens": 7, "total_tokens": 18,
                  "input_tokens_details": {"cached_tokens": 3},
                  "output_tokens_details": {"reasoning_tokens": 2}},
    }
    values.update(overrides)
    return values


async def test_request_translation_and_non_streaming_payload():
    seen: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=response_body())

    messages = [
        {"role": "system", "content": "be useful"},
        {"role": "user", "content": "call it"},
        {"role": "assistant", "content": "working", "tool_calls": [
            {"id": "call_1", "type": "function",
             "function": {"name": "run", "arguments": "{\"label\":\"x\"}"}}]},
        {"role": "tool", "content": "done", "tool_call_id": "call_1"},
    ]
    tools = [{"type": "function", "function": {
        "name": "run", "description": "run it",
        "parameters": {"type": "object", "properties": {}}}}]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = OpenAIResponses(endpoint(), client=client)
        completion = await model.complete(messages, tools=tools, max_output_tokens=64)

    payload = seen[0]
    assert payload["model"] == "reasoner"
    assert payload["max_output_tokens"] == 64
    assert payload["store"] is False
    assert payload["stream"] is False
    assert payload["reasoning"] == {"effort": "high"}
    assert "temperature" not in payload
    assert payload["tools"] == [{"type": "function", "name": "run",
                                 "description": "run it",
                                 "parameters": {"type": "object", "properties": {}}}]
    assert payload["tool_choice"] == "auto"
    assert payload["input"] == [
        {"role": "system", "content": "be useful"},
        {"role": "user", "content": "call it"},
        {"role": "assistant", "content": "working"},
        {"type": "function_call", "call_id": "call_1", "name": "run",
         "arguments": "{\"label\":\"x\"}"},
        {"type": "function_call_output", "call_id": "call_1", "output": "done"},
    ]
    assert completion.content == "hello"
    assert completion.finish_reason == "stop"
    assert completion.usage == {"prompt_tokens": 11, "completion_tokens": 7,
                                "total_tokens": 18,
                                "prompt_tokens_details": {"cached_tokens": 3},
                                "completion_tokens_details": {"reasoning_tokens": 2}}


async def test_attachment_parts_are_translated_and_tool_choice_can_be_none():
    seen: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=response_body())

    messages = [{"role": "user", "content": [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
        {"type": "file", "file": {"filename": "a.pdf",
                                  "file_data": "data:application/pdf;base64,BBBB"}}]}]
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        model = OpenAIResponses(endpoint(), client=client)
        await model.complete(messages, tools=[{"type": "function", "function": {
            "name": "s", "parameters": {"type": "object"}}}],
            max_output_tokens=16, summarizing=True)
    assert seen[0]["input"][0]["content"] == [
        {"type": "input_text", "text": "look"},
        {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
        {"type": "input_file", "file_data": "data:application/pdf;base64,BBBB",
         "filename": "a.pdf"},
    ]
    assert seen[0]["tool_choice"] == "none"


async def test_function_calls_map_to_tool_calls_and_reasoning_is_captured():
    body = response_body(output=[
        {"type": "reasoning", "summary": [{"type": "summary_text", "text": "thought"}]},
        {"type": "function_call", "call_id": "call_a", "name": "one",
         "arguments": "{\"n\":1}"},
        {"type": "function_call", "call_id": "call_b", "name": "two",
         "arguments": "{\"n\":2}"},
    ])
    async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    ) as client:
        completion = await OpenAIResponses(endpoint(), client=client).complete(
            [{"role": "user", "content": "go"}], max_output_tokens=32)
    assert completion.finish_reason == "tool_calls"
    assert completion.reasoning == "thought"
    assert [call["id"] for call in completion.tool_calls] == ["call_a", "call_b"]
    assert completion.tool_calls[0]["function"] == {"name": "one", "arguments": "{\"n\":1}"}


async def test_incomplete_response_is_a_length_finish_and_an_overflow_still_recovers():
    incomplete = response_body(status="incomplete", output=[])

    def handle(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["model"] == "overflow":
            return httpx.Response(400, json={"error": {
                "code": "context_length_exceeded", "message": "too long"}})
        return httpx.Response(200, json=incomplete)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        completion = await OpenAIResponses(endpoint(), client=client).complete(
            [{"role": "user", "content": "go"}], max_output_tokens=8)
        assert completion.finish_reason == "length"
        with pytest.raises(ProviderContextOverflow):
            await OpenAIResponses(endpoint(model="overflow"), client=client).complete(
                [{"role": "user", "content": "go"}], max_output_tokens=8)


async def test_malformed_output_is_a_protocol_error():
    body = response_body(output=[{"type": "function_call", "name": "x",
                                  "arguments": "{}"}])
    async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    ) as client:
        with pytest.raises(ProtocolError):
            await OpenAIResponses(endpoint(), client=client).complete(
                [{"role": "user", "content": "go"}], max_output_tokens=8)


def test_build_chat_model_selects_by_api_style():
    assert isinstance(build_chat_model(endpoint()), OpenAIResponses)
    assert not isinstance(build_chat_model(endpoint(api_style="chat")), OpenAIResponses)
    with pytest.raises(ValueError):
        endpoint(api_style="completions")
    with pytest.raises(ValueError):
        endpoint(input_modalities=frozenset({"audio"}))


async def test_the_sdk_and_router_use_the_selected_adapter(tmp_path):
    from perennial_agent import AgentSDK, DatabaseConfig, EmbeddingConfig, MemoryConfig, SDKConfig
    from tests.helpers import FakeEmbedder, FakeIndex

    config = SDKConfig(
        database=DatabaseConfig(url="sqlite:///" + str(tmp_path / "a.db"), auto_migrate=True),
        embedding=EmbeddingConfig(dimensions=4),
        memory=MemoryConfig(embedding_workers=0),
        model=endpoint(),
        model_fallbacks=(endpoint(api_style="chat"),),
    )
    sdk = AgentSDK(config, embedder=FakeEmbedder(), index=FakeIndex())
    try:
        assert isinstance(sdk.model, OpenAIResponses)
        assert isinstance(sdk.router.models[0], OpenAIResponses)
        assert not isinstance(sdk.router.models[1], OpenAIResponses)
    finally:
        await sdk.close()
