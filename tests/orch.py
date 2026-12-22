"""Shared helpers for the orchestration tests."""
from __future__ import annotations

from perennial_agent import AgentSDK, Completion, ToolHook, ToolPending
from tests.helpers import FakeEmbedder, FakeIndex, ScriptedModel, TestCounter, tool_completion


def callback_hooks(before=None, after=None, on_error=None, *, timeout_seconds: float = 5.0,
                   hook_id: str = "test.callbacks", **match) -> list[ToolHook]:
    """One ToolHook that forwards the phases it is given to plain async functions."""
    from perennial_agent import ToolMatch
    namespace: dict = {"id": hook_id, "timeout_seconds": timeout_seconds,
                       "match": ToolMatch(**match)}
    for phase, function in (("before", before), ("after", after), ("on_error", on_error)):
        if function is not None:
            async def method(self, payload, function=function):
                return await function(payload)
            namespace[phase] = method
    return [type("CallbackHook", (ToolHook,), namespace)()]


def make_sdk(config, model, **kwargs) -> AgentSDK:
    """A worker: its own SDK instance over the shared database (like a separate process)."""
    return AgentSDK(config, model=model, embedder=FakeEmbedder(), index=FakeIndex(),
                    token_counter=TestCounter(), **kwargs)


class PendingExecutor:
    """An external executor that accepts the job and answers later."""

    def __init__(self, *, executor_ref: str | None = "docker-gw",
                 deadline_seconds: float | None = None) -> None:
        self.calls: list[tuple[dict, object]] = []
        self.executor_ref = executor_ref
        self.deadline_seconds = deadline_seconds

    async def __call__(self, arguments, context):
        self.calls.append((arguments, context))
        return ToolPending(external_job_id=f"job-{len(self.calls)}",
                           executor_ref=self.executor_ref,
                           deadline_seconds=self.deadline_seconds,
                           metadata={"image": "app:1"})


def build_then_answer(answer: str = "build finished") -> ScriptedModel:
    return ScriptedModel([tool_completion("run_command", {"command": "docker build ."}, "build"),
                          Completion(answer)])


async def events_of(sdk: AgentSDK, conversation_id: str) -> list:
    return [event async for event in sdk.as_owner("test-owner").events(conversation_id, follow=False)]


def kinds(events) -> list[str]:
    return [event.kind for event in events]
