"""Supervised tool and skill execution.

This module owns the lifecycle a tool call gets when its author declares it can run
in the background: durable registration, one dispatch, a bounded foreground wait with
handoff, progress, cancellation, deadlines, heartbeats, and the terminal write.

Two invariants drive every design choice here:

* Exactly one tool reply. A foreground call answers with its result; a handed-off or
  explicit background call answers with a job envelope. Completion never reuses the
  originating ``tool_call_id``.
* The worker never writes the transcript. It commits its own fenced job record, a
  durable outbox event, and a pending-work revision; the run lease holder performs
  delivery.

Nothing here schedules model turns. A live SDK supervisor must exist for automatic
continuation, which is why the SDK owns the scheduler and this module owns execution.
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any
from uuid import uuid4

from . import telemetry
from .async_utils import WaitBudgetExceeded, bounded
from .config import AgentConfig, AsyncToolConfig
from .control import continuation_record
from .errors import ExecutionIdentityError, RecoveryRequired
from .events import EventBus
from .json_logging import safe_error_metadata
from .store import Store
from .types import (
    JSON,
    TERMINAL_JOB_STATES,
    AsyncJobController,
    ExecutionAdapter,
    JobCancelled,
    Lease,
    PendingToolRecord,
    RemoteOperation,
    ToolCompleted,
    ToolDispatchResult,
    ToolPending,
    ToolRejected,
    ToolResult,
    json_text,
)

logger = logging.getLogger("perennial_agent")

Handler = Callable[[JSON, AsyncJobController | None], Awaitable[ToolResult | ToolDispatchResult | str | JSON] | ToolResult | ToolDispatchResult | str | JSON]

# An adapter may report any of these; every one must survive persistence unchanged.
OUTCOME_STATES = frozenset({"completed", "failed", "cancelled", "uncertain"})


@dataclass(frozen=True, slots=True)
class ExecutionTarget:
    """What will actually run: a local handler, an adapter, or an application callback."""

    tool_name: str
    skill_name: str | None
    handler: Handler | None
    adapter: ExecutionAdapter | None = None
    backend: str = "inprocess"
    handler_version: str = "1"
    timeout_seconds: float | None = None
    # Digest of the business argument contract. Together with tool/skill identity,
    # backend and handler version it forms the immutable identity that recovery must
    # match before claiming work.
    arguments_contract: str = "1"
    # A foreground-only capability must never be handed off: the caller was promised a
    # bounded synchronous call, so exceeding the threshold waits instead of promoting.
    background_supported: bool = True
    # Where a detached call's result goes after a fork: ``origin`` or ``follow``.
    fork_delivery: str = "origin"

    @property
    def identity_hash(self) -> str:
        return execution_identity(self)


def execution_identity(target: ExecutionTarget) -> str:
    """Stable digest of what was authorized to run. Never includes call arguments."""
    raw = json_text({
        "tool": target.tool_name,
        "skill": target.skill_name,
        "backend": target.backend,
        "handler_version": target.handler_version,
        "arguments_contract": target.arguments_contract,
    })
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    """A typed terminal result.

    Keeping state and certainty separate from ``is_error`` is what lets an adapter's
    ``uncertain`` or ``cancelled`` verdict reach the database without being collapsed
    into ``failed`` (which would falsely assert that effects did not happen).
    """

    content: str = ""
    is_error: bool = False
    state: str = "completed"
    side_effects_certain: bool = True
    error_type: str | None = None
    # Executor-reported accounting, kept in memory for ``after_tool``.
    usage: JSON = field(default_factory=dict)
    # ``state == "pending"``: the executor accepted the work and will report later.
    pending: ToolPending | None = None
    # Host records the reply names (ToolResult.refers), kept in memory like usage: the
    # foreground reply carries them; a result recovered from the job record does not.
    refers: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.state not in OUTCOME_STATES and self.state != "pending":
            raise ValueError(f"Unknown execution state {self.state!r}")

    @classmethod
    def from_value(cls, value: ToolResult | str | JSON | ToolCompleted | ToolPending
                   | ToolRejected) -> ExecutionOutcome:
        """Interpret a callback's return value, including the typed dispatch results."""
        if isinstance(value, ToolPending):
            return cls("", False, "pending", True, None, {}, value)
        if isinstance(value, ToolRejected):
            # The executor says it declined before acting, so the failure is certain.
            text = f"{value.reason} (code: {value.code})" if value.code else value.reason
            return cls(text, True, "failed", True, "ToolRejected")
        if isinstance(value, ToolCompleted):
            value = value.result
        result = ToolResult.from_value(value)
        return cls(result.content, result.is_error,
                   "failed" if result.is_error else "completed", usage=dict(result.usage),
                   refers=result.refers)


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """Either a real result (foreground) or a job envelope (handoff/background)."""

    result: ToolResult | None = None
    envelope: JSON | None = None
    job_id: str | None = None
    # The executor accepted the work but has not finished: the call is waiting externally.
    pending: PendingToolRecord | None = None
    usage: JSON = field(default_factory=dict)
    refers: tuple[str, ...] = ()

    @property
    def is_envelope(self) -> bool:
        return self.envelope is not None


@dataclass
class _Running:
    """Strong reference to a live execution task plus its control handles."""

    job_id: str
    conversation_id: str = ""
    task: asyncio.Task[None] = field(init=False)
    controller: AsyncJobController | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    execution_done: asyncio.Event = field(default_factory=asyncio.Event)
    persistence_task: asyncio.Future[ToolResult] | None = None
    outcome: ToolResult | None = None
    heartbeat: asyncio.Task[None] | None = None
    operation: Any = None
    adapter: ExecutionAdapter | None = None
    cancel_forwarded: bool = False
    settled: bool = False
    # The claim this task holds. Shutdown settlement must present it, or the fence
    # rejects the write and the job stays `running` instead of becoming `uncertain`.
    generation: int = 0
    adapter_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    cancel_outcome: ExecutionOutcome | None = None
    # Set when renewal can no longer be confirmed before the granted lease elapses.
    authority_expired: bool = False
    authority_until: float | None = None
    cancel_task: asyncio.Task[ExecutionOutcome | None] | None = None
    usage: JSON = field(default_factory=dict)
    refers: tuple[str, ...] = ()


