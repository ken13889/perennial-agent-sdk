"""Example D: a Git event wakes an agent — without the SDK knowing anything about Git.

The application receives a (synthetic) ``git.commit.created`` webhook and hands it to the
SDK as a generic signal. The SDK persists it, drops the duplicate delivery, and reports the
conversation as runnable. An *external scheduler* — here a few lines — decides to start a
run. No Forgejo integration, no routing rules and no cron live in the SDK.

    python examples/orchestration/d_git_event_wakes_agent.py
"""
from __future__ import annotations

import asyncio

from common import ScriptedModel, make_config, make_worker, scratch_directory

from continuum_agent import Completion, ExternalSignal


def webhook_to_signal(delivery_id: str, attempt: int) -> ExternalSignal:
    return ExternalSignal(
        event_id=delivery_id, event_type="git.commit.created", source="forgejo/shop",
        payload={"repo": "shop", "sha": "9f2c1ab", "author": "dana",
                 "message": "Round prices to cents"},
        occurred_at="2026-11-10T12:00:00Z", correlation_id="push-4411",
        delivery={"attempt": attempt, "transport": "webhook"})


async def scheduler_tick(sdk, handled: list[str]) -> None:
    """The orchestrator's policy lives here, not in the SDK."""
    for item in await sdk.as_system().list_runnable():
        if item.reason == "signals_pending":
            result = await sdk.as_owner("example-user").run(item.conversation_id, "New external events arrived. "
                                   "Handle them.", history_search=False)
            handled.append(result.content)


async def main() -> dict:
    model = ScriptedModel([Completion("Reviewed commit 9f2c1ab: the rounding fix looks correct.")])
    handled: list[str] = []
    async with make_worker(make_config(scratch_directory()), model) as sdk:
        await sdk.as_owner("example-user").create_conversation("reviewer-shop", history_search=False)
        first = await sdk.as_owner("example-user").submit_signal("reviewer-shop", webhook_to_signal("delivery-1", 1))
        retry = await sdk.as_owner("example-user").submit_signal("reviewer-shop", webhook_to_signal("delivery-1", 2))
        print("first delivery ->", first.status, "| retry ->", retry.status)
        await scheduler_tick(sdk, handled)
        await scheduler_tick(sdk, handled)  # a repeated wake-up starts nothing new
        print("handled:", handled)
        shown = any("9f2c1ab" in str(m) for m in model.requests[0])
        return {"first": first.status, "retry": retry.status, "handled": handled,
                "model_saw_signal": shown, "model_calls": len(model.requests)}


if __name__ == "__main__":
    asyncio.run(main())
