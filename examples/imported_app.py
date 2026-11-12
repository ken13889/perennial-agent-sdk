"""Importable SDK integration with YOUR external executor service.

Expected executor endpoints: POST /run_command and POST /execute_skill.
Both receive {"arguments": {...}, "context": {...}} and return
{"content": "confirmed result", "is_error": false}.
Set EXECUTOR_BASE_URL and the SDK environment variables first.
This example never launches a shell or imports skill modules.
"""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import asdict

import httpx

from continuum_agent import AgentSDK, SDKConfig, ToolContext, ToolResult
from continuum_agent.json_logging import JsonEventFormatter


class ExternalExecutor:
    def __init__(self, client: httpx.AsyncClient, base_url: str) -> None:
        self.client = client
        self.base_url = base_url.rstrip("/")

    async def dispatch(self, name: str, arguments: dict, context: ToolContext) -> ToolResult:
        # The server must actually enforce any promised idempotency; this header
        # alone cannot make an external action safe to repeat.
        response = await self.client.post(
            self.base_url + "/" + name,
            json={"arguments": arguments, "context": asdict(context)},
            headers={"Idempotency-Key": context.idempotency_key},
        )
        response.raise_for_status()
        data = response.json()
        return ToolResult(content=data["content"], is_error=data.get("is_error", False))

    async def run_command(self, arguments: dict, context: ToolContext) -> ToolResult:
        return await self.dispatch("run_command", arguments, context)

    async def execute_skill(self, arguments: dict, context: ToolContext) -> ToolResult:
        return await self.dispatch("execute_skill", arguments, context)


async def main() -> None:
    config = SDKConfig.from_env()
    base_url = os.environ["EXECUTOR_BASE_URL"]
    conversation_id = os.getenv("CONVERSATION_ID", "example-project")
    request_id = os.getenv("REQUEST_ID", "initial-inspection")
    task = os.getenv("AGENT_TASK", "Browse the installed skills, inspect the project, and report what is ready to work on.")
    handler = logging.StreamHandler()
    handler.setFormatter(JsonEventFormatter())
    logger = logging.getLogger("continuum_agent")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)

    async with httpx.AsyncClient(timeout=config.agent.tool_timeout_seconds) as http:
        executor = ExternalExecutor(http, base_url)
        async with AgentSDK(config, run_command=executor.run_command,
                            execute_skill=executor.execute_skill) as agent:
            result = await agent.as_owner("example-user").run(conversation_id, task, request_id=request_id)
            print(result.content)
            print(await agent.as_owner("example-user").status(conversation_id))


if __name__ == "__main__":
    asyncio.run(main())
