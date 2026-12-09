"""Opt-in provider probe; kept separate from the service-only Compose gate."""
from __future__ import annotations

import secrets

import pytest
from pydantic import SecretStr

from perennial_agent import EndpointConfig, OpenAICompatible, OpenAIResponses
from tests.integration.guards import require_env

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("style", ["chat", "responses"])
async def test_live_synthetic_call_output_is_accepted(style):
    endpoint = require_env("MODEL_BASE_URL")
    model = require_env("MODEL_NAME")
    key = require_env("MODEL_API_KEY")
    marker = "SYNTHETIC_" + secrets.token_hex(12)
    config = EndpointConfig(base_url=endpoint, model=model, api_key=SecretStr(key),
        stream=False, retries=0, api_style=style,
        extra_body={"reasoning_effort": "none"} if style == "chat" else {})
    adapter = OpenAICompatible(config) if style == "chat" else OpenAIResponses(config)
    messages = [
        {"role": "system", "content": "Reply only with the marker in the tool output."},
        {"role": "user", "content": "Read the finished job."},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "call_sdk_probe", "type": "function",
            "function": {"name": "background_jobs", "arguments": '{"action":"status","ids":["aaa"]}'}}]},
        {"role": "tool", "tool_call_id": "call_sdk_probe", "content": marker},
    ]
    try:
        response = await adapter.complete(messages, tools=None, max_output_tokens=1024)
        assert marker in response.content
    finally:
        await adapter.close()
