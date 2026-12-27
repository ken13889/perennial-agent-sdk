from __future__ import annotations

import json
import math
import re
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

JSON = dict[str, Any]

# A record of the host, named by kind and id ("authorization:<id>"): a beat's `refers`
# relation, and a tool reply's `ToolResult.refers`.
REFER_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,31}:[A-Za-z0-9._:@/-]{1,200}$")
MAX_RESULT_REFERS = 16
# A result card: a small object a UI renders by its ``kind`` (docs/host-runs.md).
CARD_KEYS = {"kind": 32, "id": 128, "status": 32, "title": 200}
MAX_CARD_CHARS = 1024
_CARD_KIND = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

Role = Literal["user", "assistant", "tool"]


@dataclass(frozen=True, slots=True)
class Attachment:
    """Bytes supplied by the host for one user turn.

    The SDK never fetches a URL. A host that has a URL downloads it itself and passes
    the bytes here; that is the server-side request-forgery boundary.
    """

    data: bytes
    media_type: str
    name: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.data, bytes):
            raise TypeError("Attachment.data must be bytes")
        if not isinstance(self.media_type, str) or not self.media_type.strip():
            raise ValueError("Attachment.media_type must be a non-empty string")
        if self.name is not None and not isinstance(self.name, str):
            raise TypeError("Attachment.name must be a string or None")


@dataclass(frozen=True, slots=True)
class FileRef:
    """A reference to a file already uploaded by this owner.

    The file is resolved and authorized before anything is written; an unknown or
    foreign ID raises ``ValueError("Unknown file")``.
    """

    file_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.file_id, str) or not self.file_id:
            raise ValueError("FileRef.file_id must be a non-empty string")


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def check_card(card: Any) -> JSON:
    """A copy of a valid result card, or ``ValueError``."""
    if not isinstance(card, dict):
        raise ValueError("ToolResult.card must be a JSON object")
    if set(card) - CARD_KEYS.keys():
        raise ValueError("ToolResult.card holds only kind, id, status and title")
    if not isinstance(card.get("kind"), str) or not _CARD_KIND.fullmatch(card["kind"]):
        raise ValueError("ToolResult.card needs a kind like [a-z][a-z0-9_]{0,31}")
    for key, limit in CARD_KEYS.items():
        value = card.get(key)
        if value is not None and (not isinstance(value, str) or len(value) > limit):
            raise ValueError(f"ToolResult.card.{key} must be a string of at most {limit} characters")
    if len(json_text(card)) > MAX_CARD_CHARS:
        raise ValueError(f"ToolResult.card is limited to {MAX_CARD_CHARS} characters of JSON")
    return dict(card)


def retrieval_hint(message_id: int, *, history_search: bool) -> str:
    """Capability-aware pointer for a truncated context preview.

    Permanent retention and model-side retrieval are different capabilities, and the two
    must not be conflated in a prompt. With history tools available the model can be told
    to read the exact message back. Without them the row still exists — nothing is
    deleted — but the model cannot reach it, so the hint names an action the conversation
    can actually perform. Telling a model to call a tool it was never offered produces
    invented calls at best and a fabricated citation at worst.
    """
    if history_search:
        return (f"[Context preview truncated. Full result is permanent message {message_id}; "
                f"use read_history(start_id={message_id}, end_id={message_id}, offset=0).]")
    return (f"[Context preview truncated. Full result is permanent message {message_id}, "
            "retained by the host; full transcript retrieval is unavailable to this model. Use available tools "
            "or ask the host if you need the complete output.]")


