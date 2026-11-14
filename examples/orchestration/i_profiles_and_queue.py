"""Two isolated profiles, contextual tools, a queued follow-up and global replay.

    python examples/orchestration/i_profiles_and_queue.py

Offline and deterministic; no shell, database service or model endpoint is needed.
"""
from __future__ import annotations

import asyncio

from common import ScriptedModel, make_config, make_worker, scratch_directory, tool_call
from pydantic import BaseModel

from continuum_agent import ALL_PARTITIONS, Completion, ExecutionIdentity, ToolPending, ToolSpec


class WorkArgs(BaseModel):
    pass


async def main() -> dict:
    config = make_config(scratch_directory())
    planner_config = config.model_copy(update={"agent": config.agent.model_copy(
        update={"system_prompt": "Plan tasks; use only your registered tools."})})
    observed = []

    async def inspect_work(arguments, controller, context):
        observed.append(context.agent_id)
        return ToolPending("review-1", executor_ref="example-service")

    model = ScriptedModel([tool_call("inspect_work", {}), Completion("task finished"),
                           Completion("follow-up finished")])
    async with make_worker(planner_config, ScriptedModel([Completion("plan prepared")]),
            partition="planner@1", default_tools=frozenset()) as planner, \
            make_worker(config, model, partition="worker@1", default_tools=frozenset(), tools=[
                ToolSpec("inspect_work", "Wait for an external review", WorkArgs,
                         inspect_work, pass_context=True)]) as worker:
        planned = await planner.as_owner("example-user").run("planner", "prepare the task")
        scope = worker.as_owner("example-user")
        waiting = await scope.run("worker", "perform the task", identity=ExecutionIdentity(agent_id="worker-1"))
        queued = await scope.enqueue("worker", "also verify the edge case", request_id="follow-up", when_busy="queue")
        assert not await planner.as_system().list_runnable()
        await scope.submit_tool_result("worker", execution_key=waiting.waiting_on[0],
            executor_ref="example-service", result="review accepted")
        first = await scope.resume("worker")
        promoted = await scope.get_queued_request("worker", "follow-up")
        second = await scope.resume("worker")
        feed = await worker.as_system().read_all_events(partition=ALL_PARTITIONS)
        facts = {"planner": planned.content, "first": first.content, "second": second.content,
                 "queued": queued.status, "promoted": promoted["run_id"] == second.run_id,
                 "callers": observed, "feed_conversations": sorted({e.conversation_id for e in feed.events})}
        print(facts)
        return facts


if __name__ == "__main__":
    asyncio.run(main())
