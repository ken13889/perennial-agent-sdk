"""Serve the Responses API from your own process (optional).

The adapter is a plain ASGI application, so any ASGI server works. This file uses uvicorn
(``pip install uvicorn``) and reads its settings from the same environment as the SDK:

    set RESPONSES_API_TOKEN=a-long-random-secret
    python examples/orchestration/serve_responses.py

Then, from any application:

    from openai import OpenAI
    client = OpenAI(base_url="http://127.0.0.1:8000/v1", api_key="a-long-random-secret")
    first = client.responses.create(model="continuum-local", input="Inspect the project.")
    nxt = client.responses.create(model="continuum-local", previous_response_id=first.id,
                                  input="Now propose improvements.")

The application owns the tool callbacks (``run_command`` and ``execute_skill``) it passes to
the SDK; clients of this endpoint can neither add tools nor change the agent's instructions.
"""
from __future__ import annotations

import os

import uvicorn

from continuum_agent import AgentSDK, ExecutionIdentity, SDKConfig
from continuum_agent.responses import (
    BearerTokenAuthenticator,
    Principal,
    ResponsesConfig,
    ResponsesService,
    create_responses_app,
)


class LifespanSDK:
    """Open the SDK for the lifetime of the ASGI server."""

    def __init__(self, sdk: AgentSDK, app_factory) -> None:
        self.sdk, self.app_factory, self.app = sdk, app_factory, None

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.sdk.__aenter__()
            self.app = self.app_factory(self.sdk)
            try:
                await self.app(scope, receive, send)
            finally:
                await self.sdk.close()
            return
        assert self.app is not None
        await self.app(scope, receive, send)


def build_app() -> LifespanSDK:
    token = os.environ["RESPONSES_API_TOKEN"]  # required; there is no unauthenticated mode
    config = SDKConfig.from_env()

    async def run_command(arguments, context):  # replace with your sandbox gateway call
        raise NotImplementedError("wire run_command to your execution platform")

    sdk = AgentSDK(config, run_command=run_command)

    def factory(open_sdk: AgentSDK):
        service = ResponsesService(open_sdk, ResponsesConfig(models=frozenset({"continuum-local"})))
        authenticator = BearerTokenAuthenticator({token: Principal(
            "default", identity=ExecutionIdentity(agent_id="default-agent"))})
        return create_responses_app(service, authenticator)
    return LifespanSDK(sdk, factory)


if __name__ == "__main__":
    uvicorn.run(build_app(), host="127.0.0.1", port=8000, lifespan="on")