@dataclass(frozen=True, slots=True)
class Message:
    conversation_id: str
    id: int
    role: Role
    content: str = ""
    reasoning: str = ""
    tool_calls: list[JSON] = field(default_factory=list)
    tool_call_id: str | None = None
    name: str | None = None
    raw: JSON = field(default_factory=dict)
    created_at: float = 0.0
    run_id: str | None = None
    finish_reason: str | None = None
    # Ordered attachment IDs for this message. Blobs live outside SQL, so an ID is a
    # stable reference that survives forking and cold storage; the bytes never enter
    # the transcript, events, hooks or logs.
    attachments: list[str] = field(default_factory=list)

    def wire(self, *, max_tool_chars: int | None = None, reasoning_field: str | None = None,
             history_search: bool = True) -> JSON:
        text = self.content
        # SDK-generated data messages (background job results, notifications) can be as
        # large as the tool output they carry, so they need the same bounded preview as
        # a tool message. Truncating only `role="tool"` let a batch of background
        # results push the rendered prompt past the input budget.
        bounded = self.role == "tool" or bool(self.raw.get("sdk_generated"))
        protected = bool(self.raw.get("stored_result_id")) or self.raw.get("sdk_generated") == "background_delivery" or self.name in {"read_tool_result", "background_jobs"}
        if text.startswith('{"type":"truncated_tool_result"'):
            protected = True
        if bounded and not protected and max_tool_chars is not None and len(text) > max_tool_chars:
            text = text[:max_tool_chars] + "\n" + retrieval_hint(self.id, history_search=history_search)
        result: JSON = {"role": self.role, "content": text}
        if self.tool_calls:
            result["tool_calls"] = self.tool_calls
        if self.tool_call_id is not None:
            result["tool_call_id"] = self.tool_call_id
        if self.role == "assistant" and reasoning_field and self.reasoning:
            result[reasoning_field] = self.reasoning
        if self.raw.get("sdk_generated") == "background_delivery":
            if self.role == "assistant":
                result["_sdk_delivery"] = {key: self.raw[key] for key in ("job_ids", "job_codes", "tools", "states")}
            else:
                result["_sdk_delivery_output"] = True
        return result


@dataclass(frozen=True, slots=True)
class Completion:
    content: str
    reasoning: str = ""
    tool_calls: list[JSON] = field(default_factory=list)
    finish_reason: str = "stop"
    usage: JSON = field(default_factory=dict)
    raw: JSON = field(default_factory=dict)
    # The label of the API key or subscription account that served it, for usage totals.
    key: str = ""


EVENT_SCHEMA_VERSION = "1.0"


@dataclass(frozen=True, slots=True)
class Event:
    """A committed, ordered fact about one conversation.

    ``id`` is the per-conversation sequence and the replay cursor; ``uid`` is the
    globally unique identity a consumer deduplicates on. An event is written in the same
    transaction as the state change it describes, so the events table is the outbox:
    an external publisher reads it by cursor and forwards it at least once.
    """

    conversation_id: str
    id: int
    kind: str
    created_at: float
    run_id: str | None = None
    data: JSON = field(default_factory=dict)
    uid: str = ""
    correlation_id: str | None = None
    causation_id: str | None = None
    actor_id: str | None = None

    def envelope(self) -> JSON:
        """The versioned, machine-readable form for an external consumer."""
        occurred = datetime.fromtimestamp(self.created_at, UTC).isoformat().replace("+00:00", "Z")
        return {
            "schema_version": EVENT_SCHEMA_VERSION,
            "event_id": self.uid,
            "sequence": self.id,
            "kind": self.kind,
            "occurred_at": occurred,
            "conversation_id": self.conversation_id,
            "run_id": self.run_id,
            "correlation_id": self.correlation_id,
            "causation_id": self.causation_id,
            "actor_id": self.actor_id,
            "payload": self.data,
        }


@dataclass(frozen=True, slots=True)
class EventSpec:
    """An event to be committed in the same transaction as a state change."""

    kind: str
    data: JSON = field(default_factory=dict)
    causation_id: str | None = None


_IDENTITY_FIELDS = ("agent_id", "agent_profile_revision", "project_id", "module_id",
                    "sandbox_id", "execution_identity")


@dataclass(frozen=True, slots=True)
class ExecutionIdentity:
    """Trusted execution context supplied by the embedding application.

    Every field is optional so the SDK stays usable on its own. Values must come from
    authenticated application configuration: they are persisted with the conversation
    and handed to the executor, and are never read from model-generated arguments.
    """

    agent_id: str | None = None
    agent_profile_revision: str | None = None
    project_id: str | None = None
    module_id: str | None = None
    sandbox_id: str | None = None
    execution_identity: str | None = None

    def __post_init__(self) -> None:
        for name in _IDENTITY_FIELDS:
            value = getattr(self, name)
            if value is None:
                continue
            if (not isinstance(value, str) or not 1 <= len(value) <= 256
                    or any(ord(ch) < 32 for ch in value)):
                raise ValueError(f"{name} must be 1..256 printable characters")

    def to_json(self) -> JSON:
        return {name: getattr(self, name) for name in _IDENTITY_FIELDS
                if getattr(self, name) is not None}

    @classmethod
    def from_json(cls, value: JSON | None) -> ExecutionIdentity | None:
        if not value:
            return None
        return cls(**{name: value.get(name) for name in _IDENTITY_FIELDS})


@dataclass(frozen=True, slots=True)
class Lease:
    resource: str
    owner: str
    fence: int
    ttl: float


