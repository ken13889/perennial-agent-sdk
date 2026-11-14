"""An independent scheduler process: reconcile runnable conversations and continue them.

    python tests/orch_scheduler.py <directory> <name> <seconds>

It knows nothing about the process that started the work. Every tick it asks the SDK what is
runnable and continues it, which is exactly the periodic reconciliation an orchestration
platform should run next to its event-driven wake-ups. Real side effects are recorded in
files in ``directory`` so the test can count them across processes.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "examples" / "orchestration"))

from common import make_config  # noqa: E402
from helpers import FakeEmbedder, FakeIndex, TestCounter  # noqa: E402

from continuum_agent import AgentError, AgentSDK, Completion  # noqa: E402


class CountingModel:
    """Every model request is a real, billable side effect: count it."""

    def __init__(self, directory: Path, name: str) -> None:
        self.directory, self.name = directory, name

    async def complete(self, messages, **kwargs) -> Completion:
        with (self.directory / "model-calls").open("a") as ledger:
            ledger.write(self.name + "\n")
        await asyncio.sleep(0.3)  # widen the race between schedulers
        return Completion("Deployed.")


async def main(directory: Path, name: str, seconds: float) -> None:
    async def run_command(arguments, context):
        with (directory / "executor-calls").open("a") as ledger:
            ledger.write(name + "\n")
        raise AssertionError("a continued run must never re-dispatch the executor")

    sdk = AgentSDK(make_config(directory), model=CountingModel(directory, name),
                   embedder=FakeEmbedder(), index=FakeIndex(), token_counter=TestCounter(),
                   run_command=run_command)
    outcomes: list[dict] = []
    async with sdk:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            for item in await sdk.as_system().list_runnable(limit=20):
                try:
                    result = await sdk.as_system().resume(item.conversation_id)
                    outcomes.append({"conversation": item.conversation_id,
                                     "reason": item.reason, "status": result.status})
                except AgentError as error:
                    outcomes.append({"conversation": item.conversation_id,
                                     "reason": item.reason, "error": type(error).__name__})
            await asyncio.sleep(0.1)
    print(json.dumps({"name": name, "outcomes": outcomes}), flush=True)


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1]), sys.argv[2], float(sys.argv[3])))
