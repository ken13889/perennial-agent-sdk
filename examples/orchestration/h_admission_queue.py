"""Offline admission observer example with a custom gate.

For Redis, configure AdmissionConfig(redis_url=SecretStr(...)) and omit the injected gate.
"""
import asyncio

from common import ScriptedModel, make_config, make_worker, scratch_directory

from continuum_agent import AdmissionEstimate, Completion, QueueStats


class DemoLease:
    def __init__(self, gate):
        self.gate = gate

    async def complete(self, outcome):
        self.gate.admitted += 1


class DemoGate:
    def __init__(self):
        self.admitted = 0

    async def acquire(self, request, on_wait):
        on_wait(AdmissionEstimate(0.1, 1))
        await asyncio.sleep(0)
        return DemoLease(self)

    async def stats(self, queue_key):
        return QueueStats(queue_key, admitted_total=self.admitted)

    async def aclose(self):
        pass


async def main() -> dict:
    positions = []

    async def display(snapshot):
        positions.append(snapshot["position"])
        print(f"Queue position {snapshot['position']}; ETA {snapshot['eta_seconds']:.1f}s")

    async with make_worker(make_config(scratch_directory()), ScriptedModel([Completion("done")]),
                           admission_gate=DemoGate(), on_queue_update=display) as sdk:
        result = await sdk.as_owner("example-user").run("demo", "go")
        return {"positions": positions, "final": result.content, "queues": await sdk.queue_stats()}


if __name__ == "__main__":
    print(asyncio.run(main()))
