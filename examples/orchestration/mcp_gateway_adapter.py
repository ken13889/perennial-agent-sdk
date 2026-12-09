"""Reference adapter: dispatch SDK tool calls to an externally managed MCP gateway.

The SDK has no MCP dependency and never starts an MCP server. An MCP-backed executor is
just an ``async (arguments, context)`` callback, which is the whole integration surface.
This file shows the shape; ``McpGateway`` is a protocol you implement with whichever MCP
client library your platform uses.

The two rules it demonstrates:

* **Identity travels from trusted state, never from model arguments.** The sandbox and the
  execution identity come from ``context``; the model only supplies ``command``.
* **A transport timeout is not a failure.** The gateway call is not retried here. If the
  request might have reached the server, the callback lets the exception propagate and the
  SDK records the outcome as uncertain instead of running the command twice.
"""
from __future__ import annotations

from typing import Any, Protocol

from perennial_agent import ToolContext, ToolPending, ToolRejected, ToolResult


class McpGateway(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any], *,
                        meta: dict[str, Any]) -> dict[str, Any]:
        """Return ``{"status": "done"|"accepted"|"denied", ...}``."""


def mcp_run_command(gateway: McpGateway, *, tool: str = "sandbox.exec"):
    async def run_command(arguments: dict, context: ToolContext):
        reply = await gateway.call_tool(
            tool,
            {"command": arguments["command"], "cwd": arguments.get("cwd"),
             "timeout_seconds": arguments["timeout_seconds"]},
            meta={
                # Trusted, from the SDK — the gateway enforces its own authorization on it.
                "sandbox_id": context.sandbox_id,
                "execution_identity": context.execution_identity,
                "project_id": context.project_id,
                "correlation_id": context.correlation_id,
                # The gateway must deduplicate on this key if it retries internally.
                "idempotency_key": context.idempotency_key,
            })
        status = reply.get("status")
        if status == "denied":
            return ToolRejected(reply.get("reason", "denied by the gateway"), code="Denied")
        if status == "accepted":
            # A long operation: the gateway will report the result to your platform, which
            # calls ``agent.submit_tool_result(...)``. The agent's worker is released.
            return ToolPending(external_job_id=reply["job_id"],
                               executor_ref=reply.get("executor", "mcp-gateway"),
                               deadline_seconds=reply.get("deadline_seconds"))
        return ToolResult(reply.get("output", ""), is_error=bool(reply.get("exit_code")))
    return run_command