@dataclass(frozen=True, slots=True)
class ToolContext:
    conversation_id: str
    run_id: str
    message_id: int
    call_id: str
    idempotency_key: str
    execution: AsyncJobController | None = None
    identity: ExecutionIdentity | None = None
    correlation_id: str | None = None
    owner_id: str | None = None

    @property
    def execution_key(self) -> str:
        """The stable key of this logical operation (same value as ``idempotency_key``)."""
        return self.idempotency_key

    @property
    def agent_id(self) -> str | None:
        return self.identity.agent_id if self.identity else None

    @property
    def agent_profile_revision(self) -> str | None:
        return self.identity.agent_profile_revision if self.identity else None

    @property
    def project_id(self) -> str | None:
        return self.identity.project_id if self.identity else None

    @property
    def module_id(self) -> str | None:
        return self.identity.module_id if self.identity else None

    @property
    def sandbox_id(self) -> str | None:
        return self.identity.sandbox_id if self.identity else None

    @property
    def execution_identity(self) -> str | None:
        return self.identity.execution_identity if self.identity else None


@dataclass(frozen=True, slots=True)
class ToolResult:
    """A tool's reply. ``usage`` is optional, executor-reported accounting data
    (for example CPU seconds); it reaches ``ToolHook.after`` and is never shown to the model.

    ``refers`` names records of the host the call made or touched (``kind:id``, such as
    ``authorization:<id>`` or ``task:<id>``, at most 16). They are kept with the reply,
    and the run's answer, when it becomes a beat, carries them as ``refers`` relations,
    so the host can show its own cards with the answer. They are never shown to the model.

    ``card`` is a small object a UI renders by its ``kind``: ``{"kind": "task", "id": ...,
    "status": ..., "title": ...}`` (only ``kind`` is required, at most 1024 characters of
    JSON). It travels with the reply and its events and is never shown to the model.
    """

    content: str
    is_error: bool = False
    usage: JSON = field(default_factory=dict)
    refers: tuple[str, ...] = ()
    card: JSON | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.content, str) or not isinstance(self.is_error, bool):
            raise TypeError("ToolResult requires string content and a boolean is_error")
        if not isinstance(self.usage, dict):
            raise TypeError("ToolResult.usage must be a JSON object")
        if isinstance(self.refers, str) or not isinstance(self.refers, (tuple, list)):
            raise TypeError("ToolResult.refers must be a sequence of kind:id strings")
        refers = tuple(dict.fromkeys(self.refers))
        if len(refers) > MAX_RESULT_REFERS or not all(
                isinstance(r, str) and REFER_PATTERN.match(r) for r in refers):
            raise ValueError(f"ToolResult.refers holds at most {MAX_RESULT_REFERS} refs like kind:id")
        object.__setattr__(self, "refers", refers)
        if self.card is not None:
            object.__setattr__(self, "card", check_card(self.card))

    @classmethod
    def from_value(cls, value: ToolResult | str | JSON) -> ToolResult:
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            return cls(value)
        if isinstance(value, dict):
            return cls(json_text(value))
        raise TypeError("Tool callbacks must return ToolResult, str, or a JSON object")


MAX_PENDING_METADATA_BYTES = 4096


@dataclass(frozen=True, slots=True)
class ToolCompleted:
    """The executor finished: ``result`` is the tool's definitive reply."""

    result: ToolResult

    def __post_init__(self) -> None:
        if not isinstance(self.result, ToolResult):
            raise TypeError("ToolCompleted.result must be a ToolResult")


@dataclass(frozen=True, slots=True)
class ToolPending:
    """The executor accepted the work; the result will be submitted later.

    ``external_job_id`` is the executor's own handle. ``executor_ref`` identifies which
    executor owns it and doubles as a capability: when set, only a completion that
    presents the same reference is accepted. ``metadata`` is persisted and echoed in
    events, so it must not carry secrets.
    """

    external_job_id: str
    deadline_seconds: float | None = None
    executor_ref: str | None = None
    metadata: JSON = field(default_factory=dict)

    def __post_init__(self) -> None:
        if (not isinstance(self.external_job_id, str)
                or not 1 <= len(self.external_job_id) <= 2048):
            raise ValueError("external_job_id must be 1..2048 characters")
        if self.executor_ref is not None and (
                not isinstance(self.executor_ref, str) or not 1 <= len(self.executor_ref) <= 256):
            raise ValueError("executor_ref must be 1..256 characters")
        if self.deadline_seconds is not None and (
                isinstance(self.deadline_seconds, bool)
                or not isinstance(self.deadline_seconds, int | float)
                or not math.isfinite(self.deadline_seconds) or self.deadline_seconds <= 0):
            raise ValueError("deadline_seconds must be a positive finite number")
        if not isinstance(self.metadata, dict):
            raise TypeError("metadata must be a JSON object")
        if len(json_text(self.metadata).encode()) > MAX_PENDING_METADATA_BYTES:
            raise ValueError(f"metadata exceeds {MAX_PENDING_METADATA_BYTES} bytes")


