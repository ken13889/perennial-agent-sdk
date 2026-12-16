"""Per-process endpoint circuits with request-local endpoint selection."""
from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar

from .config import SDKConfig
from .errors import GenerationDeferred, ProviderConnectionError, ProviderError
from .providers import VendorBinding, build_chat_model
from .types import ChatModel

TRANSIENT_STATUSES = frozenset({408, 425, 429, 500, 502, 503, 504})


def endpoint_broken(error: BaseException) -> bool:
    """The endpoint failed in a way that counts toward opening its circuit.

    Only failures known not to have generated a completion belong here: a refused
    connection, or a retryable HTTP status after retries.
    """
    return (isinstance(error, ProviderConnectionError)
            or isinstance(error, ProviderError) and error.status_code in TRANSIENT_STATUSES)


def endpoint_saturated(error: BaseException) -> bool:
    """The endpoint is healthy but currently cannot take more work.

    Queue pressure and rate limiting are normal under load, not evidence that the
    endpoint is broken, so they must never open the circuit breaker.
    """
    return (isinstance(error, GenerationDeferred)
            and error.reason in {"provider_busy", "provider_rate_limited",
                                 "provider_usage_limit"})


def endpoint_unavailable(error: BaseException) -> bool:
    return endpoint_broken(error) or endpoint_saturated(error)


class EndpointRouter:
    """Only failures known not to generate may advance to another endpoint."""

    def __init__(self, config: SDKConfig, primary: ChatModel, *, admission: bool,
                 vendors: Sequence[VendorBinding | None] = ()) -> None:
        self.endpoints = (config.model, *config.model_fallbacks)
        bindings = [*vendors, *[None] * (len(self.endpoints) - len(vendors))]
        self.vendor_names = [binding.name if binding else "" for binding in bindings]
        self._clients = [build_chat_model(endpoint, defer_rate_limits=admission,
                                          keys=binding.keys if binding else None)
                         for endpoint, binding in zip(config.model_fallbacks, bindings[1:], strict=False)]
        self.models: list[ChatModel] = [primary, *self._clients]
        self.failures = [0] * len(self.endpoints)
        self.open_until = [0.0] * len(self.endpoints)
        self._index: ContextVar[int] = ContextVar("perennial_endpoint", default=0)
        self.trip = config.agent.failover_trip_failures
        self.cooldown = config.agent.failover_cooldown_seconds

    @staticmethod
    def _now() -> float:
        return time.monotonic()

    @property
    def index(self) -> int:
        return self._index.get()

    @contextmanager
    def bind(self, index: int) -> Iterator[None]:
        token = self._index.set(index)
        try:
            yield
        finally:
            self._index.reset(token)

    def choose(self, attempted: set[int]) -> int | None:
        # A circuit that has cooled down is open to every request again. There is no
        # single-probe gate: one qualifying failure re-opens it immediately, which is
        # enough to stop a persistent outage from being retried on every request.
        now = self._now()
        for index in range(len(self.endpoints)):
            if index in attempted or self.open_until[index] > now:
                continue
            return index
        return None

    def failed(self, index: int) -> None:
        self.failures[index] += 1
        if self.failures[index] >= self.trip:
            self.open_until[index] = self._now() + self.cooldown

    def succeeded(self, index: int) -> None:
        self.failures[index], self.open_until[index] = 0, 0.0

    async def aclose(self) -> None:
        results = await asyncio.gather(*(client.close() for client in self._clients),
                                       return_exceptions=True)
        for result in results:
            if isinstance(result, BaseException):
                raise result
