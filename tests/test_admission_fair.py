"""Offline owner fairness: the same ordering rule as the Redis fair-queue scripts."""
from __future__ import annotations

import asyncio

from perennial_agent import AdmissionConfig, Completion
from perennial_agent.admission import AdmissionEstimate, AdmissionRequest, owner_tenant
from tests.orch import make_sdk

STRIDE = 1 << 24


class _Lease:
    def __init__(self, gate: FairGate, waiter: dict) -> None:
        self.gate, self.waiter = gate, waiter
        self.done = False

    async def complete(self, _outcome) -> None:
        if self.done:
            return
        self.done = True
        self.gate.finish(self.waiter)


class FairGate:
    """A one-slot gate with the limiter's fair score: tag * STRIDE + seq."""

    def __init__(self, *, hold: bool = False) -> None:
        self.hold = hold
        self.seq = 0
        self.v: dict[tuple[str, str], int] = {}
        self.last: dict[tuple[str, str, str], int] = {}
        self.queue: list[dict] = []
        self.active: dict | None = None
        self.requests: list[AdmissionRequest] = []
        self.admitted: list[str] = []

    async def acquire(self, request: AdmissionRequest, on_wait):
        self.requests.append(request)
        lane = "priority" if request.priority else "standard"
        key = (request.queue_key, lane)
        tenant = request.tenant or ""
        self.seq += 1
        tag = max(self.v.get(key, 0), self.last.get((key, lane, tenant), 0)) + 1
        self.last[(key, lane, tenant)] = tag
        waiter = {
            "request": request, "key": key, "lane": lane, "tag": tag,
            "score": tag * STRIDE + (self.seq % STRIDE), "seq": self.seq,
            "event": asyncio.Event(), "admitted": False,
        }
        self.queue.append(waiter)
        on_wait(AdmissionEstimate(0.0, self._position(waiter)))
        self._schedule()
        while not waiter["admitted"]:
            await waiter["event"].wait()
        return _Lease(self, waiter)

    def _position(self, waiter: dict) -> int:
        ordered = sorted(self.queue, key=lambda item: (item["score"], item["seq"]))
        return ordered.index(waiter) + 1

    def _schedule(self) -> None:
        if self.hold or self.active is not None or not self.queue:
            return
        waiter = min(self.queue, key=lambda item: (item["score"], item["seq"]))
        self.queue.remove(waiter)
        waiter["admitted"] = True
        self.active = waiter
        self.v[waiter["key"]] = max(self.v.get(waiter["key"], 0), waiter["tag"])
        self.admitted.append(waiter["request"].tenant or "")
        waiter["event"].set()

    def finish(self, waiter: dict) -> None:
        if self.active is waiter:
            self.active = None
        self._schedule()

    def open(self) -> None:
        self.hold = False
        self._schedule()

    async def stats(self, key):
        from perennial_agent import QueueStats
        return QueueStats(key, running_count=1 if self.active else 0,
                          admitted_total=len(self.admitted))

    async def aclose(self) -> None:
        return None


async def _until(predicate, *, timeout: float = 10.0) -> bool:  # noqa: ASYNC109
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


class AlwaysModel:
    async def complete(self, messages, *, tools=None, max_output_tokens=100,
                       summarizing=False):
        await asyncio.sleep(0)
        return Completion("ok")


def sdk_config(config, fair: bool):
    return config.model_copy(update={
        "admission": AdmissionConfig(fair_by_owner=fair)})


async def test_a_new_owner_is_admitted_second_not_eleventh(config):
    gate = FairGate(hold=True)
    async with make_sdk(sdk_config(config, True), AlwaysModel(),
                        admission_gate=gate) as sdk:
        tasks = [asyncio.create_task(
            sdk.as_owner("alice").run(f"a{i}", "go")) for i in range(10)]
        assert await _until(lambda: len(gate.requests) == 10)
        b_task = asyncio.create_task(sdk.as_owner("bob").run("b", "go"))
        assert await _until(lambda: len(gate.requests) == 11)
        bob_tenant = gate.requests[10].tenant
        gate.open()
        await asyncio.gather(*tasks, b_task)
        tenants = gate.admitted
        # One Alice job was already at the head of the tie; Bob is next, not eleventh.
        assert tenants[0] != bob_tenant
        assert tenants[1] == bob_tenant
        alice = tenants[0]
        assert len([t for t in tenants[:11] if t == alice]) == 10


async def test_fairness_switch_restores_plain_fifo(config):
    gate = FairGate(hold=True)
    async with make_sdk(sdk_config(config, False), AlwaysModel(),
                        admission_gate=gate) as sdk:
        tasks = [asyncio.create_task(
            sdk.as_owner("alice").run(f"a{i}", "go")) for i in range(10)]
        b_task = asyncio.create_task(sdk.as_owner("bob").run("b", "go"))
        assert await _until(lambda: len(gate.requests) == 11)
        gate.open()
        await asyncio.gather(*tasks, b_task)
        # No tenant is passed when fairness is off, so Bob's job is last.
        assert gate.admitted[-1] == ""


async def test_tenant_is_stable_per_owner_and_never_contains_the_owner_id(config):
    gate = FairGate()
    async with make_sdk(config, AlwaysModel(), admission_gate=gate) as sdk:
        await sdk.as_owner("alice").run("a1", "go")
        await sdk.as_owner("alice").run("a2", "go")
        await sdk.as_owner("bob").run("b1", "go")
    tenants = [request.tenant for request in gate.requests]
    assert tenants[0] == tenants[1]
    assert tenants[0] != tenants[2]
    assert all("alice" not in (tenant or "") and "bob" not in (tenant or "")
               for tenant in tenants)
    assert tenants[0] == owner_tenant("perennial:admission", "alice")


async def test_embedding_acquisitions_carry_no_tenant(config):
    gate = FairGate()
    async with make_sdk(config, AlwaysModel(), admission_gate=gate) as sdk:
        await sdk.memory._embed(["hello"])
    assert gate.requests[-1].tenant is None


def test_owner_tenant_is_namespaced_and_truncated():
    first = owner_tenant("one", "alice")
    second = owner_tenant("two", "alice")
    assert first is not None and len(first) == 32
    assert first != second
    assert owner_tenant("one", None) is None