@dataclass(frozen=True, slots=True)
class ToolRejected:
    """The executor declined before doing anything. Certain: no side effect occurred."""

    reason: str
    code: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str) or not self.reason:
            raise ValueError("ToolRejected requires a reason")


ToolDispatchResult = ToolCompleted | ToolPending | ToolRejected


@dataclass(frozen=True, slots=True)
class ToolAttemptRef:
    """Identity of one physical backend launch passed to a recovery probe."""

    execution_key: str
    launch_number: int
    remote_operation_id: str | None


@dataclass(frozen=True, slots=True)
class PendingToolRecord:
    """Durable reference to an external operation the run is waiting on."""

    execution_key: str
    external_job_id: str
    conversation_id: str
    run_id: str
    tool_call_id: str
    tool_name: str
    dispatched_at: float
    deadline_at: float | None
    executor_ref: str | None
    metadata: JSON
    state: str
    blocking: bool = True

    def to_json(self) -> JSON:
        return {
            "execution_key": self.execution_key, "external_job_id": self.external_job_id,
            "conversation_id": self.conversation_id, "run_id": self.run_id,
            "tool_call_id": self.tool_call_id, "tool_name": self.tool_name,
            "dispatched_at": self.dispatched_at, "deadline_at": self.deadline_at,
            "executor_ref": self.executor_ref, "metadata": self.metadata,
            "state": self.state, "blocking": self.blocking,
        }


class AsyncJobController:
    """Handle a handler uses to report progress and observe cancellation.

    Deliberately narrow: it exposes no database internals and no completion
    credentials. A handler returns its value through the normal callback return
    path; it must never call ``complete()`` itself.
    """

    __slots__ = ("job_id", "idempotency_key", "attempt", "launch_number",
                 "_cancelled", "_deadline", "_reporter")

    def __init__(
        self,
        job_id: str,
        idempotency_key: str,
        attempt: int,
        deadline: float | None = None,
        reporter: Callable[[str | None, float | None], Awaitable[None]] | None = None,
        launch_number: int = 0,
    ) -> None:
        self.job_id = job_id
        self.idempotency_key = idempotency_key
        self.attempt = attempt
        self.launch_number = int(launch_number)
        self._cancelled = False
        self._deadline = deadline
        self._reporter = reporter

    @property
    def launch_key(self) -> str:
        """Stable identity of one physical launch: ``execution_key:launch_number``."""
        return f"{self.idempotency_key}:{self.launch_number}"

    @property
    def deadline(self) -> float | None:
        return self._deadline

    @property
    def cancel_requested(self) -> bool:
        return self._cancelled

    def request_cancel(self) -> None:
        """Set the local cancellation token; the handler polls ``raise_if_cancelled``."""
        self._cancelled = True

    def raise_if_cancelled(self) -> None:
        if self._cancelled:
            raise JobCancelled("Execution was cancelled")

    async def report_progress(self, *, message: str | None = None, fraction: float | None = None) -> None:
        if fraction is not None and not (0.0 <= fraction <= 1.0):
            raise ValueError("fraction must be between 0 and 1")
        if message is not None and len(message) > 500:
            message = message[:500]
        if self._reporter is None:
            return
        await self._reporter(message, fraction)


class JobCancelled(Exception):
    """Raised inside a handler when cooperative cancellation is observed."""


@dataclass(frozen=True, slots=True)
class RunResult:
    """Outcome of one ``run``/``resume`` call.

    Anything other than ``completed`` means the call returned control without a final
    answer: the run is durable and ``status`` says what it is waiting for. ``waiting_on``
    names the execution keys (``waiting_tool``) or authorization request IDs
    (``waiting_authorization``) that must be resolved before the run can continue.
    """

    conversation_id: str
    run_id: str
    status: Literal["completed", "paused", "queued", "suspended", "waiting_tool",
                    "waiting_authorization", "cancelled"]
    content: str
    message_id: int | None
    steps: int
    reason: str | None = None
    waiting_on: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Chunk:
    id: str
    conversation_id: str
    message_id: int
    channel: str
    ordinal: int
    start_char: int
    end_char: int
    text: str

    def payload(self) -> JSON:
        return {
            "conversation_id": self.conversation_id,
            "message_id": self.message_id,
            "channel": self.channel,
            "ordinal": self.ordinal,
            "start_char": self.start_char,
            "end_char": self.end_char,
            "text": self.text,
            "schema_version": 1,
        }


