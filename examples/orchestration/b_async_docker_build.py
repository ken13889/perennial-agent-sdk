"""Example B: a long Docker build that outlives the worker that started it.

Worker A asks for a build; the (fake) platform accepts it and returns a job reference. The
SDK persists ``waiting_tool`` and Worker A shuts down. Later the platform reports the
result and Worker B — a different SDK instance — resumes the agent, which sees the *real*
build result. The build command is dispatched exactly once.

    python examples/orchestration/b_async_docker_build.py
"""
from __future__ import annotations

import asyncio

from common import ScriptedModel, make_config, make_worker, scratch_directory, tool_call

from perennial_agent import Completion, ToolPending, ToolResult


class FakePlatformGateway:
    """Stands in for your sandbox / build service. It owns idempotency of its own jobs."""

    def __init__(self) -> None:
        self.started: list[str] = []

    async def run_command(self, arguments: dict, context) -> ToolPending:
        # context carries the trusted identity and a stable idempotency key.
        self.started.append(context.idempotency_key)
        return ToolPending(external_job_id=f"build-{len(self.started)}",
                           executor_ref="build-service",
                           deadline_seconds=3600,
                           metadata={"sandbox": context.sandbox_id})


async def main() -> dict:
    config = make_config(scratch_directory())
    gateway = FakePlatformGateway()
    model_a = ScriptedModel([tool_call("run_command", {"command": "docker build -t app ."}),
                             Completion("unused: worker A never sees the result")])

    async with make_worker(config, model_a, run_command=gateway.run_command) as worker_a:
        first = await worker_a.as_owner("example-user").run("build-1", "Build the image and report the digest.",
                                   history_search=False)
        print("worker A ->", first.status, first.waiting_on[0][:12])
        pending = (await worker_a.as_owner("example-user").list_pending_tools("build-1"))[0]
        print("waiting for external job", pending.external_job_id)
    # Worker A has terminated. Nothing about the build lives in its memory.

    model_b = ScriptedModel([Completion("The image was built: sha256:feed.")])
    async with make_worker(config, model_b, run_command=gateway.run_command) as worker_b:
        receipt = await worker_b.as_owner("example-user").submit_tool_result(
            "build-1", execution_key=pending.execution_key,
            result=ToolResult("built sha256:feed"), executor_ref="build-service",
            completed_by="build-service")
        print("platform reported ->", receipt.status, "run is", receipt.run_state)
        final = await worker_b.as_owner("example-user").resume("build-1")
        print("worker B ->", final.status, "|", final.content)
        return {"first": first.status, "receipt": receipt.status, "final": final.content,
                "dispatches": len(gateway.started)}


if __name__ == "__main__":
    asyncio.run(main())