class ExecutionSupervisor:
    def __init__(
        self,
        store: Store,
        events: EventBus,
        config: AsyncToolConfig,
        agent: AgentConfig,
    ) -> None:
        self.persist_result: Callable[..., Awaitable[ToolResult]] | None = None
        self.store = store
        self.events = events
        self.config = config
        self.agent = agent
        self.owner = str(uuid4())
        self._running: dict[str, _Running] = {}
        self._progress_buckets: dict[str, int] = {}
        self._stop = asyncio.Event()
        # One maintenance writer. The scheduler, a foreground admission retry, and the
        # close path all need the same outbox/archive/purge cycle; letting two of them
        # run concurrently let one claim an outbox row while the other tried to purge the
        # job that owed it, which made capacity recovery depend on timing.
        self._maintenance_lock = asyncio.Lock()
        # Fair, advancing retention pagination: a permanently unread prefix must not
        # starve every other conversation's eligible records.
        self.retention_cursor: tuple[float, str] | None = None
        # Names the supervisor may relaunch during recovery, registered by the SDK.
        self.launch_targets: dict[str, ExecutionTarget] = {}
        self.target_resolver: Callable[[JSON], Awaitable[ExecutionTarget | None]] | None = None
        self._progress_at: dict[str, float] = {}
        self._progress_pending: dict[str, tuple[str | None, float | None, int]] = {}

    # -- capacity ---------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self.config.enabled

    async def admission_error(self, conversation_id: str,
                              timeout: float | None = None) -> str | None:  # noqa: ASYNC109 -- bounded public wait API
        """Return a capacity refusal message, or ``None`` when admission is allowed.

        Capacity is per conversation. A database-wide cap would let one owner's work
        refuse another owner's legitimate call, so none exists: the model response's own
        call-count bound is the parallelism limit for a round.
        """
        counts = await self.store.running_job_counts(conversation_id)
        if counts["conversation_running"] >= self.config.max_running_jobs_per_conversation:
            return (
                f"Capacity: this conversation already has "
                f"{counts['conversation_running']} running execution(s) "
                f"(limit {self.config.max_running_jobs_per_conversation})."
            )
        if counts["queued"] >= self.config.max_queued_jobs:
            return (
                f"Capacity: {counts['queued']} executions are queued "
                f"(limit {self.config.max_queued_jobs}). Retry later."
            )
        storage = await self.storage_refusal(conversation_id)
        if storage is not None:
            return storage
        if timeout is not None and timeout <= 0:
            return "Execution deadline must be positive"
        return None

    async def storage_refusal(self, conversation_id: str) -> str | None:
        """A retained-record/byte refusal, separate from live capacity.

        These refusals can be transient: the rows may be fully read and merely awaiting
        archival and purge. Keeping the reason separate lets the caller run one bounded
        maintenance pass and re-check before telling the model to stop.
        """
        # Retained storage is bounded. Reaching the bound must never silently discard an
        # unread outcome, so new work is refused instead and the reason is explicit.
        retained = await self.store.retained_job_count(conversation_id)
        if retained >= self.config.max_retained_jobs_per_conversation:
            return (
                f"Capacity: {retained} job records are retained for this conversation "
                f"(limit {self.config.max_retained_jobs_per_conversation}). Finished jobs are "
                "archived automatically after they are read; retry later."
            )
        return None

    # -- lifecycle --------------------------------------------------------
    async def dispatch(
        self,
        lease: Lease,
        *,
        conversation_id: str,
        run_id: str,
        execution_key: str,
        arguments: JSON,
        target: ExecutionTarget,
        mode: str,
    ) -> DispatchOutcome:
        """Register, dispatch once, and answer with a result or a job envelope."""
        refusal = await self.admission_error(conversation_id)
        if refusal is not None and await self.storage_refusal(conversation_id) is not None:
            # Retention can be the only blocker: the rows are fully read and merely
            # awaiting archival/purge. Foreground-only deployments have no background
            # scheduler doing that, so run one maintenance cycle and re-check. The wait is
            # bounded, so a tool call cannot queue indefinitely behind a backlog sweep.
            await self.maintain(wait_seconds=self._maintenance_wait())
            refusal = await self.admission_error(conversation_id)
        if refusal:
            # A capacity refusal is decided before any side effect.
            return DispatchOutcome(result=ToolResult(refusal, True))

        # A detached call answers with a job handle like a background one; the run does
        # not wait for it (see AgentSDK._dispatch_external).
        explicit_background = mode in {"background", "detached"}
        try:
            job = await self.store.register_execution(
                lease, conversation_id,
                run_id=run_id,
                execution_key=execution_key,
                tool_name=target.tool_name,
                skill_name=target.skill_name,
                arguments=arguments,
                requested_mode=mode,
                backend=target.backend,
                handler_version=target.handler_version,
                identity_hash=target.identity_hash,
                background_visible=explicit_background,
                delivery=target.fork_delivery,
                timeout_seconds=target.timeout_seconds or self._execution_timeout(),
                limits=self.config,
            )
        except ExecutionIdentityError as exc:
            # The durable journal and the live registry disagree. Never dispatch the
            # replacement handler: the reply names the mismatch and the job stays queued.
            logger.warning("execution_identity_mismatch", extra={
                "job_execution_key": execution_key, "error_type": type(exc).__name__,
                "error_code": exc.code})
            raise
        except ValueError as exc:
            return DispatchOutcome(result=ToolResult(str(exc), True))
        if job["state"] in {"completed", "failed", "cancelled", "uncertain"}:
            # A recovered tool journal entry can point at an already-resolved job.
            return DispatchOutcome(result=result_from_job(job), job_id=job["id"])
        if job["state"] == "pending":
            # The executor already accepted this exact operation. It is never redispatched.
            return await self._pending_verdict(job, {})
        if job["cancel_requested_at"] is not None:
            return DispatchOutcome(
                result=ToolResult("Execution was cancelled before it started.", True),
                job_id=job["id"],
            )

        await self.events.emit(
            conversation_id, "job_registered",
            {"job_id": job["id"], "tool": target.tool_name, "mode": mode,
             "backend": target.backend, "state": job["state"]},
            run_id, lease=lease,
        )

        if explicit_background:
            await self.store.commit_background_reply(lease, job, self.envelope(job, reason="requested"))
        claimed = await self.store.claim_job(job["id"], self.owner, self._lease_ttl())
        if claimed is None:
            current = await self.store.get_job(conversation_id, job["id"]) or job
            if current["state"] in {"completed", "failed", "cancelled", "uncertain"}:
                return DispatchOutcome(result=result_from_job(current), job_id=job["id"])
            # Another supervisor owns it. Treat it like a handoff rather than failing.
            return DispatchOutcome(
                envelope=self.envelope(current, reason="already_running"), job_id=job["id"]
            )

        running = _Running(job_id=job["id"], conversation_id=conversation_id,
                           adapter=target.adapter,
                           generation=int(claimed["claim_generation"] or 0),
                           authority_until=claimed.get("_lease_monotonic"))
        running.controller = AsyncJobController(
            claimed["id"], execution_key, int(claimed["attempts"]),
            deadline=None,  # a monotonic deadline is established inside _supervise
            reporter=self._progress_reporter(
                claimed["id"], conversation_id, int(claimed["claim_generation"] or 0)),
        )
        running.task = asyncio.create_task(
            self._supervise(claimed, arguments, target, running), name=f"job-{job['id'][:8]}"
        )
        running.task.add_done_callback(_consume_task)
        # Keep a strong reference: a bare task can be garbage collected mid-flight.
        self._running[job["id"]] = running

        await self.events.emit(
            conversation_id, "job_dispatched",
            {"job_id": job["id"], "tool": target.tool_name, "mode": mode,
             "backend": target.backend},
            run_id, lease=lease,
        )

        if explicit_background:
            # Explicit background always answers with an envelope, even if it finishes
            # immediately; its payload travels on the background channel.
            current = await self.store.get_job(conversation_id, job["id"]) or claimed
            return DispatchOutcome(
                envelope=self.envelope(current, reason="requested"), job_id=job["id"]
            )

        finished = await self._wait_foreground(running, target)
        if finished:
            return await self._foreground_verdict(conversation_id, job["id"], execution_key,
                                                  usage=running.usage, refers=running.refers)
        if not target.background_supported:
            # Foreground-only capability: never outlive the promised caller lifetime by
            # silently promoting to background. The call stays synchronous but bounded.
            #
            # The supervisor's own bound ends at the execution deadline, and its terminal
            # write happens *after* that. Waiting exactly one budget would therefore
            # report "unresolved" for an execution that is settling at that very moment,
            # so a bounded settlement grace is added. It is a grace, not a retry: nothing
            # is re-executed, and a genuinely unresolved job still pauses the run.
            budget = max(0.1, target.timeout_seconds or self._execution_timeout())
            settled = await _wait_event(running.done, budget + self._settlement_grace())
            if not settled and running.execution_done.is_set():
                await running.done.wait()
                settled = True
            if not settled:
                # The supervisor is still waiting for settlement (for example a delayed
                # terminal write). A foreground reply must never invent an outcome, and
                # the pending tool journal is what recovery needs, so the run pauses.
                raise RecoveryRequired(execution_key)
            return await self._foreground_verdict(conversation_id, job["id"], execution_key,
                                                  usage=running.usage, refers=running.refers)
        # Threshold reached: hand off in the same transaction that made the job visible.
        handed = await self.store.promote_to_background(
            job["id"], self.owner, int(claimed["claim_generation"] or 0),
            reason="foreground_wait_exceeded", detach=self.config.handoff_mode == "detached",
        )
        current = handed or await self.store.get_job(conversation_id, job["id"]) or claimed
        if (current.get("state") in TERMINAL_JOB_STATES
                or current.get("state") in {"uncertain", "pending"}):
            # The task settled between the threshold expiring and the promotion. Reporting
            # a handoff here would tell the model to go and collect work that is already
            # in hand, and its `job_handoff` event would contradict the stored state.
            return await self._foreground_verdict(conversation_id, job["id"], execution_key,
                                                  usage=running.usage, refers=running.refers)
        await self.events.emit(
            conversation_id, "job_handoff",
            {"job_id": job["id"], "tool": target.tool_name,
             "elapsed_seconds": job_elapsed_seconds(current),
             "reason": "foreground_wait_exceeded"},
            run_id, lease=lease,
        )
        envelope = self.envelope(current, reason="foreground_wait_exceeded")
        await self.store.commit_background_reply(lease, current, envelope)
        return DispatchOutcome(envelope=envelope, job_id=job["id"])

    async def _pending_verdict(self, job: JSON, usage: JSON) -> DispatchOutcome:
        cont = await self.store.control.get_continuation(job["execution_key"])
        if cont is None:
            # A pending job without its reference cannot be waited on; recovery decides.
            raise RecoveryRequired(job["execution_key"])
        return DispatchOutcome(pending=continuation_record(cont), job_id=job["id"], usage=usage)

    async def _foreground_verdict(self, conversation_id: str, job_id: str,
                                  execution_key: str, *, usage: JSON | None = None,
                                  refers: tuple[str, ...] = ()) -> DispatchOutcome:
        """Answer a foreground call only from the durable terminal record.

        The local task may have observed a result before its terminal write committed,
        or the write may still be unresolved. Neither is an authoritative outcome, so a
        missing or non-terminal record pauses the run for recovery instead of returning
        a fabricated reply.
        """
        job = await self.store.get_job(conversation_id, job_id)
        if job is None:
            raise RecoveryRequired(execution_key)
        if job["state"] in TERMINAL_JOB_STATES:
            result = result_from_job(job)
            if refers and job["state"] == "completed":
                result = replace(result, refers=refers)
            return DispatchOutcome(result=result, job_id=job_id, usage=usage or {})
        if job["state"] == "pending":
            return await self._pending_verdict(job, usage or {})
        if job["state"] == "uncertain" and self.config.enabled:
            # Background execution is enabled, so the uncertain outcome has a delivery
            # path: report it and let the run pause at the next safe boundary for host
            # reconciliation, instead of fabricating a completed result.
            return DispatchOutcome(result=result_from_job(job), job_id=job_id)
        # A foreground-only deployment has no way to deliver a later result, and a
        # still-`running` row means settlement itself is unresolved. Neither is an
        # authoritative outcome, so the pending journal is kept and the run pauses.
        raise RecoveryRequired(execution_key)

    async def _wait_foreground(self, running: _Running, target: ExecutionTarget) -> bool:
        """Wait up to the threshold without cancelling the work."""
        if not target.background_supported:
            # Promotion is impossible, so waiting the threshold would only delay a reply
            # that must be synchronous anyway. The execution deadline still applies.
            return running.done.is_set()
        execution_wait = asyncio.create_task(running.execution_done.wait())
        done_wait = asyncio.create_task(running.done.wait())
        try:
            await asyncio.wait({execution_wait, done_wait},
                timeout=self.config.foreground_yield_after_seconds, return_when=asyncio.FIRST_COMPLETED)
            if running.execution_done.is_set():
                # Persistence and summarization are settlement, outside the execution
                # deadline and the foreground handoff threshold.
                await running.done.wait()
            return running.done.is_set()
        finally:
            execution_wait.cancel()
            done_wait.cancel()
            await asyncio.gather(execution_wait, done_wait, return_exceptions=True)

    async def _supervise(self, job: JSON, arguments: JSON, target: ExecutionTarget,
                         running: _Running) -> None:
        job_id = job["id"]
        conversation_id = job["conversation_id"]
        generation = int(job["claim_generation"] or 0)
        # One clock domain. `deadline_remaining` was computed by the database in the same
        # transaction that set `deadline_at`; subtracting the host clock from a database
        # epoch timestamp let clock drift extend or truncate the budget. The resulting
        # duration is then enforced with the local monotonic clock.
        remaining = job.get("deadline_remaining")
        if remaining is None:
            # A deadline with no database remainder cannot be reconstructed safely, and
            # granting a fresh full budget would extend an already-running execution.
            remaining = (self._execution_timeout()
                         if job.get("deadline_at") is None else 0.0)
        remaining = max(0.0, float(remaining))
        local_deadline = job.get("_deadline_monotonic")
        if local_deadline is not None:
            remaining = min(remaining, max(0.0, float(local_deadline) - time.monotonic()))
        if running.controller is not None:
            running.controller._deadline = time.monotonic() + remaining
        running.heartbeat = asyncio.create_task(
            self._heartbeat(job_id, generation, running), name=f"job-heartbeat-{job_id[:8]}"
        )
        outcome = ToolResult("Execution settlement is unresolved; reconcile before retrying.", True)
        authoritative: JSON | None = None
        try:
            # `bounded()` establishes a hard bound on *this supervisor's* wait. A handler
            # that catches `CancelledError` and keeps running can no longer hold the job
            # in `running` forever: its task is cancelled, retained, and settlement is
            # written independently. That is not a claim that Python stopped the handler.
            if remaining <= 0:
                raise WaitBudgetExceeded
            settlement = await bounded(self._invoke(target, arguments, running, job), remaining)
        except asyncio.CancelledError:
            self._request_stop(running)
            # Local cancellation of the SDK: the external effect may continue.
            authoritative = await self._settle(job_id, generation, ExecutionOutcome(
                "Execution was interrupted; the external outcome is unknown.",
                True, "uncertain", False, "Cancelled"))
            outcome = ToolResult("Execution was interrupted; outcome unknown.", True)
            raise
        except WaitBudgetExceeded:
            self._request_stop(running)
            authoritative = await self._settle(job_id, generation, ExecutionOutcome(
                "Execution exceeded its deadline; the outcome is uncertain.",
                True, "uncertain", False, "ExecutionTimeout"))
            outcome = ToolResult("Execution exceeded its deadline; the outcome is uncertain.", True)
        except JobCancelled:
            # Only certain when the backend confirmed termination (see _invoke_adapter).
            authoritative = await self._settle(job_id, generation, ExecutionOutcome(
                "Execution was cancelled.", True, "cancelled", True))
            outcome = ToolResult("Execution was cancelled.", True)
        except Exception as exc:
            self._request_stop(running)
            # An exception after an external effect is not evidence that the effect did
            # not happen, so certainty is only claimed for the pre-effect error classes.
            certain = False
            state = "uncertain"
            authoritative = await self._settle(job_id, generation, ExecutionOutcome(
                f"Execution failed: {type(exc).__name__}", True, state, certain,
                type(exc).__name__))
            await self._emit_failure(conversation_id, job_id, exc)
            outcome = ToolResult(f"Execution failed: {type(exc).__name__}", True)
        else:
            running.execution_done.set()
            running.usage = settlement.usage
            running.refers = settlement.refers
            authoritative = await self._settle(job_id, generation, settlement)
            outcome = _job_outcome(authoritative) if authoritative else outcome
        finally:
            # Waiter completion must never depend on the terminal SQL write succeeding:
            # a foreground caller would otherwise wait for an event that never arrives.
            if authoritative is not None:
                outcome = _job_outcome(authoritative)
            running.outcome = outcome
            running.settled = True
            running.done.set()
            self._running.pop(job_id, None)
            self._progress_buckets.pop(job_id, None)
            self._progress_at.pop(job_id, None)
            self._progress_pending.pop(job_id, None)
            heartbeat = running.heartbeat
            if heartbeat is not None and not heartbeat.done():
                heartbeat.cancel()
                try:
                    await bounded(asyncio.gather(heartbeat, return_exceptions=True), 0.1)
                except TimeoutError:
                    pass

    async def _heartbeat(self, job_id: str, generation: int, running: _Running) -> None:
        """Renew ownership, and observe durable cancellation requests.

        Without this the job lease simply expires after its TTL, so a second SDK
        instance would classify live work as abandoned. It also carries cancellation
        across processes: a request written by another instance reaches this owner.

        Renewal *failure* is not just a log line: local authority is derived from the
        last confirmed renewal and its granted duration, on the monotonic clock. Once
        that bound passes, the owner revokes local work even if every write kept failing.
        Continuing to run without a cancellation signal while another process is
        entitled to reconcile is not a recoverable state.
        """
        interval = max(0.05, self.config.heartbeat_seconds)
        loop = asyncio.get_running_loop()
        ttl = self._lease_ttl()
        # A write that never returns must not silently outlive the granted lease: bound
        # each renewal/control round trip, then apply the same authority deadline.
        round_trip_budget = max(0.05, min(ttl, interval * 3))
        authority_until = running.authority_until or (loop.time() + ttl)
        while True:
            await asyncio.sleep(min(interval, max(0.0, authority_until - loop.time())))
            if loop.time() >= authority_until:
                await self._revoke_authority(running, "heartbeat_lease_expired")
                return
            sent_at = loop.time()
            try:
                alive: bool | None = await bounded(
                    self.store.job_heartbeat(job_id, self.owner, generation, ttl),
                    min(round_trip_budget, max(0.0, authority_until - loop.time())))
            except asyncio.CancelledError:
                raise
            except TimeoutError:
                alive = None
            except Exception:
                alive = None
            if alive is False:
                # Ownership was taken away: stop writing and stop local work, and let
                # reconciliation decide the unresolved outcome.
                logger.warning("job_ownership_lost", extra={
                    "job_execution_key": running.job_id, "error_type": "lease_rejected"})
                await self._revoke_authority(running, "lease_rejected")
                return
            if alive:
                authority_until = sent_at + ttl
                if loop.time() >= authority_until:
                    await self._revoke_authority(running, "late_renewal")
                    return
                try:
                    control = await bounded(
                        self.store.job_control(job_id),
                        min(round_trip_budget, max(0.0, authority_until - loop.time())))
                except asyncio.CancelledError:
                    raise
                except TimeoutError:
                    control = None
                except Exception:
                    control = None
                if control and control.get("cancel_requested_at") \
                        and running.controller is not None:
                    running.controller.request_cancel()
                    self._request_stop(running)
                    if running.persistence_task is not None:
                        running.persistence_task.cancel()
                continue
            # The write raised or exceeded its round-trip budget. Authority is derived
            # from the last *confirmed* renewal; when that window passes, local work stops.
            logger.warning("job_heartbeat_failed", extra={
                "job_execution_key": running.job_id, "error_type": "heartbeat_write"})
            if loop.time() >= authority_until:
                await self._revoke_authority(running, "heartbeat_write_failed")
                return

    async def _revoke_authority(self, running: _Running, reason: str) -> None:
        """Stop local work once the claim can no longer be confirmed.

        Requests cooperative cancellation, gives a terminable backend a bounded window
        to confirm, then cancels the supervisor task so a cancellation-resistant handler
        cannot keep acting as an apparently healthy owner. The terminal write remains
        fenced: an expired owner cannot overwrite a successor's outcome.
        """
        if running.authority_expired:
            return
        running.authority_expired = True
        logger.warning("job_authority_revoked", extra={
            "job_execution_key": running.job_id, "reason": reason})
        self._request_stop(running)
        task = running.task
        if task is not None and not task.done():
            task.cancel()

    def _request_stop(self, running: _Running) -> None:
        if running.controller is not None:
            running.controller.request_cancel()
        if (running.adapter is not None and running.operation is not None
                and (running.cancel_task is None or running.cancel_task.done())):
            forward = asyncio.create_task(
                self._forward_cancel(running.job_id, running.generation, running),
                name=f"job-cancel-{running.job_id[:8]}")
            running.cancel_task = forward
            forward.add_done_callback(_consume_task)

    async def _forward_cancel(self, job_id: str, generation: int,
                              running: _Running) -> ExecutionOutcome | None:
        if running.adapter is None or running.operation is None:
            return None

        async def send() -> ExecutionOutcome | None:
            # The wait for this lock is part of the cancellation budget too. A stuck
            # status() call must not make public cancellation hang indefinitely.
            async with running.adapter_lock:
                if running.cancel_forwarded:
                    return running.cancel_outcome
                cancel = getattr(running.adapter, "cancel", None)
                if not callable(cancel):
                    return None
                running.cancel_forwarded = True
                status = await cancel(running.operation)
                if status is not None and status.state in OUTCOME_STATES:
                    running.cancel_outcome = self._adapter_outcome(status)
                return running.cancel_outcome

        try:
            return await bounded(send(), self.config.cancel_confirm_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            outcome = ExecutionOutcome(
                "Backend cancellation could not be confirmed.", True,
                "uncertain", False, type(exc).__name__)
            if running.cancel_forwarded:
                running.cancel_outcome = outcome
            return outcome

    @telemetry.traced("agent.tool.execute")
    async def _invoke(self, target: ExecutionTarget, arguments: JSON,
                      running: _Running, job: JSON) -> ExecutionOutcome:
        telemetry.annotate(conversation_id=job["conversation_id"], run_id=job["run_id"])
        controller = running.controller
        assert controller is not None
        if target.adapter is not None:
            return await self._invoke_adapter(target.adapter, arguments, running, job)
        handler = target.handler
        if handler is None:
            return ExecutionOutcome("No handler is configured for this execution.", True, "failed")
        value: Any
        if inspect.iscoroutinefunction(handler):
            value = handler(arguments, controller)
        else:
            # Blocking work must not occupy the event loop: the threshold, heartbeats
            # and lease renewal all depend on the loop staying responsive.
            value = await asyncio.to_thread(handler, arguments, controller)
        if inspect.isawaitable(value):
            value = await value
        return ExecutionOutcome.from_value(value)

    async def _invoke_adapter(self, adapter: ExecutionAdapter, arguments: JSON,
                              running: _Running, job: JSON) -> ExecutionOutcome:
        """Start the backend, then poll it while honouring cancellation requests.

        A cancellation request must reach ``adapter.cancel``; confirming a cancellation
        merely because a local token was set would be a false assurance that external
        work stopped.
        """
        generation = int(job["claim_generation"] or 0)
        assert running.controller is not None
        if running.controller.cancel_requested:
            return ExecutionOutcome("Execution stopped before backend dispatch.", True,
                                    "uncertain", False, "Cancelled")
        operation = running.operation or await adapter.start(arguments, running.controller)
        running.operation = operation
        operation_id = getattr(operation, "operation_id", None)
        if operation_id:
            await self.store.set_remote_operation(job["id"], self.owner, generation,
                                                 operation_id)
        poll = max(0.05, min(1.0, self.config.scheduler_poll_seconds))
        while True:
            if running.settled or running.authority_expired or self._stop.is_set():
                self._request_stop(running)
                return ExecutionOutcome("Execution ownership ended; reconcile the backend.",
                                        True, "uncertain", False, "OwnerLost")
            if running.controller is not None and running.controller.cancel_requested:
                verdict = await self._forward_cancel(job["id"], generation, running)
                if verdict is not None:
                    return verdict
                return await self._await_adapter_cancellation(adapter, operation, poll)
            async with running.adapter_lock:
                if running.cancel_outcome is not None:
                    return running.cancel_outcome
                status = await adapter.status(operation)
            if status.state in OUTCOME_STATES:
                return self._adapter_outcome(status)
            await asyncio.sleep(poll)

    async def _await_adapter_cancellation(self, adapter: ExecutionAdapter, operation: Any,
                                          poll: float) -> ExecutionOutcome:
        """Poll until termination is observable, or report honestly that it is unknown."""
        cancel = getattr(adapter, "cancel", None)
        if not callable(cancel):
            # No termination capability: the outcome cannot be confirmed.
            return ExecutionOutcome(
                "Cancellation requested, but this backend cannot confirm termination; "
                "the external outcome is uncertain.",
                True, "uncertain", False, "CancelUnconfirmed")
        budget = time.monotonic() + max(1.0, min(30.0, self.config.heartbeat_seconds * 6))
        while time.monotonic() < budget:
            status = await adapter.status(operation)
            if status.state in OUTCOME_STATES:
                # A backend that finished before the cancellation landed reports its real
                # outcome; only an observed `cancelled` confirms termination.
                return self._adapter_outcome(status)
            await asyncio.sleep(poll)
        return ExecutionOutcome(
            "Cancellation was requested but termination could not be confirmed; the "
            "external outcome is uncertain.",
            True, "uncertain", False, "CancelUnconfirmed")

    @staticmethod
    def _adapter_outcome(status: Any) -> ExecutionOutcome:
        """Preserve the backend's own verdict; never reinterpret it as a failure.

        A confirmed cancellation is *known* (we established that work stopped), while an
        uncertain verdict is the only state that means we do not know what happened.
        """
        return ExecutionOutcome(
            status.content or "",
            bool(status.is_error) or status.state != "completed",
            status.state,
            status.state != "uncertain",
            status.state if status.state in {"uncertain", "cancelled"} else None,
        )

    # -- terminal writes ---------------------------------------------------
    async def _settle(self, job_id: str, generation: int,
                      outcome: ExecutionOutcome | None) -> JSON | None:
        """Commit exactly one terminal outcome under the current claim generation."""
        if self._stop.is_set() and job_id not in self._running:
            return None
        pending_progress = self._progress_pending.pop(job_id, None)
        if pending_progress:
            try:
                await self.store.report_job_progress(job_id, self.owner, pending_progress[2],
                    message=pending_progress[0], fraction=pending_progress[1],
                    max_bytes=self.config.max_progress_bytes)
            except Exception:
                logger.warning("final_progress_write_failed", extra={"job_id": job_id})
        if outcome is None:
            outcome = ExecutionOutcome("Execution produced no result.", True, "failed")
        if outcome.state == "pending" and outcome.pending is not None:
            # The reference is made durable before anything waits on it. If the claim was
            # lost meanwhile, nothing is recorded and reconciliation decides.
            parked = await self.store.control.park_pending(
                job_id, self.owner, generation, outcome.pending)
            if parked is None:
                return None
            await self.events.publish(parked["events"])
            return parked["job"]
        if self.persist_result is not None:
            source = await self.store.execution_job(job_id)
            if source is not None:
                running = self._running.get(job_id)
                task = asyncio.ensure_future(self.persist_result(source, ToolResult(outcome.content, outcome.is_error)))
                if running is not None:
                    running.persistence_task = task
                try:
                    persisted = await task
                except asyncio.CancelledError:
                    if running is not None:
                        running.persistence_task = None
                    # The execution already returned its outcome. Cancellation of its
                    # optional digest must not discard that authoritative result. A
                    # cancelled summary leaves a ready failed-summary row to reuse.
                    persisted = await self.persist_result(source, ToolResult(outcome.content, outcome.is_error))
                finally:
                    if running is not None:
                        running.persistence_task = None
                outcome = replace(outcome, content=persisted.content)
        job = await self.store.settle_job(
            job_id, self.owner, generation,
            state=outcome.state, content=outcome.content, is_error=outcome.is_error,
            side_effects_certain=outcome.side_effects_certain,
            error_type=outcome.error_type,
        )
        if job is None:
            logger.debug("job_settlement_ignored", extra={"job_id": job_id})
            return None
        # Observability publication is independent of successful durable settlement.
        return job

    async def _emit_failure(self, conversation_id: str, job_id: str,
                            exc: BaseException) -> None:
        # Only allowlisted metadata enters the durable event journal. An exception string
        # can carry SQL parameters, prompt fragments, or tool output, and durable events
        # are a second retention surface that must obey the same metadata-only rule.
        payload = safe_error_metadata(exc, operation="job_execution")
        payload["job_id"] = job_id
        try:
            await self.events.emit(conversation_id, "job_exception", payload)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Observability failure must never prevent settlement.
            logger.warning("job_exception_emit_failed", extra={"job_execution_key": job_id})

    # -- helpers -----------------------------------------------------------
    def _maintenance_wait(self) -> float:
        """How long an admission retry waits for an in-flight maintenance cycle.

        Bounded, and derived from existing configuration: long enough that the retry
        observes a real cycle instead of the timing of a publish tick, short enough that a
        tool call is never held behind a backlog sweep.
        """
        return max(1.0, min(10.0, float(self.config.outbox_publish_seconds) * 4 + 1.0))

    def _settlement_grace(self) -> float:
        """How long a foreground caller waits for a deadline-triggered terminal write.

        Bounded and derived from existing configuration so it cannot become an unbounded
        wait. It does not extend the execution budget: the handler has already been
        stopped by the deadline when this matters.
        """
        return max(1.0, min(5.0, float(self.config.cancel_confirm_seconds)))

    def _execution_timeout(self) -> float:
        """The one default execution budget for both foreground and background work."""
        if self.config.enabled:
            return self.config.execution_timeout_seconds
        # In a foreground-only deployment the operational tool budget is authoritative.
        return self.agent.tool_timeout_seconds

    def _lease_ttl(self) -> float:
        # Two heartbeats of slack so a stalled loop does not lose ownership instantly.
        return max(self.config.heartbeat_seconds * 3, 15.0)

    def _progress_reporter(self, job_id: str, conversation_id: str | None = None,
                           generation: int = 0):
        async def report(message: str | None, fraction: float | None) -> None:
            now = time.monotonic()
            self._progress_pending[job_id] = (message, fraction, generation)
            if message != "done" and fraction != 1.0 and now - self._progress_at.get(job_id, -1e9) < 0.1:
                return
            self._progress_at[job_id] = now
            self._progress_pending.pop(job_id, None)
            revision = await self.store.report_job_progress(
                job_id, self.owner, generation, message=message, fraction=fraction,
                max_bytes=self.config.max_progress_bytes,
            )
            if revision <= 0:
                return
            # Progress events are throttled to whole 10% steps: a chatty handler must not
            # turn observability into a write-amplification problem.
            if conversation_id:
                bucket = int((fraction or 0) * 10)
                previous = self._progress_buckets.get(job_id, -1)
                if bucket > previous or message == "done":
                    self._progress_buckets[job_id] = bucket
                    await self.events.emit(
                        conversation_id, "job_progress",
                        {"job_id": job_id, "fraction": fraction,
                         "message": (message or "")[:120], "revision": revision},
                    )
        return report

    def envelope(self, job: JSON, *, reason: str | None = None) -> JSON:
        """The only tool reply for an explicit background or handed-off call."""
        payload: JSON = {
            "job_id": job["code"],
            "state": job["state"],
            "execution_mode": job["requested_mode"],
            "background_reason": reason or job.get("background_reason") or "requested",
            "elapsed_seconds": job_elapsed_seconds(job),
            "progress": job.get("progress") or None,
            "message": (
                "Execution continues in the background. Automatic delivery sends finished results "
                "as background_jobs outputs. Use background_jobs to list jobs, read or wait for "
                "this one by its job_id, and read_tool_result for stored output."
            ),
        }
        if job["requested_mode"] == "detached":
            payload["message"] = (
                "Execution continues detached: you may answer now. The result is delivered to "
                "this conversation when it finishes, and starts a new turn if the conversation "
                "is idle. If you need it before answering, call background_jobs with "
                "action wait and this job_id.")
        if job["state"] == "queued":
            # Queued for a moment (capacity, or the worker has not picked it up yet): the
            # mode's guidance still applies, so it is kept.
            payload["message"] = "Execution is queued and starts shortly. " + (
                payload["message"] if job["requested_mode"] == "detached" else "")
            payload["message"] = payload["message"].strip()
        return payload

    # -- wait / observe ----------------------------------------------------
    async def wait_for_job(self, conversation_id: str, job_id: str,
                           timeout: float) -> JSON | None:  # noqa: ASYNC109 -- bounded public wait API
        """Block until the durable record is terminal, or the timeout expires.

        A local task finishing is not the same event as its terminal write landing: the
        write can be briefly delayed, or unresolved altogether. Returning immediately on
        task completion therefore handed callers a non-terminal row while the outcome was
        still in flight. The remaining part of the caller's own timeout is spent polling
        the durable row, so "wait" means "wait for the record", as documented.
        """
        started = time.monotonic()
        running = self._running.get(job_id)
        if running is not None:
            await _wait_event(running.done, timeout)
        deadline = started + timeout
        poll = max(0.05, min(1.0, self.config.scheduler_poll_seconds))
        while True:
            job = await self.store.get_job(conversation_id, job_id)
            if job is None:
                return None
            if job["state"] in {"completed", "failed", "cancelled", "uncertain"}:
                return job
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return job
            await asyncio.sleep(min(poll, remaining))

    async def cancel_job(self, conversation_id: str, job_id: str, reason: str | None) -> JSON | None:
        job = await self.store.get_job(conversation_id, job_id)
        if job is None:
            return None
        requested = await self.store.request_job_cancel(job_id, reason)
        running = self._running.get(job_id)
        if running is not None and running.controller is not None:
            running.controller.request_cancel()
            if running.persistence_task is not None:
                running.persistence_task.cancel()
            # A terminable adapter is asked immediately rather than waiting for the next
            # heartbeat tick; the confirmation still requires observed termination.
            await self._forward_cancel(
                job_id, int(requested["claim_generation"] or 0), running)
        await self.events.emit(
            conversation_id,
            "job_cancelled" if requested["state"] == "cancelled" else "job_cancel_requested",
            {"job_id": job_id, "state": requested["state"],
             "confirmed": bool(requested["cancel_confirmed_at"]),
             "reason": (reason or "")[:120]},
            requested["run_id"],
        )
        return requested

    async def cancel_conversation(self, conversation_id: str) -> None:
        """Stop local work for one conversation and let it settle as uncertain.

        This is used when the SDK run itself is cancelled. Cancelling the supervisor
        task is what makes the settlement honest: the external effect may continue,
        but the job no longer claims to be a healthy running execution.
        """
        items = [item for item in self._running.values()
                 if item.conversation_id == conversation_id]
        for item in items:
            self._request_stop(item)
            if item.task is not None and not item.task.done():
                item.task.cancel()
        tasks = [item.task for item in items if item.task is not None]
        if tasks:
            try:
                await bounded(asyncio.gather(*tasks, return_exceptions=True), 0.5)
            except TimeoutError:
                # The task is retained and observed; the caller must not wait forever.
                pass

    def local_jobs(self) -> list[str]:
        return sorted(self._running)

    # -- recovery and retention -------------------------------------------
    async def _resolve_target(self, job: JSON) -> tuple[ExecutionTarget | None, str | None]:
        """Resolve the live target and separate "unavailable" from "identity changed"."""
        try:
            target = (await self.target_resolver(job) if self.target_resolver
                      else self.launch_targets.get(job["tool_name"]))
            return target, None
        except ExecutionIdentityError:
            return None, "ExecutionIdentityMismatch"

    async def reconcile_expired(self) -> JSON:
        """Resolve work whose owner disappeared.

        A job that was never dispatched can be picked up again by this supervisor. A job
        that had already started may have produced side effects, so its outcome becomes
        `uncertain` and waits for the host; it is never silently re-run.
        """
        expired = await self.store.expired_jobs(limit=self.config.cleanup_batch_size)
        recovered: list[str] = []
        uncertain: list[str] = []
        refused: list[str] = []
        for job in expired:
            if job["id"] in self._running:
                continue
            target, refusal = await self._resolve_target(job)
            if refusal is not None:
                if job["started_at"] is None and int(job["attempts"] or 0) == 0:
                    if await self.store.record_execution_refusal(
                            job["id"], int(job["claim_generation"] or 0), refusal):
                        refused.append(job["id"])
                    continue
                marked = await self.store.mark_job_uncertain(
                    job["id"], None, refusal,
                    expected_generation=int(job["claim_generation"] or 0))
                if marked is not None:
                    uncertain.append(job["id"])
                continue
            if job["started_at"] is None and int(job["attempts"] or 0) == 0:
                if target is None or not target.background_supported:
                    continue
                claimed = await self.store.claim_next_queued(
                    self.owner, self._lease_ttl(), conversation_id=job["conversation_id"],
                    job_id=job["id"],
                )
                if claimed is not None and claimed["id"] == job["id"]:
                    recovered.append(job["id"])
                    self._resume_claimed(claimed, target)
                    continue
            reconnect = getattr(target.adapter, "reconnect", None) if target else None
            if target and job.get("remote_operation_id") and callable(reconnect):
                try:
                    operation = await bounded(reconnect(RemoteOperation(job["remote_operation_id"])),
                                              min(1.0, self.config.heartbeat_seconds))
                    if operation:
                        claimed = await self.store.reclaim_remote_job(job, self.owner, self._lease_ttl())
                        if claimed:
                            self._resume_claimed(claimed, target, operation=operation)
                            recovered.append(job["id"])
                            continue
                except Exception:
                    logger.warning("job_reconnect_failed", extra={
                        "job_execution_key": job["id"], "error_type": "reconnect"})
            marked = await self.store.mark_job_uncertain(
                job["id"], None, "OwnerLost",
                expected_generation=int(job["claim_generation"] or 0))
            if marked is not None:
                uncertain.append(job["id"])
        if uncertain or recovered or refused:
            # Durable, not just a log line: `manage jobs reconcile` and the report both
            # need this to be observable after the fact.
            for conversation_id in {job["conversation_id"] for job in expired}:
                await self.events.emit(
                    conversation_id, "jobs_reconciled",
                    {"refused": [i for i in refused
                                 if any(j["id"] == i and j["conversation_id"] == conversation_id
                                        for j in expired)],
                     "uncertain": [i for i in uncertain
                                   if any(j["id"] == i and j["conversation_id"] == conversation_id
                                          for j in expired)],
                     "recovered": [i for i in recovered
                                   if any(j["id"] == i and j["conversation_id"] == conversation_id
                                          for j in expired)]},
                )
        return {"recovered": recovered, "uncertain": uncertain, "refused": refused}

    def _resume_claimed(self, job: JSON, target: ExecutionTarget | None = None, *, operation: Any = None) -> None:
        """Restart a never-started job we just re-claimed, through the registered target."""
        target = target or self.launch_targets.get(job["tool_name"])
        if target is None:
            # No local target for this name: leave it running under our ownership so the
            # next sweep treats it as expired rather than silently dropping it.
            logger.warning("recovered_job_without_target", extra={"job_id": job["id"]})
            return
        running = _Running(job_id=job["id"], conversation_id=job["conversation_id"],
                           adapter=target.adapter, operation=operation,
                           generation=int(job["claim_generation"] or 0),
                           authority_until=job.get("_lease_monotonic"))
        generation = int(job["claim_generation"] or 0)
        running.controller = AsyncJobController(
            job["id"], job["execution_key"], int(job["attempts"]),
            reporter=self._progress_reporter(job["id"], job["conversation_id"], generation),
        )
        running.task = asyncio.create_task(
            self._supervise(job, job["arguments"], target, running),
            name=f"job-recovered-{job['id'][:8]}")
        running.task.add_done_callback(_consume_task)
        self._running[job["id"]] = running

    async def run_retention(self) -> JSON:
        """Periodic maintenance: archive eligible jobs, then purge expired archives.

        Neither step deletes transcript history. Cleanup only removes operational
        records whose result the model has already read completely.
        """
        # A foreground reply is its result's permanent copy. Anchoring those records is
        # what makes them archive-eligible at all; without it they would consume the
        # retained-record bound forever.
        await self.store.backfill_job_archive_anchors()
        archived: list[str] = []
        seconds = max(0.0, self.config.retrieved_retention_seconds)
        sessions, next_cursor = await self.store.conversations_with_eligible_jobs(
            older_than_seconds=seconds, cursor=self.retention_cursor,
            limit=self.config.cleanup_batch_size,
        )
        # Wrap around at the end of the list. Keeping the final cursor forever would make
        # every later conversation invisible to retention.
        self.retention_cursor = (next_cursor if len(sessions) >= self.config.cleanup_batch_size
                                else None)
        for conversation_id in sessions:
            outcome = await self.store.archive_eligible_jobs(
                conversation_id, older_than_seconds=seconds,
                batch_size=self.config.cleanup_batch_size,
            )
            batch = outcome.get("archived") or []
            if batch:
                archived.extend(batch)
                await self.events.emit(conversation_id, "jobs_archived", {"archived": batch})
        purged = await self.store.purge_archived_jobs(
            older_than_seconds=self.config.archived_retention_seconds,
            batch_size=self.config.cleanup_batch_size,
        )
        # Attribute each purge to its own conversation: a single global count told the
        # wrong conversation that its records had been deleted.
        for conversation_id, count in (purged.get("by_conversation") or {}).items():
            await self.events.emit(conversation_id, "jobs_purged", {"purged": count})
        return {"archived": archived, "purged": purged.get("purged") or []}

    # -- outbox publication and retention ----------------------------------
    async def maintain(self, *, retention: bool = True,
                       wait_seconds: float | None = None) -> JSON | None:
        """Run one complete, ordered storage-maintenance cycle.

        Order matters and is not an optimization: `purge_archived_jobs` refuses a job
        whose completion event is still owed, so a retention pass that ran before
        publication would archive the row and then leave it unreleasable until a later
        sweep. Every caller shares one lock, so the scheduler and a foreground admission
        retry cannot each claim half of the same outbox batch.

        ``wait_seconds`` bounds how long a caller waits for that lock. ``None`` waits
        without a deadline (the scheduler), and ``0`` means "only if free". The admission
        retry uses a bounded positive wait rather than ``0``: skipping the cycle because a
        publish tick happened to hold the lock would leave the capacity refusal standing,
        making recovery depend on timing. A cycle is idempotent, so running one behind
        another is the cheap, correct outcome.
        """
        if not await self._acquire_maintenance(wait_seconds):
            return None
        try:
            result: JSON = {"published": 0}
            result["published"] = await self.publish_outbox()
            if retention:
                result["retention"] = await self.run_retention()
                # Emit the events this pass produced rather than leaving them for a
                # scheduler that may never run another tick.
                result["published"] += await self.publish_outbox()
            return result
        finally:
            self._maintenance_lock.release()

    async def _acquire_maintenance(self, wait_seconds: float | None) -> bool:
        """Take the maintenance lock, honoring the caller's bounded wait."""
        if wait_seconds is None:
            await self._maintenance_lock.acquire()
            return True
        if wait_seconds <= 0:
            if self._maintenance_lock.locked():
                return False
            await self._maintenance_lock.acquire()
            return True
        try:
            await asyncio.wait_for(self._maintenance_lock.acquire(), wait_seconds)
            return True
        except TimeoutError:
            logger.warning("maintenance_lock_timeout",
                           extra={"operation": "storage_maintenance",
                                  "error_type": "LockTimeout"})
            return False

    async def publish_outbox(self, *, batches: int = 10,
                             conversation_id: str | None = None,
                             raise_on_error: bool = False) -> int:
        """Publish claimable events, up to ``batches`` pages.

        Retention and admission are driven by the same cycle; stopping after a single
        batch left later rows unpublished and blocked the purge behind them. The page cap
        keeps one cycle bounded when a large backlog exists; whatever remains is picked up
        by the next tick, and stopping at the cap is reported rather than silent.

        ``conversation_id`` narrows publication to one authorized conversation so a host
        can flush a terminal trace without draining unrelated work. Whether a row is
        claimable, its claim lease, and its atomic commit are unchanged: concurrent
        publishers still use durable claim-generation fencing.

        By default a failed row is retried durably and publication continues (the
        scheduler's hygiene cycle must not abort on one bad row). ``raise_on_error`` makes
        the failure observable to a caller that must report an incomplete flush; the row
        is still durably retried first, so it is never lost.
        """
        published = 0
        for page in range(batches):
            rows = await self.store.claim_outbox(
                self.owner, limit=self.config.cleanup_batch_size,
                conversation_id=conversation_id)
            if not rows:
                return published
            for row in rows:
                try:
                    event = await self.store.publish_outbox_event(row)
                    if event:
                        await self.events.notify(event)
                        published += 1
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # Retry is durable; the reason is metadata-only and observable.
                    logger.warning("outbox_publish_failed",
                                   extra=safe_error_metadata(exc, operation="outbox_publish"))
                    await self.store.retry_outbox(row, type(exc).__name__)
                    if raise_on_error:
                        raise
            if page == batches - 1 and batches > 1:
                logger.warning("outbox_backlog_remaining",
                               extra={"operation": "outbox_publish",
                                      "error_type": "PageLimitReached"})
        return published

    # -- shutdown ----------------------------------------------------------
    async def close(self) -> None:
        try:
            await self._drain_close()
        finally:
            self.abandon_local()

    def abandon_local(self) -> None:
        self._stop.set()
        for item in list(self._running.values()):
            self._request_stop(item)
            if item.heartbeat:
                item.heartbeat.cancel()
            if item.task:
                item.task.cancel()
                item.task.add_done_callback(_consume_task)
            item.outcome = item.outcome or ToolResult("Execution abandoned; outcome unknown.", True)
            item.done.set()
        self._running.clear()
        self._progress_at.clear()
        self._progress_pending.clear()
        self._progress_buckets.clear()

    async def _drain_close(self) -> None:
        self._stop.set()
        running = list(self._running.values())
        deadline = time.monotonic() + max(0.0, self.config.shutdown_grace_seconds) + 0.15
        for item in running:
            if item.controller:
                item.controller.request_cancel()
            try:
                await bounded(self._forward_cancel(item.job_id, item.generation, item),
                              max(0, (deadline - time.monotonic()) / 3))
            except TimeoutError:
                pass
        if running:
            await asyncio.wait([item.task for item in running if item.task],
                               timeout=max(0, min(self.config.shutdown_grace_seconds / 2,
                                                  (deadline - time.monotonic()) / 3)))
        for item in running:
            if item.done.is_set():
                continue
            if item.heartbeat:
                item.heartbeat.cancel()
            if item.task:
                item.task.cancel()
                item.task.add_done_callback(_consume_task)
            try:
                await bounded(self._settle(item.job_id, item.generation,
                    ExecutionOutcome("Shutdown interrupted execution; outcome unknown.",
                                     True, "uncertain", False, "Shutdown")),
                              max(0, deadline - time.monotonic()))
            except Exception:
                logger.warning("close_settlement_pending", extra={"job_id": item.job_id})
            item.outcome = item.outcome or ToolResult("Execution interrupted; outcome unknown.", True)
            item.done.set()
            self._running.pop(item.job_id, None)
            self._progress_buckets.pop(item.job_id, None)
            self._progress_at.pop(item.job_id, None)
            self._progress_pending.pop(item.job_id, None)


def _consume_task(task: asyncio.Future) -> None:
    if not task.cancelled():
        task.exception()



def job_delivery_key(job_id: str, revision: int, kind: str, start: int, end: int) -> str:
    """Stable deduplication key for automatic materialization during recovery."""
    raw = f"{job_id}:{revision}:{kind}:{start}:{end}"
    return hashlib.sha256(raw.encode()).hexdigest()[:64]


def page_result(content: str, *, offset: int, max_chars: int) -> tuple[str, int | None]:
    """Slice a result into a bounded page; returns text and the next offset."""
    if offset < 0:
        offset = 0
    end = min(len(content), offset + max_chars)
    text = content[offset:end]
    return text, (end if end < len(content) else None)


async def _wait_event(event: asyncio.Event, timeout: float) -> bool:  # noqa: ASYNC109 -- bounded public wait API
    """Wait for an event, treating a zero timeout as an immediate non-blocking check."""
    if timeout <= 0:
        return event.is_set()
    try:
        await asyncio.wait_for(event.wait(), timeout=timeout)
        return True
    except TimeoutError:
        return False


def _job_outcome(job: JSON) -> ToolResult:
    """What a local waiter should see: a pending job has no result yet."""
    if job.get("state") == "pending":
        return ToolResult("Execution is pending external completion.")
    return result_from_job(job)


def result_from_job(job: JSON) -> ToolResult:
    """The tool reply for a job whose outcome is already settled."""
    content = job.get("result")
    if job.get("state") == "uncertain" or content is None:
        if job["state"] == "uncertain":
            return ToolResult(
                f"Execution {job['id']} has an uncertain outcome "
                f"({job.get('error_type') or 'unknown'}); it must be reconciled before retrying.",
                True,
            )
        return ToolResult(f"Execution {job['id']} ended in state {job['state']}.", True)
    return ToolResult(str(content), bool(job.get("is_error")))


def job_elapsed_seconds(job: JSON) -> float:
    """Time since dispatch, using timestamps from the database clock."""
    started = job["started_at"]
    if started is None:
        return 0.0
    finished = job["finished_at"]
    end = finished if finished is not None else job["db_now"]
    return round(max(0.0, float(end) - float(started)), 2)


def host_job_summary(job: JSON, *, preview_chars: int | None = None) -> JSON:
    """The job view of the host APIs: the model's view, named by the job's UUID, with
    the short ``code`` the model uses for it."""
    return {**job_summary(job, preview_chars=preview_chars), "job_id": job["id"], "code": job["code"]}


def job_summary(job: JSON, *, preview_chars: int | None = None) -> JSON:
    """Model-facing job view. Never includes the full payload."""
    summary: JSON = {
        "job_id": job["code"],
        "tool": job["tool_name"],
        "state": job["state"],
        "execution_mode": job["requested_mode"],
        "is_error": bool(job["is_error"]),
        "result_bytes": int(job["result_bytes"] or 0),
        "created_at": job["created_at"],
        "started_at": job["started_at"],
        "finished_at": job["finished_at"],
        "elapsed_seconds": job_elapsed_seconds(job),
        "retrieved": job["retrieved_at"] is not None,
        "archived": job["archived_at"] is not None,
        "progress": job.get("progress") or None,
        "cancel_requested": job["cancel_requested_at"] is not None,
        "cancel_confirmed": job["cancel_confirmed_at"] is not None,
        "side_effects_certain": bool(job["side_effects_certain"]),
    }
    if job.get("skill_name"):
        summary["skill"] = job["skill_name"]
    if job.get("error_type"):
        summary["error_type"] = job["error_type"]
    if job.get("result_truncated"):
        summary["result_truncated"] = True
    if preview_chars and job.get("result"):
        text = str(job["result"])
        summary["result_preview"] = text[:preview_chars]
        summary["result_has_more"] = len(text) > preview_chars
    return summary


# -- cursors ---------------------------------------------------------------- #
# Two different orderings need two different cursors, and a float formatted to six
# decimal places does not round-trip: rounding up skipped rows that shared a
# timestamp and rounding down repeated them. `repr` preserves the exact value.
_JOB_CURSOR = "j:"
_OFFSET_CURSOR = "o:"


def encode_cursor(cursor: tuple[float, str] | JSON | None) -> str | None:
    if not cursor:
        return None
    if isinstance(cursor, tuple):
        created, identifier = cursor
    else:
        created, identifier = cursor["created_at"], cursor["id"]
    value = float(created)
    if not math.isfinite(value):
        return None
    return f"{_JOB_CURSOR}{value!r}|{identifier}"


def decode_cursor(value: str | None) -> tuple[float, str] | None:
    """Parse a job cursor, returning ``None`` for anything malformed."""
    if not value or not isinstance(value, str) or not value.startswith(_JOB_CURSOR):
        return None
    created, _, identifier = value[len(_JOB_CURSOR):].partition("|")
    try:
        stamp = float(created)
    except ValueError:
        return None
    if not math.isfinite(stamp) or not identifier:
        return None
    return stamp, identifier


def encode_offset_cursor(offset: int, *, job_id: str | None = None, revision: int | None = None) -> str:
    if job_id is not None:
        return f"{_OFFSET_CURSOR}{job_id}:{revision}:{int(offset)}"
    return f"{_OFFSET_CURSOR}{int(offset)}"


def decode_offset_cursor(value: str | None, *, job_id: str | None = None, revision: int | None = None) -> int:
    """Parse a result-offset cursor; a malformed value is offset zero, never an error."""
    if not value or not isinstance(value, str) or not value.startswith(_OFFSET_CURSOR):
        return 0
    raw = value[len(_OFFSET_CURSOR):]
    if job_id is not None:
        prefix = f"{job_id}:{revision}:"
        if not raw.startswith(prefix):
            return 0
        raw = raw[len(prefix):]
    try:
        offset = int(raw)
    except ValueError:
        return 0
    return offset if offset >= 0 else 0


def dump(value: Any) -> str:
    return json_text(value)
