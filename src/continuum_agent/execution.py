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
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import uuid4

from .config import AgentConfig, AsyncToolConfig
from .events import EventBus
from .store import Store
from .types import (
    JSON, AsyncJobController, ExecutionAdapter, JobCancelled, Lease, TERMINAL_JOB_STATES,
    ToolResult, json_text,
)

logger = logging.getLogger("continuum_agent")

Handler = Callable[[JSON, AsyncJobController | None], Awaitable[ToolResult | str | JSON]]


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


@dataclass(frozen=True, slots=True)
class DispatchOutcome:
    """Either a real result (foreground) or a job envelope (handoff/background)."""

    result: ToolResult | None = None
    envelope: JSON | None = None
    job_id: str | None = None

    @property
    def is_envelope(self) -> bool:
        return self.envelope is not None


@dataclass
class _Running:
    """Strong reference to a live execution task plus its controller."""

    job_id: str
    task: asyncio.Task[None] = field(default=None)  # type: ignore[assignment]
    controller: AsyncJobController | None = None
    done: asyncio.Event = field(default_factory=asyncio.Event)
    outcome: ToolResult | None = None


class ExecutionSupervisor:
    def __init__(
        self,
        store: Store,
        events: EventBus,
        config: AsyncToolConfig,
        agent: AgentConfig,
    ) -> None:
        self.store = store
        self.events = events
        self.config = config
        self.agent = agent
        self.owner = str(uuid4())
        self._running: dict[str, _Running] = {}
        self._progress_buckets: dict[str, int] = {}
        self._stop = asyncio.Event()

    # -- capacity ---------------------------------------------------------
    @property
    def enabled(self) -> bool:
        return self.config.enabled

    async def admission_error(self, conversation_id: str,
                              timeout: float | None = None) -> str | None:
        """Return a capacity refusal message, or ``None`` when admission is allowed."""
        counts = await self.store.running_job_counts(conversation_id)
        if counts["running"] >= self.config.max_running_jobs:
            return (
                f"Capacity: {counts['running']} executions are already running "
                f"(limit {self.config.max_running_jobs}). Retry after a job finishes."
            )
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
        # Retained storage is bounded. Reaching the bound must never silently discard an
        # unread outcome, so new work is refused instead and the reason is explicit.
        retained = await self.store.retained_job_count(conversation_id)
        if retained >= self.config.max_retained_jobs_per_conversation:
            return (
                f"Capacity: {retained} job records are retained for this conversation "
                f"(limit {self.config.max_retained_jobs_per_conversation}). Read and clean "
                "up finished jobs before starting more work."
            )
        if timeout is not None and timeout <= 0:
            return "Execution deadline must be positive"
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
        if refusal:
            # A capacity refusal is decided before any side effect.
            return DispatchOutcome(result=ToolResult(refusal, True))

        explicit_background = mode == "background"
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
            background_visible=explicit_background,
            deadline_seconds=target.timeout_seconds or self.config.execution_timeout_seconds,
        )
        if job["state"] in {"completed", "failed", "cancelled", "uncertain"}:
            # A recovered tool journal entry can point at an already-resolved job.
            return DispatchOutcome(result=self._result_from_job(job), job_id=job["id"])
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

        claimed = await self.store.claim_job(job["id"], self.owner, self._lease_ttl())
        if claimed is None:
            current = await self.store.get_job(conversation_id, job["id"]) or job
            if current["state"] in {"completed", "failed", "cancelled", "uncertain"}:
                return DispatchOutcome(result=self._result_from_job(current), job_id=job["id"])
            # Another supervisor owns it. Treat it like a handoff rather than failing.
            return DispatchOutcome(
                envelope=self.envelope(current, reason="already_running"), job_id=job["id"]
            )

        running = _Running(job_id=job["id"])
        running.controller = AsyncJobController(
            claimed["id"], execution_key, int(claimed["attempts"]),
            deadline=claimed["deadline_at"],
            reporter=self._progress_reporter(claimed["id"], conversation_id),
        )
        running.task = asyncio.create_task(
            self._supervise(claimed, arguments, target, running), name=f"job-{job['id'][:8]}"
        )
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

        finished = await self._wait_foreground(running)
        if finished:
            return DispatchOutcome(result=running.outcome, job_id=job["id"])
        # Threshold reached: hand off in the same transaction that made the job visible.
        handed = await self.store.promote_to_background(
            job["id"], self.owner, reason="foreground_wait_exceeded"
        )
        current = handed or await self.store.get_job(conversation_id, job["id"]) or claimed
        if current.get("state") in TERMINAL_JOB_STATES:
            # The task settled between the threshold expiring and the promotion. Reporting
            # a handoff here would tell the model to go and collect work that is already
            # in hand, and its `job_handoff` event would contradict the stored state.
            await asyncio.wait_for(running.done.wait(), timeout=1.0)
            return DispatchOutcome(result=running.outcome, job_id=job["id"])
        await self.events.emit(
            conversation_id, "job_handoff",
            {"job_id": job["id"], "tool": target.tool_name,
             "elapsed_seconds": self._elapsed(current),
             "reason": "foreground_wait_exceeded"},
            run_id, lease=lease,
        )
        return DispatchOutcome(
            envelope=self.envelope(current, reason="foreground_wait_exceeded"),
            job_id=job["id"],
        )

    async def _wait_foreground(self, running: _Running) -> bool:
        """Wait up to the threshold without cancelling the work."""
        threshold = self.config.foreground_yield_after_seconds
        try:
            await asyncio.wait_for(running.done.wait(), timeout=threshold)
            return True
        except asyncio.TimeoutError:
            return False

    async def _supervise(self, job: JSON, arguments: JSON, target: ExecutionTarget,
                         running: _Running) -> None:
        job_id = job["id"]
        conversation_id = job["conversation_id"]
        began = time.monotonic()
        deadline = float(job["deadline_at"] or 0) or None
        timeout = (deadline - began) if deadline else self.config.execution_timeout_seconds
        outcome: ToolResult
        try:
            async with asyncio.timeout(max(0.1, timeout)):
                outcome = await self._invoke(target, arguments, running.controller, job)
        except asyncio.CancelledError:
            # Local cancellation of the SDK: the external effect may continue.
            await self._settle_cancel(job_id, certain=False)
            raise
        except TimeoutError:
            await self._settle_uncertain(job_id, "ExecutionTimeout")
            outcome = ToolResult("Execution exceeded its deadline; the outcome is uncertain.", True)
        except JobCancelled:
            await self._settle_cancel(job_id, certain=True)
            outcome = ToolResult("Execution was cancelled.", True)
        except Exception as exc:
            await self.stream_failure(conversation_id, job_id, exc)
            outcome = ToolResult(f"Execution failed: {type(exc).__name__}", True)
        else:
            await self._settle_success(job_id, conversation_id, outcome)
        running.outcome = outcome
        running.done.set()
        self._running.pop(job_id, None)

    async def _invoke(self, target: ExecutionTarget, arguments: JSON,
                      controller: AsyncJobController, job: JSON) -> ToolResult:
        if target.adapter is not None:
            return await self._invoke_adapter(target.adapter, arguments, controller)
        handler = target.handler
        if handler is None:
            return ToolResult("No handler is configured for this execution.", True)
        if inspect.iscoroutinefunction(handler):
            value = await handler(arguments, controller)
        else:
            # Blocking work must not occupy the event loop: the threshold, heartbeats
            # and lease renewal all depend on the loop staying responsive.
            value = await asyncio.to_thread(handler, arguments, controller)
        return ToolResult.from_value(value)

    async def _invoke_adapter(self, adapter: ExecutionAdapter, arguments: JSON,
                              controller: AsyncJobController) -> ToolResult:
        operation = await adapter.start(arguments, controller)
        poll = max(0.05, min(1.0, self.config.scheduler_poll_seconds))
        while True:
            controller.raise_if_cancelled()
            status = await adapter.status(operation)
            if status.state in {"completed", "failed", "cancelled"}:
                return ToolResult(status.content or "", status.is_error or status.state != "completed")
            if status.state == "uncertain":
                return ToolResult(status.content or "External outcome uncertain.", True)
            await asyncio.sleep(poll)

    # -- terminal writes ---------------------------------------------------
    async def _settle_success(self, job_id: str, conversation_id: str,
                              outcome: ToolResult) -> None:
        job = await self.store.complete_job(
            job_id, self.owner, result=outcome.content, is_error=outcome.is_error,
        )
        if job is None:
            logger.debug("job_completion_ignored", extra={"job_id": job_id})
            return
        await self._check_result_size(job)
        await self.events.emit(
            conversation_id, "job_completed",
            {"job_id": job_id, "state": job["state"], "is_error": job["is_error"],
             "result_bytes": job["result_bytes"]},
            job["run_id"],
        )

    async def _check_result_size(self, job: JSON) -> None:
        if job["result_bytes"] > self.config.max_result_bytes:
            # Bound storage: the transcript keeps the original tool reply, and the
            # operational record refuses to retain an oversized copy.
            await self.store.trim_job_result(
                job["id"], self.config.max_result_bytes,
                marker="\n[Result larger than the operational limit; see the transcript.]",
            )

    async def _settle_cancel(self, job_id: str, *, certain: bool) -> None:
        await self.store.confirm_job_cancelled(job_id, self.owner, certain=certain)

    async def _settle_uncertain(self, job_id: str, error_type: str) -> None:
        await self.store.mark_job_uncertain(job_id, self.owner, error_type)

    async def stream_failure(self, conversation_id: str, job_id: str, exc: BaseException) -> None:
        await self.store.fail_job(
            job_id, self.owner, error_type=type(exc).__name__,
            side_effects_certain=not isinstance(exc, (TimeoutError, OSError)),
        )

    # -- helpers -----------------------------------------------------------
    def _lease_ttl(self) -> float:
        # Two heartbeats of slack so a stalled loop does not lose ownership instantly.
        return max(self.config.heartbeat_seconds * 3, 15.0)

    def _progress_reporter(self, job_id: str, conversation_id: str | None = None):
        async def report(message: str | None, fraction: float | None) -> None:
            revision = await self.store.report_job_progress(
                job_id, self.owner, message=message, fraction=fraction,
                max_bytes=self.config.max_progress_bytes,
            )
            # Progress events are throttled to whole 10% steps: a chatty handler must not
            # turn observability into a write-amplification problem.
            if conversation_id and revision > 0:
                bucket = int((fraction or 0) * 10)
                previous = self._progress_buckets.get(job_id, -1)
                if bucket > previous or message in {None, "done"}:
                    self._progress_buckets[job_id] = bucket
                    await self.events.emit(
                        conversation_id, "job_progress",
                        {"job_id": job_id, "fraction": fraction, "message": (message or "")[:120],
                         "revision": revision},
                    )
        return report

    def envelope(self, job: JSON, *, reason: str | None = None) -> JSON:
        """The only tool reply for an explicit background or handed-off call."""
        payload: JSON = {
            "job_id": job["id"],
            "state": job["state"],
            "execution_mode": job["requested_mode"],
            "background_reason": reason or job.get("background_reason") or "requested",
            "elapsed_seconds": self._elapsed(job),
            "progress": job.get("progress") or None,
            "message": (
                "Execution continues in the background. Continue independent work or read "
                "the result with get_background_job / wait_for_background_job."
            ),
        }
        if job["state"] == "queued":
            payload["message"] = "Execution is queued; it has not started yet."
        return payload

    @staticmethod
    def _elapsed(job: JSON) -> float:
        started = job.get("started_at")
        finished = job.get("finished_at")
        if not started:
            return 0.0
        end = finished or time.time()
        return round(max(0.0, float(end) - float(started)), 2)

    @staticmethod
    def _result_from_job(job: JSON) -> ToolResult:
        content = job.get("result")
        if content is None:
            if job["state"] == "uncertain":
                return ToolResult(
                    f"Execution {job['id']} has an uncertain outcome "
                    f"({job.get('error_type') or 'unknown'}); it must be reconciled before retrying.",
                    True,
                )
            return ToolResult(f"Execution {job['id']} ended in state {job['state']}.", True)
        return ToolResult(str(content), bool(job.get("is_error")))

    # -- wait / observe ----------------------------------------------------
    async def wait_for_job(self, conversation_id: str, job_id: str,
                           timeout: float) -> JSON | None:
        """Block until the job is terminal or the timeout expires. Never cancels work."""
        running = self._running.get(job_id)
        if running is not None:
            try:
                await asyncio.wait_for(running.done.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            return await self.store.get_job(conversation_id, job_id)
        deadline = time.monotonic() + timeout
        poll = max(0.05, min(1.0, self.config.scheduler_poll_seconds))
        while True:
            job = await self.store.get_job(conversation_id, job_id)
            if job is None:
                return None
            if job["state"] in {"completed", "failed", "cancelled", "uncertain"}:
                return job
            if time.monotonic() >= deadline:
                return job
            await asyncio.sleep(poll)

    async def cancel_job(self, conversation_id: str, job_id: str, reason: str | None) -> JSON | None:
        job = await self.store.get_job(conversation_id, job_id)
        if job is None:
            return None
        requested = await self.store.request_job_cancel(job_id, reason)
        running = self._running.get(job_id)
        if running is not None and running.controller is not None:
            # Cooperative local cancellation; a terminable adapter is asked first.
            running.controller.request_cancel()
        await self.events.emit(
            conversation_id,
            "job_cancelled" if requested["state"] == "cancelled" else "job_cancel_requested",
            {"job_id": job_id, "state": requested["state"],
             "confirmed": bool(requested["cancel_confirmed_at"]),
             "reason": (reason or "")[:120]},
            requested["run_id"],
        )
        return requested

    def local_jobs(self) -> list[str]:
        return sorted(self._running)

    # -- recovery and retention -------------------------------------------
    async def reconcile_expired(self) -> JSON:
        """Resolve work whose owner disappeared.

        A job that was never dispatched can be picked up again. A job that had already
        started may have produced side effects, so its outcome becomes `uncertain` and
        waits for the host; it is never silently re-run.
        """
        expired = await self.store.expired_jobs(limit=self.config.cleanup_batch_size)
        recovered: list[str] = []
        uncertain: list[str] = []
        for job in expired:
            if job["id"] in self._running:
                continue
            if job["started_at"] is None and job["attempts"] == 0:
                claimed = await self.store.claim_next_queued(
                    self.owner, self._lease_ttl(), conversation_id=job["conversation_id"]
                )
                if claimed is not None and claimed["id"] == job["id"]:
                    recovered.append(job["id"])
                    continue
            await self.store.mark_job_uncertain(job["id"], None, "OwnerLost")
            uncertain.append(job["id"])
        if uncertain:
            # Durable, not just a log line: `manage jobs reconcile` and the report both
            # need this to be observable after the fact.
            conversations = {job["conversation_id"] for job in expired
                             if job["id"] in uncertain}
            for conversation_id in conversations:
                await self.events.emit(
                    conversation_id, "jobs_reconciled",
                    {"uncertain": [i for i in uncertain
                                   if any(j["id"] == i and j["conversation_id"] == conversation_id
                                          for j in expired)],
                     "recovered": recovered},
                )
        return {"recovered": recovered, "uncertain": uncertain}

    async def run_retention(self) -> JSON:
        """Periodic maintenance: archive eligible jobs, then purge expired archives.

        Neither step deletes transcript history. Cleanup only removes operational
        records whose result the model has already read.
        """
        archived: list[str] = []
        seconds = max(0.0, self.config.retrieved_retention_seconds)
        touched: dict[str, list[str]] = {}
        for conversation_id in await self.store.conversations_with_terminal_jobs(
            limit=self.config.cleanup_batch_size
        ):
            outcome = await self.store.archive_eligible_jobs(
                conversation_id, older_than_seconds=seconds,
                batch_size=self.config.cleanup_batch_size,
            )
            batch = outcome.get("archived") or []
            if batch:
                touched[conversation_id] = batch
                archived.extend(batch)
                await self.events.emit(
                    conversation_id, "jobs_archived", {"archived": batch},
                )
        purged = await self.store.purge_archived_jobs(
            older_than_seconds=self.config.archived_retention_seconds,
            batch_size=self.config.cleanup_batch_size,
        )
        if purged.get("count"):
            for conversation_id in touched or {"_global"}:
                if conversation_id == "_global":
                    break
                await self.events.emit(
                    conversation_id, "jobs_purged", {"purged": purged.get("count", 0)},
                )
        return {"archived": archived, "purged": purged.get("purged") or []}

    # -- shutdown ----------------------------------------------------------
    async def close(self) -> None:
        """Bounded shutdown: request cancellation, then confirm or mark uncertain."""
        self._stop.set()
        running = list(self._running.values())
        for item in running:
            if item.controller is not None:
                item.controller.request_cancel()
        if not running:
            return
        try:
            async with asyncio.timeout(self.config.shutdown_grace_seconds or 0.1):
                await asyncio.gather(*(item.done.wait() for item in running),
                                     return_exceptions=True)
        except (asyncio.TimeoutError, TimeoutError):
            for item in running:
                item.task.cancel()
            await asyncio.gather(*(item.task for item in running), return_exceptions=True)
        self._running.clear()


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


def job_summary(job: JSON, *, preview_chars: int | None = None) -> JSON:
    """Model-facing job view. Never includes the full payload."""
    summary: JSON = {
        "job_id": job["id"],
        "tool": job["tool_name"],
        "state": job["state"],
        "execution_mode": job["requested_mode"],
        "is_error": bool(job["is_error"]),
        "result_bytes": int(job["result_bytes"] or 0),
        "created_at": job["created_at"],
        "started_at": job["started_at"],
        "finished_at": job["finished_at"],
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
    if preview_chars and job.get("result"):
        text = str(job["result"])
        summary["result_preview"] = text[:preview_chars]
        summary["result_truncated"] = len(text) > preview_chars
    return summary


def encode_cursor(job: JSON | None) -> str | None:
    if not job:
        return None
    return f"{float(job['created_at']):.6f}|{job['id']}"


def decode_cursor(value: str | None) -> tuple[float, str] | None:
    if not value:
        return None
    created, _, identifier = value.partition("|")
    try:
        return float(created), identifier
    except ValueError:
        return None


def dump(value: Any) -> str:
    return json_text(value)
