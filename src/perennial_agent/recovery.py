"""Durable recovery protocol and policy for supervised tool operations.

The SDK owns the journal and the decision; a backend only reports what it can prove
about one physical launch. Starting, replacing or cancelling an operation stays under
SDK authority, applied through the same fenced transactions used for normal dispatch.
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Literal, Protocol

from .types import AdapterStatus, ExecutionAdapter, RemoteOperation, ToolAttemptRef

# Mutually exclusive recovery policies declared on trusted tool registration.
RECOVERY_POLICY_MANUAL: Literal["manual"] = "manual"
RECOVERY_POLICY_DEDUPLICATED: Literal["deduplicated_launch"] = "deduplicated_launch"
RECOVERY_POLICY_RESTART: Literal["restart_if_stopped"] = "restart_if_stopped"
RECOVERY_POLICIES = (
    RECOVERY_POLICY_MANUAL,
    RECOVERY_POLICY_DEDUPLICATED,
    RECOVERY_POLICY_RESTART,
)
RecoveryPolicy = Literal["manual", "deduplicated_launch", "restart_if_stopped"]

# How the SDK observes a recovered operation: ``active`` owns a live poller;
# ``passive`` holds no observer lease and relies on short recovery probes.
OBSERVATION_ACTIVE = "active"
OBSERVATION_PASSIVE = "passive"


@dataclass(frozen=True, slots=True)
class Attached:
    """The backend operation exists and is reachable for polling."""

    operation: RemoteOperation


@dataclass(frozen=True, slots=True)
class Finished:
    """The backend reports a terminal (or explicitly uncertain) outcome."""

    status: AdapterStatus


@dataclass(frozen=True, slots=True)
class Unavailable:
    """The backend could not be reached, or the registry is temporarily unavailable."""

    retry_after_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class ConfirmedAbsent:
    """The backend authoritatively guarantees no operation exists for this launch."""


@dataclass(frozen=True, slots=True)
class ConfirmedStopped:
    """The prior backend process stopped; it may already have produced effects."""


@dataclass(frozen=True, slots=True)
class UnknownOutcome:
    """The lookup was inconclusive; the caller must not infer absence."""


RecoveryProbe = Attached | Finished | Unavailable | ConfirmedAbsent | ConfirmedStopped | UnknownOutcome


class RecoverableExecutionAdapter(ExecutionAdapter, Protocol):
    """An adapter that can look up an exact backend launch without starting anything."""

    async def recover(self, attempt: ToolAttemptRef) -> RecoveryProbe: ...


@dataclass(frozen=True, slots=True)
class RecoveryDecision:
    """One policy decision for an examined operation."""

    action: Literal["attach", "settle", "unavailable", "same_launch", "replace_launch", "uncertain"]
    reason: str
    operation: RemoteOperation | None = None
    status: AdapterStatus | None = None
    retry_after_seconds: float | None = None


def decide_recovery(
    probe: RecoveryProbe,
    *,
    policy: str,
    launch_number: int,
    max_launches: int,
    cancel_requested: bool = False,
    deadline_passed: bool = False,
    backend_deduplicates: bool = False,
    replay_effects_allowed: bool = False,
) -> RecoveryDecision:
    """Apply the single recovery policy to a typed probe result.

    ``cancel_requested`` and ``deadline_passed`` block replacement launches. A policy
    that lacks a guarantee required by a verdict degrades to reconciliation rather than
    guessing.
    """
    if isinstance(probe, Attached):
        return RecoveryDecision("attach", "attached", operation=probe.operation)
    if isinstance(probe, Finished):
        state = getattr(probe.status, "state", None)
        if state in {"completed", "failed", "cancelled", "uncertain"}:
            return RecoveryDecision("settle", "finished", status=probe.status)
        return RecoveryDecision("uncertain", "nonterminal_probe")
    if isinstance(probe, Unavailable):
        return RecoveryDecision("unavailable", "unavailable",
                                retry_after_seconds=probe.retry_after_seconds)
    if isinstance(probe, ConfirmedAbsent):
        if cancel_requested:
            return RecoveryDecision("uncertain", "cancelled")
        if deadline_passed:
            return RecoveryDecision("uncertain", "ExecutionTimeout")
        return RecoveryDecision("same_launch", "confirmed_absent")
    if isinstance(probe, ConfirmedStopped):
        if (policy == RECOVERY_POLICY_RESTART and replay_effects_allowed
                and not cancel_requested and not deadline_passed
                and launch_number < max_launches):
            return RecoveryDecision("replace_launch", "confirmed_stopped")
        if cancel_requested:
            return RecoveryDecision("uncertain", "cancelled")
        if deadline_passed:
            return RecoveryDecision("uncertain", "ExecutionTimeout")
        return RecoveryDecision("uncertain", "stopped_effects_unknown")
    if isinstance(probe, UnknownOutcome):
        if (policy == RECOVERY_POLICY_DEDUPLICATED and backend_deduplicates
                and not cancel_requested and not deadline_passed):
            return RecoveryDecision("same_launch", "deduplicated_unknown")
        return RecoveryDecision("uncertain", "UnknownOutcome")
    return RecoveryDecision("uncertain", "UnknownProbe")


def backoff_seconds(
    attempts: int,
    *,
    base: float,
    maximum: float,
    jitter: float = 0.0,
    override: float | None = None,
) -> float:
    """Capped exponential backoff with bounded jitter.

    An adapter may supply an explicit retry hint; it is still capped by the configured
    maximum so a backend cannot hold work out of recovery indefinitely.
    """
    if override is not None:
        value = max(0.0, float(override))
        value = min(maximum, value)
    else:
        exponent = max(0, min(20, int(attempts)))
        value = min(maximum, base * (2 ** exponent))
    if jitter > 0 and value > 0:
        value *= random.uniform(1.0 - jitter, 1.0 + jitter)
        value = min(maximum, value)
    return max(0.0, value)