@dataclass(frozen=True, slots=True)
class GenerationScope:
    """The conversation a model call belongs to.

    Set by the generation lifecycle for the duration of each ``ChatModel.complete`` call.
    Stateless adapters ignore it; a stateful backend (Claude Code) keys its own session
    state on ``conversation_id``. Summary calls made outside the lifecycle have no scope.
    """

    conversation_id: str
    run_id: str
    kind: Literal["agent", "summary", "tool_result_summary"]


current_generation: ContextVar[GenerationScope | None] = ContextVar(
    "perennial_current_generation", default=None)


class ChatModel(Protocol):
    async def complete(
        self,
        messages: list[JSON],
        *,
        tools: list[JSON] | None = None,
        max_output_tokens: int,
        summarizing: bool = False,
    ) -> Completion: ...


class Embedder(Protocol):
    async def embed(self, texts: list[str]) -> list[list[float]]: ...


class TokenCounter(Protocol):
    def count(self, messages: list[JSON], tools: list[JSON] | None = None) -> int: ...


ToolCallback = Callable[[JSON, ToolContext], Awaitable[ToolResult | str | JSON]]
EventCallback = Callable[[Event], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class TurnContext:
    """What a ``context_provider`` or ``tool_provider`` is asked about: one agent request."""

    conversation_id: str
    run_id: str
    owner_id: str
    identity: ExecutionIdentity | None = None


# Text the host adds after the system prompt of one agent request (current state of
# its own records, for example). Never stored; ``None`` or "" adds nothing.
TurnContextProvider = Callable[[TurnContext], Awaitable[str | None]]
ExecutionMode = Literal["foreground", "background", "detached"]
JobState = Literal[
    "queued", "running", "awaiting_external", "pending", "completed", "failed", "cancelled",
    "uncertain",
]

# Terminal states never change again; `uncertain` needs host reconciliation.
TERMINAL_JOB_STATES = frozenset({"completed", "failed", "cancelled"})


@dataclass(frozen=True, slots=True)
class RemoteOperation:
    """Identity of work the SDK does not own, returned by an ExecutionAdapter."""

    operation_id: str
    state: str = "running"
    detail: JSON = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AdapterStatus:
    state: JobState
    content: str | None = None
    is_error: bool = False
    detail: JSON = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class JobLogPage:
    """Incremental diagnostic output. Cursors must be safe to expose to the model."""

    text: str
    next_cursor: str | None = None
    stream_closed: bool = False
    truncated: bool = False


class JobLogReader(Protocol):
    """Optional asynchronous reader scoped to a job and its backend operation, if any."""

    async def __call__(
        self, operation: RemoteOperation | None, *, job_id: str, cursor: str | None,
        tail_lines: int, max_chars: int,
    ) -> JobLogPage | None: ...


class ExecutionAdapter(Protocol):
    """Application-owned backend for work that can outlive the foreground wait.

    ``cancel``, ``reconnect`` and ``read_logs`` (a JobLogReader) are optional.
    A backend that cannot be terminated
    must leave the outcome `uncertain` rather than claim a clean cancellation.

    Ownership: an adapter passed to a tool/skill specification remains caller-owned
    unless ``own_adapter=True`` explicitly transfers it. The SDK's ``close()`` then
    closes it exactly once; a shared backend is never closed implicitly.
    """

    name: str

    async def start(self, arguments: JSON, controller: AsyncJobController) -> RemoteOperation: ...

    async def status(self, operation: RemoteOperation) -> AdapterStatus: ...



class ContextAwareExecutionAdapter(Protocol):
    """Adapter explicitly requesting trusted per-call context at start."""

    name: str

    async def start(self, arguments: JSON, controller: AsyncJobController, *,
                    context: ToolContext) -> RemoteOperation: ...

    async def status(self, operation: RemoteOperation) -> AdapterStatus: ...


class CancellableExecutionAdapter(ExecutionAdapter, Protocol):
    async def cancel(self, operation: RemoteOperation) -> AdapterStatus | None: ...


class ReconnectableExecutionAdapter(ExecutionAdapter, Protocol):
    async def reconnect(self, operation: RemoteOperation) -> RemoteOperation | None: ...
