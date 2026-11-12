"""Example F: several independent agents run concurrently without interfering.

Each conversation has its own identity (agent and sandbox), history and pending tool. They
share one SDK instance and one database, run at the same time, and are completed in a
different order than they were started.

    python examples/orchestration/f_multiple_agents.py
"""
from __future__ import annotations

import asyncio

from common import make_config, make_worker, scratch_directory, tool_call

from continuum_agent import Completion, ExecutionIdentity, ToolPending, ToolResult


class TaskAwareModel:
    """Answers from the conversation it is shown, so concurrent runs cannot be confused."""

    async def complete(self, messages, *, tools=None, max_output_tokens=100, summarizing=False):
        task = next(m["content"] for m in messages if m["role"] == "user")
        result = next((m["content"] for m in messages if m["role"] == "tool"), None)
        if result is None:
            return tool_call("run_command", {"command": f"work on {task}"})
        return Completion(f"[{task}] finished with: {result}")


async def main() -> dict:
    config = make_config(scratch_directory())
    seen: dict[str, tuple[str | None, str | None]] = {}

    async def run_command(arguments: dict, context) -> ToolPending:
        seen[context.conversation_id] = (context.agent_id, context.sandbox_id)
        return ToolPending(external_job_id=f"job-{context.conversation_id}", executor_ref="gw")

    agents = {f"agent-{n}": f"task {n}" for n in range(1, 5)}
    async with make_worker(config, TaskAwareModel(), run_command=run_command) as sdk:
        started = await asyncio.gather(*(
            sdk.as_owner("example-user").run(name, task, history_search=False, identity=ExecutionIdentity(
                agent_id=name, sandbox_id="sbx-" + name[-1]))
            for name, task in agents.items()))
        print("all waiting:", {r.conversation_id: r.status for r in started})
        pending = {p.conversation_id: p for p in await sdk.as_owner("example-user").list_pending_tools()}

        for name in reversed(list(agents)):  # complete in the opposite order
            await sdk.as_owner("example-user").submit_tool_result(
                name, execution_key=pending[name].execution_key,
                result=ToolResult(f"{name} output"), executor_ref="gw")
        finals = await asyncio.gather(*(sdk.as_owner("example-user").resume(name) for name in agents))
        answers = {r.conversation_id: r.content for r in finals}
        for name, answer in answers.items():
            print(name, "->", answer)
        return {"identities": seen, "answers": answers,
                "pending_after": len(await sdk.as_owner("example-user").list_pending_tools())}


if __name__ == "__main__":
    asyncio.run(main())
