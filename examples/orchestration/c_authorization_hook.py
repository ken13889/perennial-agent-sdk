"""Example C: a command that needs approval to reach a package repository.

``ToolHook.before`` is the policy checkpoint. This one defers any command that mentions the
package index; a human (or another service) decides later, and the SDK continues safely.
The firewall and the package proxy are *not* part of the SDK — the gateway still has to
enforce its own network policy.

    python examples/orchestration/c_authorization_hook.py
"""
from __future__ import annotations

import asyncio

from common import ScriptedModel, make_config, make_worker, scratch_directory, tool_call

from perennial_agent import Completion, ToolDecision, ToolHook, ToolRequest


class PackageApproval(ToolHook):
    id = "example.package-approval"

    async def before(self, request: ToolRequest) -> ToolDecision:
        command = request.arguments.get("command", "")
        if "pip install" in command:
            return ToolDecision.defer(
                "package installation needs approval",
                metadata={"host": "pypi.org", "agent": request.agent_id})
        return ToolDecision.allow()


async def main() -> dict:
    config = make_config(scratch_directory())
    executed: list[str] = []

    async def run_command(arguments: dict, context) -> str:
        executed.append(arguments["command"])
        return "Successfully installed requests"

    model = ScriptedModel([tool_call("run_command", {"command": "pip install requests"}),
                           Completion("requests is installed.")])
    async with make_worker(config, model, run_command=run_command,
                           tool_hooks=[PackageApproval()]) as sdk:
        blocked = await sdk.as_owner("example-user").run("pkg-1", "Install requests.", history_search=False)
        print("run ->", blocked.status, "| executed so far:", executed)
        request = (await sdk.as_owner("example-user").list_pending_authorizations("pkg-1"))[0]
        print("approval needed:", request.reason, request.metadata)

        # ... a human approves in your own UI; you record their decision:
        decision = await sdk.as_owner("example-user").resolve_authorization(
            "pkg-1", request.authorization_request_id, "allow", decided_by="alice")
        print("decision ->", decision.status, "| run is", decision.run_state)

        final = await sdk.as_owner("example-user").resume("pkg-1")
        print("final ->", final.status, "|", final.content, "| executed:", executed)
        return {"blocked": blocked.status, "decision": decision.status,
                "final": final.content, "executed": executed}


if __name__ == "__main__":
    asyncio.run(main())
