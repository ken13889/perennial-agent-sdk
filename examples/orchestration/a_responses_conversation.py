"""Example A: a basic conversation through the OpenAI-compatible Responses endpoint.

The client keeps only the last response ID. History, memory and instructions stay on the
server. This uses the official ``openai`` client; to serve the same application over a
real socket, see ``serve_responses.py``.

    pip install openai httpx
    python examples/orchestration/a_responses_conversation.py
"""
from __future__ import annotations

import asyncio
import json

import httpx
from common import ScriptedModel, make_config, make_worker, scratch_directory
from openai import AsyncOpenAI

from continuum_agent import Completion, ExecutionIdentity
from continuum_agent.responses import (
    BearerTokenAuthenticator,
    Principal,
    ResponsesService,
    create_responses_app,
)


async def main() -> dict:
    model = ScriptedModel([Completion("The project has an API, a worker and a database."),
                           Completion("Split the worker into two queues.")])
    async with make_worker(make_config(scratch_directory()), model) as sdk:
        service = ResponsesService(sdk)
        # Authentication is mandatory. The principal's identity is trusted configuration.
        authenticator = BearerTokenAuthenticator({
            "local-api-token": Principal("team-a", identity=ExecutionIdentity(
                agent_id="architect", project_id="shop"))})
        app = create_responses_app(service, authenticator)
        client = AsyncOpenAI(base_url="http://localhost:8000/v1", api_key="local-api-token",
                             http_client=httpx.AsyncClient(transport=httpx.ASGITransport(app=app)))

        first = await client.responses.create(
            model="continuum-local", input="Inspect the project architecture.")
        second = await client.responses.create(
            model="continuum-local", previous_response_id=first.id,
            input="Now propose improvements.")
        print(first.output_text)
        print(second.output_text)
        # The second request never re-sent the first turn; the server restored it.
        restored = "Inspect the project architecture." in json.dumps(model.requests[1])
        print("history restored by the server:", restored)
        return {"first": first.output_text, "second": second.output_text,
                "restored": restored, "linked": second.previous_response_id == first.id}


if __name__ == "__main__":
    asyncio.run(main())
