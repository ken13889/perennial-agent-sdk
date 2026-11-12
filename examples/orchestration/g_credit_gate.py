"""Offline credit gate: refill and immediately resume a durable generation wait."""
import asyncio

from common import ScriptedModel, make_config, make_worker, scratch_directory

from continuum_agent import Completion, GenerationDeferred, GenerationHooks


async def main() -> dict:
    credit = {"demo-user": False}

    async def check_credit(request):
        if not credit[request.owner_id]:
            raise GenerationDeferred("credit", retry_after_seconds=60)

    model = ScriptedModel([Completion("Credit approved; generation completed.")])
    async with make_worker(make_config(scratch_directory()), model,
                           generation_hooks=GenerationHooks(before_generation=check_credit)) as sdk:
        owner = sdk.as_owner("demo-user")
        paused = await owner.run("demo", "Proceed when credit is available.")
        assert paused.reason == "awaiting_generation_gate"
        credit["demo-user"] = True
        completed = await owner.resume("demo")
        assert completed.status == "completed" and len(model.requests) == 1
        return {"paused_reason": paused.reason, "final": completed.content}


if __name__ == "__main__":
    print(asyncio.run(main()))
