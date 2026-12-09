"""The Responses adapter over a real socket with a real ASGI server and the sync OpenAI client."""
from __future__ import annotations

import asyncio

import pytest

openai = pytest.importorskip("openai")
uvicorn = pytest.importorskip("uvicorn")

from perennial_agent import Completion  # noqa: E402
from perennial_agent.responses import (  # noqa: E402
    BearerTokenAuthenticator,
    Principal,
    ResponsesConfig,
    ResponsesService,
    create_responses_app,
)
from tests.helpers import ScriptedModel  # noqa: E402
from tests.orch import make_sdk  # noqa: E402


async def test_official_sync_client_against_a_live_uvicorn_server(config):
    model = ScriptedModel([Completion("Layered architecture."), Completion("Add caching.")])
    async with make_sdk(config, model) as sdk:
        service = ResponsesService(sdk, ResponsesConfig())
        app = create_responses_app(service, BearerTokenAuthenticator(
            {"local-api-token": Principal("team")}))
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, lifespan="on", ws="none",
                                               log_level="warning"))
        serving = asyncio.create_task(server.serve())
        try:
            for _ in range(200):
                if server.started:
                    break
                await asyncio.sleep(0.02)
            assert server.started
            port = server.servers[0].sockets[0].getsockname()[1]

            def converse() -> tuple:
                client = openai.OpenAI(base_url=f"http://127.0.0.1:{port}/v1",
                                       api_key="local-api-token", max_retries=0)
                first = client.responses.create(model="perennial-local",
                                                input="Inspect the project architecture.")
                second = client.responses.create(model="perennial-local",
                                                 previous_response_id=first.id,
                                                 input="Now propose improvements.")
                again = client.responses.retrieve(first.id)
                try:
                    openai.OpenAI(base_url=f"http://127.0.0.1:{port}/v1", api_key="nope",
                                  max_retries=0).responses.retrieve(first.id)
                    denied = False
                except openai.AuthenticationError:
                    denied = True
                return first, second, again, denied

            first, second, again, denied = await asyncio.to_thread(converse)
            assert first.output_text == "Layered architecture."
            assert second.output_text == "Add caching." and second.previous_response_id == first.id
            assert again.id == first.id and again.status == "completed" and denied
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, 15)
