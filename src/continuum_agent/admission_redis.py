"""Redis admission adapter. The optional limiter is imported only on construction."""
from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from .admission import (
    AdmissionBusy,
    AdmissionEstimate,
    AdmissionMisconfigured,
    AdmissionOutcome,
    AdmissionRequest,
    AdmissionUnavailable,
    QueueStats,
    queue_key_for,
)
from .config import AdmissionConfig, EndpointConfig

logger = logging.getLogger("continuum_agent")


class _RedisAdmissionLease:
    def __init__(self, lease: Any, feedback: Any, statuses: Any) -> None:
        self._lease, self._feedback, self._statuses = lease, feedback, statuses
        self._finished = False

    async def complete(self, outcome: AdmissionOutcome) -> None:
        if self._finished:
            return
        if outcome.kind == "released":
            await self._lease.release()
        else:
            status = {"success": self._statuses.SUCCESS, "error": self._statuses.ERROR,
                      "rate_limited": self._statuses.RATE_LIMITED}[outcome.kind]
            await self._lease.complete(self._feedback(status=status,
                output_tokens=outcome.output_tokens, total_tokens=outcome.total_tokens,
                elapsed_seconds=outcome.elapsed_seconds,
                rate_limit_retry_after_seconds=outcome.retry_after_seconds))
        self._finished = True


class RedisAdmissionGate:
    def __init__(self, config: AdmissionConfig, endpoints: Sequence[EndpointConfig]) -> None:
        import essential_rate_limiter
        from essential_rate_limiter import (
            CompletionFeedback,
            CompletionStatus,
            DistributedRateLimiter,
            ModelBusyError,
            ModelLimits,
        )
        if config.redis_url is None:
            raise ValueError("Redis admission requires redis_url")
        # Optional attribute: a limiter build that does not define it simply leaves the
        # tuple empty, and those failures still map to AdmissionUnavailable.
        configuration_errors = getattr(essential_rate_limiter, "ConfigurationMismatchError", None)
        self._configuration_errors = ((configuration_errors,)
                                      if isinstance(configuration_errors, type) else ())
        self._limiter = DistributedRateLimiter.redis_from_url(
            config.redis_url.get_secret_value(), namespace=config.namespace,
            socket_timeout=5, socket_connect_timeout=5)
        self._busy, self._feedback, self._statuses = ModelBusyError, CompletionFeedback, CompletionStatus
        self._threshold = config.busy_threshold_seconds
        self._limits: dict[str, Any] = {}
        for endpoint in endpoints:
            key = queue_key_for(endpoint)
            limits = ModelLimits(rpm=endpoint.rpm, tpm=endpoint.tpm, rpd=endpoint.rpd)
            if key in self._limits and self._limits[key] != limits:
                raise ValueError("Endpoints sharing a queue must configure identical limits")
            self._limits[key] = limits

    async def acquire(self, request: AdmissionRequest,
                      on_wait: Callable[[AdmissionEstimate], None]) -> _RedisAdmissionLease:
        def update(estimate: Any) -> None:
            on_wait(AdmissionEstimate(estimate.eta_seconds, estimate.queue_position,
                                     estimate.priority_depth, estimate.standard_depth))
        try:
            lease = await self._limiter.acquire(model=request.queue_key,
                limits=self._limits[request.queue_key], estimated_tokens=request.estimated_tokens,
                priority=request.priority, retry_to_front=request.priority,
                busy_threshold_seconds=self._threshold, job_id=request.job_id, on_wait=update,
                tenant=request.tenant)
            return _RedisAdmissionLease(lease, self._feedback, self._statuses)
        except self._busy as exc:
            raise AdmissionBusy(exc.eta_seconds, exc.queue_position) from None
        except (KeyError, ValueError, *self._configuration_errors) as exc:
            logger.warning("admission_misconfigured",
                           extra={"error_type": type(exc).__name__})
            raise AdmissionMisconfigured(
                "Admission is reachable but misconfigured") from None
        except Exception as exc:
            logger.warning("admission_unavailable",
                           extra={"error_type": type(exc).__name__})
            raise AdmissionUnavailable("Admission coordination failed") from exc

    async def stats(self, queue_key: str) -> QueueStats:
        try:
            estimate, snapshot = await self._limiter.stats(model=queue_key,
                limits=self._limits[queue_key], estimated_tokens=1)
            return QueueStats(queue_key, snapshot.priority_depth, snapshot.standard_depth,
                snapshot.running_count, estimate.eta_seconds, snapshot.admitted_total,
                snapshot.adaptive_target_rpm, snapshot.adaptive_effective_rpm,
                snapshot.adaptive_cooldown_remaining_seconds,
                snapshot.rate_limit_backoff_remaining_seconds, snapshot.rate_limit_backoff_level)
        except Exception as exc:
            logger.warning("admission_stats_unavailable",
                           extra={"error_type": type(exc).__name__})
            raise AdmissionUnavailable("Admission snapshot unavailable") from exc

    async def aclose(self) -> None:
        await self._limiter.aclose()
