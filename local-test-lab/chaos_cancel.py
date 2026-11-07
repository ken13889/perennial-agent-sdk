"""Cancel one job from inside the lab network (helper for chaos.py)."""
from __future__ import annotations

import asyncio
import sys

from continuum_agent import AgentSDK, SDKConfig


async def main() -> int:
    conversation, job_id = sys.argv[1], sys.argv[2]
    async with AgentSDK(SDKConfig.from_env()) as sdk:
        outcome = await sdk.cancel_job(conversation, job_id, "chaos")
        if outcome is None:
            print("CANCEL missing")
            return 1
        print("CANCEL", outcome["state"], outcome["cancellation"])
        return 0


raise SystemExit(asyncio.run(main()))
