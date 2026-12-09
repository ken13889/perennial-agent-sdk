"""Supervised (foreground/background) tool execution, end to end.

Demonstrates the four things an application must get right:

1. Registering a tool that may outlive the foreground wait.
2. Reporting progress and honouring cooperative cancellation.
3. Letting the agent choose `foreground` (default) or `background`.
4. Reading the result through the job APIs instead of assuming it is immediate.

Run against any OpenAI-compatible endpoint:
    set MODEL_BASE_URL / MODEL_NAME / MODEL_API_KEY
    python examples/async_tools.py
"""
from __future__ import annotations

import asyncio
import os

from pydantic import Field

from perennial_agent import (
    AgentSDK,
    AsyncJobController,
    SDKConfig,
    ToolResult,
    ToolSpec,
)
from perennial_agent.tools import Arguments


class InventoryArgs(Arguments):
    warehouse: str = Field(default="eu-1", min_length=1, max_length=32)
    pages: int = Field(default=3, ge=1, le=10)


async def scan_inventory(arguments: dict, execution: AsyncJobController | None) -> ToolResult:
    """A paginated scan: slow enough to be handed off, and interruptible."""
    pages = arguments["pages"]
    warehouse = arguments["warehouse"]
    lines: list[str] = []
    for page in range(1, pages + 1):
        if execution is not None:
            # Cancellation is cooperative: the host asks, the handler checks.
            execution.raise_if_cancelled()
            await execution.report_progress(
                message=f"{warehouse}: page {page} of {pages}", fraction=page / pages
            )
        await asyncio.sleep(2)  # the slow part
        lines.append(f"{warehouse} page {page}: 40 rows")
    return ToolResult(f"inventory scan of {warehouse}\n" + "\n".join(lines))


async def main() -> None:
    config = SDKConfig.from_env()
    config = config.model_copy(update={
        "async_tools": config.async_tools.model_copy(update={
            "enabled": True,
            # Lower it for the demo; the default is 30 seconds.
            "foreground_yield_after_seconds": 5,
        })
    })
    tools = [ToolSpec(
        name="scan_inventory",
        description=(
            "Scan a warehouse inventory across pages. Slow: prefer "
            "execution_mode='background' and read the result later."
        ),
        arguments=InventoryArgs,
        handler=scan_inventory,
        background_supported=True,
        execution_timeout_seconds=600,
    )]
    async with AgentSDK(config, tools=tools) as sdk:
        conversation = "example-async-tools"
        result = await sdk.as_owner("example-user").run(
            conversation,
            "Scan warehouse eu-1 (3 pages) in the background, then summarize what you found.",
        )
        print("run status:", result.status, result.reason)

        for job in (await sdk.as_owner("example-user").jobs(conversation))["jobs"]:
            print(f"job {job['job_id']}: {job['state']} {job['tool']} "
                  f"retrieved={job['retrieved']}")
            if not job["retrieved"]:
                waited = await sdk.as_owner("example-user").wait_for_job(conversation, job["job_id"],
                                                timeout_seconds=60)
                print("  waited ->", waited["state"])

        # Operational cleanup never deletes the transcript, only the job record.
        print("status:", (await sdk.as_owner("example-user").status(conversation))["jobs"])


if __name__ == "__main__":
    if not os.getenv("MODEL_BASE_URL"):
        raise SystemExit("Set MODEL_BASE_URL/MODEL_NAME/MODEL_API_KEY first.")
    asyncio.run(main())
