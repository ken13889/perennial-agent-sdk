"""The run state machine and the public receipt/overview types of the orchestration API.

Three states live at three different levels and are never conflated:

* **Conversation** state (``conversations.status``) mirrors the active run for display.
* **Run** state (``runs.status``) is the machine below and is the authority.
* **Tool execution** state (``tool_executions.status``) is per call:
  ``prepared -> running -> completed``, with ``waiting`` (an external executor accepted the
  job), ``background`` (handed off) and ``uncertain`` (the effect may have happened).

``waiting_tool``, ``waiting_authorization``, ``needs_recovery`` and ``suspended`` mean four
different things. A run is ``waiting_tool`` when an executor *accepted* work and the SDK
is simply waiting for its result — that is ordinary, not uncertain. It is
``waiting_authorization`` when a policy decision deliberately blocks a call before any
side effect. It is ``needs_recovery`` only when an effect *might* already have happened
and nobody knows its outcome. It is ``suspended`` only because someone asked.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from .errors import RunStateError
from .types import JSON, Event, PendingToolRecord

RUN_STATES = (
    "queued", "running", "waiting_tool", "waiting_authorization", "suspended", "paused",
    "needs_recovery", "failed", "interrupted", "completed", "cancelled",
)
TERMINAL_RUN_STATES = frozenset({"completed", "cancelled"})
_NON_TERMINAL = frozenset(RUN_STATES) - TERMINAL_RUN_STATES

# ``paused`` is an SDK-initiated pause with a reason (step limit, context configuration,
# awaiting background jobs); ``interrupted`` is a host task that was cancelled mid-run.
# Both are resumable. ``completed`` and ``cancelled`` are the only terminal states.
RUN_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"running", "suspended", "cancelled", "failed", "needs_recovery"}),
    "running": frozenset({"waiting_tool", "waiting_authorization", "suspended", "paused",
                          "needs_recovery", "failed", "interrupted", "completed",
                          "cancelled", "queued"}),
    "waiting_tool": frozenset({"queued", "running", "suspended", "needs_recovery",
                               "cancelled"}),
    "waiting_authorization": frozenset({"queued", "running", "suspended", "cancelled"}),
    "suspended": frozenset({"running", "queued", "cancelled", "needs_recovery"}),
    "paused": frozenset({"running", "suspended", "cancelled"}),
    "needs_recovery": frozenset({"running", "suspended", "cancelled"}),
    "failed": frozenset({"running", "suspended", "cancelled"}),
    "interrupted": frozenset({"running", "suspended", "cancelled"}),
    "completed": frozenset(),
    "cancelled": frozenset(),
}


def check_transition(current: str, target: str) -> None:
    """Refuse a transition the state machine does not define (re-asserting is allowed)."""
    if current == target:
        return
    if target not in RUN_TRANSITIONS.get(current, frozenset()):
        raise RunStateError(f"A run cannot move from {current!r} to {target!r}", state=current)


@dataclass(frozen=True, slots=True)
class CancelReceipt:
    """Where a cancellation request stands.

    ``requested`` — durably recorded; a live runner will act at its next safe boundary.
    ``acknowledged`` — a runner saw it and is winding down.
    ``cancelled`` — terminal: no further work will be scheduled for this run.

    Cancelling never rolls back effects an executor already produced.
    """

    conversation_id: str
    run_id: str | None
    state: Literal["requested", "acknowledged", "cancelled", "no_active_run", "completed"]


@dataclass(frozen=True, slots=True)
class SuspendReceipt:
    conversation_id: str
    run_id: str | None
    state: Literal["requested", "suspended", "no_active_run", "completed", "cancelled"]


@dataclass(frozen=True, slots=True)
class ToolResultReceipt:
    """Outcome of submitting a tool result.

    ``accepted`` — stored and applied to the job; ``run_state`` says whether the run is
    now ``queued`` (resumable). ``duplicate`` — the identical result was already
    recorded. ``late_ignored`` — the run was cancelled or the wait expired; the result is
    kept for audit and never applied.
    """

    conversation_id: str
    execution_key: str
    run_id: str
    status: Literal["accepted", "duplicate", "late_ignored"]
    run_state: str | None
    detail: str | None = None


@dataclass(frozen=True, slots=True)
class AuthorizationReceipt:
    conversation_id: str
    authorization_request_id: str
    status: Literal["applied", "duplicate", "late_ignored"]
    decision: str | None
    run_state: str | None


@dataclass(frozen=True, slots=True)
class PendingAuthorization:
    authorization_request_id: str
    execution_key: str
    conversation_id: str
    run_id: str
    tool_name: str
    reason: str | None
    metadata: JSON
    requested_at: float


@dataclass(frozen=True, slots=True)
class PendingWork:
    """Everything an external scheduler needs to decide what to do with a conversation."""

    conversation_id: str
    run_id: str | None
    run_state: str | None
    runnable: bool
    reason: str
    runner_live: bool
    waiting_tools: tuple[PendingToolRecord, ...] = ()
    pending_authorizations: tuple[PendingAuthorization, ...] = ()
    uncertain_executions: tuple[str, ...] = ()
    pending_signals: int = 0
    suspend_requested: bool = False
    cancel_requested: bool = False

    @property
    def has_pending_work(self) -> bool:
        return (self.runnable or bool(self.waiting_tools)
                or bool(self.pending_authorizations) or self.pending_signals > 0
                or bool(self.uncertain_executions))


@dataclass(frozen=True, slots=True)
class RunnableConversation:
    """A conversation that a worker can pick up now (``run()`` or ``resume()``)."""

    conversation_id: str
    run_id: str | None
    reason: Literal["queued", "runner_lost", "interrupted", "cancel_pending",
                    "signals_pending"]
    partition: str | None = None
    agent_id: str | None = None


@dataclass(frozen=True, slots=True)
class EventPage:
    """A page of the per-conversation event log. Resume from ``next_cursor``."""

    conversation_id: str
    events: list[Event] = field(default_factory=list)
    next_cursor: int = 0

    def envelopes(self) -> list[JSON]:
        return [event.envelope() for event in self.events]


@dataclass(frozen=True, slots=True)
class EventPublicationStatus:
    """A point-in-time view of durable event publication for one conversation.

    Job settlement writes a durable outbox row; the scheduler publishes it into the
    committed event log later. That is ordinary eventual publication, not lost data.
    This result says where a caller's terminal trace stands *now* — future producers
    may append more outbox intents after the observation.

    ``drained`` is exactly ``pending_count == 0`` at the final durable observation. It
    covers durable publication only: listener callbacks and downstream exporters are a
    separate, at-least-once concern and are not implied by ``drained``.

    ``event_cursor`` is the number of committed events for the conversation (equal to the
    next per-conversation event id, because the log is gap-free), not a global cursor.

    ``confirmed`` is ``False`` when the bounded operation ended before a final consistent
    observation completed. In that case the counts and cursor describe the last confirmed
    observation (or are ``-1`` when none was taken) and must not be read as current.
    """

    conversation_id: str
    published_count: int
    pending_count: int
    delayed_count: int
    drained: bool
    event_cursor: int
    reason: Literal["drained", "pending", "deadline", "batch_limit", "publication_error"]
    confirmed: bool = True


@dataclass(frozen=True, slots=True)
class QueuedRequestReceipt:
    conversation_id: str
    request_id: str
    position: int | None
    status: str
    run_id: str | None = None


@dataclass(frozen=True, slots=True)
class QueuedRequestPage:
    requests: list[JSON]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class QueueCancellationReceipt:
    conversation_id: str
    request_id: str
    status: str
    run_id: str | None = None


@dataclass(frozen=True, slots=True)
class GlobalEventPage:
    events: list[Event]
    next_cursor: str | None
    coverage: Literal["complete"] = "complete"
    blocked_event_age_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class PendingToolPage:
    records: list[PendingToolRecord]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class RunWork:
    """A run that a worker can execute (or an idle signal that needs a run)."""

    conversation_id: str
    partition: str | None
    agent_id: str | None
    run_id: str | None
    reason: str
    source: Literal["run", "signal"] = "run"
    signal_seq: int | None = None
    kind: Literal["run"] = "run"
    eligible_at: float = 0.0


@dataclass(frozen=True, slots=True)
class WakeWork:
    """A due, unhandled conversation wakeup revision."""

    conversation_id: str
    partition: str | None
    agent_id: str | None
    revision: int
    eligible_run_id: str | None
    kind: Literal["wake"] = "wake"
    eligible_at: float = 0.0


@dataclass(frozen=True, slots=True)
class ToolWork:
    """A due unstarted or expired tool job."""

    conversation_id: str
    partition: str | None
    agent_id: str | None
    job_id: str
    claim_generation: int
    launch_number: int
    state_revision: int
    kind: Literal["tool"] = "tool"
    eligible_at: float = 0.0


RecoveryWorkItem = RunWork | WakeWork | ToolWork


@dataclass(frozen=True, slots=True)
class RecoveryWorkPage:
    """A deterministic page of advisory recovery work discovered by a host worker."""

    items: list[RecoveryWorkItem]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class RecoveryReceipt:
    """The result of attempting one exact recovery item."""

    item: RecoveryWorkItem
    status: Literal["handled", "stale", "busy", "deferred", "needs_attention"]
    reason: str
    retry_at: float | None = None
