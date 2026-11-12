"""Admission contracts and local queue visibility; optional backends import lazily."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from typing import TYPE_CHECKING, Literal, Protocol
from urllib.parse import urlsplit, urlunsplit

from . import telemetry
from .async_utils import bounded
from .types import JSON

if TYPE_CHECKING:
    from .config import EndpointConfig
    from .generation import GenerationRequest

logger = logging.getLogger("continuum_agent")


def normalized_endpoint(url: str) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if ":" in host:
        host = "[" + host + "]"
    if parsed.port is not None:
        host += ":" + str(parsed.port)
    return urlunsplit((parsed.scheme.lower(), host.lower(), parsed.path.rstrip("/"), "", ""))


def owner_tenant(namespace: str, owner_id: str | None) -> str | None:
    """A stable, non-secret tenant key for fair queueing.

    The raw owner ID must never reach Redis: queue keys are operational state, and an
    owner identifier is authentication-adjacent data. The namespace separates two
    deployments that happen to share a Redis instance.
    """
    if not owner_id:
        return None
    digest = hashlib.sha256((namespace + "\0" + owner_id).encode()).hexdigest()
    return digest[:32]


def queue_key_for(endpoint: EndpointConfig) -> str:
    if endpoint.queue_key is None:
        return normalized_endpoint(endpoint.base_url) + "|" + endpoint.model
    key = endpoint.queue_key
    if "://" in key:
        return normalized_endpoint(key)
    return key.split("?", 1)[0].split("#", 1)[0].rsplit("@", 1)[-1]


@dataclass(frozen=True, slots=True)
class AdmissionRequest:
    queue_key: str
    estimated_tokens: int
    priority: bool
    job_id: str
    # Fair ordering key. ``None`` means the shared default tenant (plain FIFO).
    tenant: str | None = None


@dataclass(frozen=True, slots=True)
class AdmissionEstimate:
    eta_seconds: float
    queue_position: int | None
    priority_depth: int = 0
    standard_depth: int = 0


@dataclass(frozen=True, slots=True)
class AdmissionOutcome:
    kind: Literal["success", "rate_limited", "error", "released"]
    total_tokens: int | None = None
    output_tokens: int | None = None
    retry_after_seconds: float | None = None
    elapsed_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class QueueStats:
    queue_key: str
    priority_depth: int = 0
    standard_depth: int = 0
    running_count: int = 0
    eta_seconds: float = 0
    admitted_total: int = 0
    target_rpm: float | None = None
    effective_rpm: float | None = None
    cooldown_seconds: float | None = None
    backoff_seconds: float | None = None
    backoff_level: float | None = None

    def to_json(self) -> JSON:
        return asdict(self)


class AdmissionBusy(Exception):
    def __init__(self, eta_seconds: float, queue_position: int | None = None) -> None:
        self.eta_seconds, self.queue_position = eta_seconds, queue_position
        super().__init__("Provider admission queue is busy")


class AdmissionUnavailable(Exception):
    """Admission coordination is unavailable; generation must fail closed."""


class AdmissionMisconfigured(Exception):
    """Admission is reachable but its configuration or call contract is wrong.

    This is deliberately separate from :class:`AdmissionUnavailable`: a limits
    mismatch between workers or an unknown queue key is an operator error, not a
    transient Redis outage, and the two must be distinguishable in events and metrics.
    """


class AdmissionLease(Protocol):
    async def complete(self, outcome: AdmissionOutcome) -> None: ...


class AdmissionGate(Protocol):
    async def acquire(self, request: AdmissionRequest,
                      on_wait: Callable[[AdmissionEstimate], None]) -> AdmissionLease: ...
    async def stats(self, queue_key: str) -> QueueStats: ...
    async def aclose(self) -> None: ...


QueueObserver = Callable[[JSON], Awaitable[None]]
QueueEventSink = Callable[[str, JSON, str, str], Awaitable[None]]


class QueueCoordinator:
    """Position updates stay in memory; SQL receives transition events only."""

    def __init__(self, gate: AdmissionGate, emit: QueueEventSink,
                 observer: QueueObserver | None = None, timeout: float = 2) -> None:
        self.gate, self.emit, self.observer, self.timeout = gate, emit, observer, timeout
        self.waiters: dict[str, JSON] = {}
        self._observers: set[asyncio.Task[None]] = set()

    async def _notify(self, snapshot: JSON) -> None:
        if self.observer is not None:
            try:
                await bounded(self.observer(copy.deepcopy(snapshot)), self.timeout)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("queue_observer_failed", extra={"error_type": type(exc).__name__})

    async def _emit(self, kind: str, data: JSON, request: GenerationRequest) -> None:
        try:
            await self.emit(kind, data, request.conversation_id, request.run_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("queue_event_failed", extra={"error_type": type(exc).__name__})

    @telemetry.traced('agent.admission.wait', fields=())
    async def acquire(self, admission: AdmissionRequest, request: GenerationRequest) -> AdmissionLease:
        telemetry.annotate(queue_key=admission.queue_key, conversation_id=request.conversation_id,
                           run_id=request.run_id, correlation_id=request.correlation_id)
        entered: asyncio.Task[None] | None = None
        last_position: int | None = None
        last_notification = float("-inf")
        started = time.monotonic()
        waiting_since = time.time()

        def on_wait(estimate: AdmissionEstimate) -> None:
            nonlocal entered, last_position, last_notification
            snapshot = {"queue_key": admission.queue_key, "position": estimate.queue_position,
                        "eta_seconds": estimate.eta_seconds, "waiting_since": waiting_since,
                        "generation_id": request.generation_id,
                        "conversation_id": request.conversation_id}
            self.waiters[request.conversation_id] = snapshot
            if entered is None:
                entered = asyncio.create_task(self._emit("model.queue.entered", {
                    "generation_id": request.generation_id, "queue_key": admission.queue_key,
                    "position": estimate.queue_position, "eta_seconds": estimate.eta_seconds}, request))
            now = time.monotonic()
            if self.observer is not None and (
                    last_notification == float("-inf") or estimate.queue_position != last_position
            ) and now - last_notification >= 1:
                last_position, last_notification = estimate.queue_position, now
                task = asyncio.create_task(self._notify(snapshot))
                self._observers.add(task)
                task.add_done_callback(self._observers.discard)

        lease: AdmissionLease | None = None
        try:
            lease = await self.gate.acquire(admission, on_wait)
            if entered is not None:
                await asyncio.shield(entered)
                await self._emit("model.queue.admitted", {
                    "generation_id": request.generation_id, "queue_key": admission.queue_key,
                    "waited_seconds": time.monotonic() - started}, request)
            telemetry.observe("queue.wait", time.monotonic() - started, queue_key=admission.queue_key)
            return lease
        except BaseException:
            if lease is not None:
                await lease.complete(AdmissionOutcome("released"))
            raise
        finally:
            self.waiters.pop(request.conversation_id, None)
            if entered is not None:
                await asyncio.shield(entered)

    async def aclose(self) -> None:
        for task in tuple(self._observers):
            task.cancel()
        await asyncio.gather(*self._observers, return_exceptions=True)
