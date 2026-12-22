"""Tool and lifecycle hooks.

Two different things are called "hooks" and they are kept apart on purpose:

* **Decision hooks** can change what happens. ``ToolHook.before`` (allow / deny / defer),
  ``authorize_completion``, ``before_run`` and ``before_resume`` run *before* the
  guarded effect, are bounded by a timeout, and **fail closed**: an exception, a timeout
  or a malformed answer refuses the operation. They never run while a database
  transaction is open.
* **Observers** report something already committed: ``ToolHook.after``, ``ToolHook.on_error``
  and the remaining lifecycle hooks. ``ToolHook.boundary`` is neither: it hands the model
  notices before its next request. They are bounded, cannot alter the outcome, and a
  failure is recorded (log plus a durable ``*.hook_failed`` event where one applies)
  without undoing the committed result.

An observer is a convenience, not a delivery guarantee. If the process dies after the
commit and before the callback, the callback never runs; the durable event in the log is
the reliable record. See ``docs/tools.md`` for ordering and crash behaviour.
"""
from __future__ import annotations

import asyncio
import copy
import logging
import math
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any, Literal

from .async_utils import WaitBudgetExceeded, bounded
from .errors import LifecycleHookRejected
from .types import JSON, ExecutionIdentity, RunResult

logger = logging.getLogger("perennial_agent")

# --------------------------------------------------------------------------- #
# tool hooks
# --------------------------------------------------------------------------- #
ToolErrorCategory = Literal[
    "tool_error",             # the tool ran and reported an ordinary error
    "dispatch_failed",        # the executor declined before doing anything (no effect)
    "outcome_uncertain",      # the effect may have happened; the outcome is unknown
    "authorization_denied",   # a decision denied the call
    "authorization_failed",   # the authorization hook itself failed; the call was blocked
    "timeout",                # the execution deadline passed; the outcome is unknown
    "cancelled",              # the execution was cancelled
]


@dataclass(frozen=True, slots=True)
class ToolRequest:
    """Immutable description of one tool call, handed to every tool hook.

    ``arguments`` are the *validated* model arguments (a detached copy). Everything else
    comes from authenticated SDK/application state, never from the model.
    """

    conversation_id: str
    run_id: str
    tool_call_id: str
    tool_name: str
    arguments: JSON
    execution_key: str
    execution_mode: str
    message_id: int
    attempt: int
    correlation_id: str | None
    identity: ExecutionIdentity | None
    authorization_request_id: str
    metadata: JSON = field(default_factory=dict)
    owner_id: str | None = None
    family: str = "executor"
    kind: str = "tool"
    tags: frozenset[str] = frozenset()

    @property
    def agent_id(self) -> str | None:
        return self.identity.agent_id if self.identity else None

    @property
    def project_id(self) -> str | None:
        return self.identity.project_id if self.identity else None

    @property
    def module_id(self) -> str | None:
        return self.identity.module_id if self.identity else None

    @property
    def sandbox_id(self) -> str | None:
        return self.identity.sandbox_id if self.identity else None


@dataclass(frozen=True, slots=True)
class ToolDecision:
    """The answer of a ``before`` hook. Build it with the class methods."""

    kind: Literal["allow", "deny", "defer"]
    reason: str | None = None
    code: str | None = None
    metadata: JSON = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in {"allow", "deny", "defer"}:
            raise ValueError("ToolDecision.kind must be allow, deny, or defer")
        if self.reason is not None and len(self.reason) > 500:
            raise ValueError("reason is limited to 500 characters")

    @classmethod
    def allow(cls, *, reason: str | None = None, metadata: JSON | None = None) -> ToolDecision:
        return cls("allow", reason, None, metadata or {})

    @classmethod
    def deny(cls, reason: str, *, code: str | None = None,
             metadata: JSON | None = None) -> ToolDecision:
        return cls("deny", reason, code, metadata or {})

    @classmethod
    def defer(cls, reason: str | None = None, *, metadata: JSON | None = None) -> ToolDecision:
        return cls("defer", reason, None, metadata or {})


@dataclass(frozen=True, slots=True)
class ToolOutcome:
    """A definitive tool result that has been committed (``after``)."""

    request: ToolRequest
    is_error: bool
    result_chars: int
    result_message_id: int | None
    duration_seconds: float | None
    usage: JSON
    completed_via: Literal["immediate", "external_completion", "recovered", "host_resolution"]
    external_job_id: str | None = None


@dataclass(frozen=True, slots=True)
class ToolError:
    """A tool did not produce a clean result (``on_error``).

    ``side_effects_possible`` is the safe reading of the category: it is ``False`` only
    when the SDK knows nothing was attempted (denied, blocked, or rejected before
    dispatch).
    """

    request: ToolRequest
    category: ToolErrorCategory
    error_type: str | None
    message: str
    duration_seconds: float | None
    side_effects_possible: bool
    decision: ToolDecision | None = None


@dataclass(frozen=True, slots=True)
class CompletionRequest:
    """A caller asking to complete a pending tool (``authorize_completion``)."""

    conversation_id: str
    run_id: str
    execution_key: str
    external_job_id: str
    executor_ref: str | None
    completed_by: str | None
    is_error: bool
    owner_id: str | None = None


AuthorizeCompletion = Callable[[CompletionRequest], Awaitable[bool]]


COMPLETION_HOOK_TIMEOUT = 5.0
_HOOK_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _check_timeout(value: float) -> None:
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Hook timeout must be finite and positive")


@dataclass(frozen=True, slots=True)
class ToolMatch:
    """Which tools a hook applies to. Empty matches every tool; otherwise any field may match."""

    names: frozenset[str] = frozenset()
    kinds: frozenset[str] = frozenset()
    families: frozenset[str] = frozenset()
    tags: frozenset[str] = frozenset()

    def matches(self, name: str, family: str, kind: str, tags: frozenset[str]) -> bool:
        if not (self.names or self.kinds or self.families or self.tags):
            return True
        return (name in self.names or kind in self.kinds or family in self.families
                or bool(tags & self.tags))


@dataclass(frozen=True, slots=True)
class ToolRan:
    name: str
    family: str
    kind: str
    is_error: bool


@dataclass(frozen=True, slots=True)
class BoundaryContext:
    """Before a model request: what ran since the previous boundary of this run.

    tools_ran is kept in process memory: after a crash or on another worker it starts
    empty. first_of_run is true at the first boundary a worker reaches in a run.
    """

    conversation_id: str
    run_id: str
    owner_id: str
    identity: ExecutionIdentity | None
    first_of_run: bool
    tools_ran: tuple[ToolRan, ...]
    summary_id: str | None


@dataclass(frozen=True, slots=True)
class Notice:
    """A line shown to the model once per conversation and key."""

    key: str
    text: str
    heading: str = ""

    def __post_init__(self) -> None:
        if not 1 <= len(self.key) <= 200:
            raise ValueError("Notice.key is 1..200 characters")
        if not 1 <= len(self.text) <= 2000:
            raise ValueError("Notice.text is 1..2000 characters")
        if len(self.heading) > 300:
            raise ValueError("Notice.heading is at most 300 characters")


class ToolHook:
    """Subclass and override the phases you need. Phases you don't override never run.

    before    decision hook; fail closed; its answer is stored and never asked again.
              Return None to abstain.
    after     observer of a committed definitive result.
    on_error  observer of a call that did not produce a clean result.
    boundary  before each model request; returns notices for the model.

    A hook is a policy checkpoint, not a sandbox: the executor must still enforce its own
    permissions. It cannot rewrite arguments, because a stored decision is replayed by
    execution key and rewritten arguments would break deduplication.
    """

    id: str = ""
    version: str = "1"
    match: ToolMatch = ToolMatch()
    timeout_seconds: float = 5.0

    async def before(self, request: ToolRequest) -> ToolDecision | None:
        return None

    async def after(self, outcome: ToolOutcome) -> None:
        return None

    async def on_error(self, error: ToolError) -> None:
        return None

    async def boundary(self, context: BoundaryContext) -> Sequence[Notice]:
        return ()


def implements(hook: ToolHook, phase: str) -> bool:
    return getattr(type(hook), phase) is not getattr(ToolHook, phase)


def validate_hooks(hooks: Sequence[ToolHook], *, builtin: bool = False) -> tuple[ToolHook, ...]:
    seen: set[str] = set()
    for hook in hooks:
        if not isinstance(hook, ToolHook):
            raise TypeError("tool_hooks must be ToolHook instances")
        if not _HOOK_ID.fullmatch(hook.id):
            raise ValueError("ToolHook.id must match [a-z0-9][a-z0-9._-]{0,63}")
        if hook.id.startswith("perennial.") and not builtin:
            raise ValueError("Hook ids starting with 'perennial.' are reserved")
        if hook.id in seen:
            raise ValueError(f"Duplicate hook id {hook.id!r}")
        seen.add(hook.id)
        _check_timeout(hook.timeout_seconds)
    return tuple(hooks)


@dataclass(frozen=True, slots=True)
class CombinedDecision:
    """What the before hooks that matched a call decided together."""

    state: Literal["allowed", "denied", "deferred", "failed"]
    reason: str | None
    code: str | None
    hooks: list[JSON]          # one entry per asked hook, in order


# --------------------------------------------------------------------------- #
# lifecycle hooks
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class LifecycleContext:
    """One typed context for every lifecycle boundary; unused fields are ``None``."""

    hook: str
    conversation_id: str
    run_id: str | None = None
    correlation_id: str | None = None
    identity: ExecutionIdentity | None = None
    state: str | None = None
    reason: str | None = None
    result: RunResult | None = None
    error_type: str | None = None
    signal: JSON | None = None
    owner_id: str | None = None


LifecycleHook = Callable[[LifecycleContext], Awaitable[None]]
_LIFECYCLE_NAMES = ("before_run", "after_run", "on_run_error", "before_suspend",
                    "after_suspend", "before_resume", "after_resume",
                    "on_signal_received", "on_signal_consumed")
# Only these can refuse the operation; they raise to veto.
BLOCKING_LIFECYCLE_HOOKS = frozenset({"before_run", "before_resume"})


@dataclass(frozen=True, slots=True)
class LifecycleHooks:
    """Hooks at the main execution boundaries, each independently optional.

    ``before_run`` and ``before_resume`` are decision hooks: raising from them refuses the
    operation before any state changes. Every other hook observes a committed change.
    Durable events (``docs/events.md``) are the reliable record of the same facts.
    """

    before_run: LifecycleHook | None = None
    after_run: LifecycleHook | None = None
    on_run_error: LifecycleHook | None = None
    before_suspend: LifecycleHook | None = None
    after_suspend: LifecycleHook | None = None
    before_resume: LifecycleHook | None = None
    after_resume: LifecycleHook | None = None
    on_signal_received: LifecycleHook | None = None
    on_signal_consumed: LifecycleHook | None = None
    timeout_seconds: float = 5.0

    def __post_init__(self) -> None:
        _check_timeout(self.timeout_seconds)
        for name in _LIFECYCLE_NAMES:
            hook = getattr(self, name)
            if hook is not None and not callable(hook):
                raise TypeError("Lifecycle hooks must be async callables")


class HookDispatcher:
    """Runs hooks with bounded waiting; owns the fail-closed / never-fail split."""

    def __init__(self, tool_hooks: Sequence[ToolHook], lifecycle: LifecycleHooks | None, *,
                 authorize_completion: AuthorizeCompletion | None = None,
                 metadata: JSON | None = None) -> None:
        self.tool_hooks: tuple[ToolHook, ...] = tuple(tool_hooks)
        self.lifecycle = lifecycle
        self.completion_hook = authorize_completion
        self.metadata: JSON = copy.deepcopy(metadata) if metadata else {}
        if authorize_completion is not None and not callable(authorize_completion):
            raise TypeError("authorize_completion must be an async callable")

    @property
    def observes_tools(self) -> bool:
        """True when some hook implements a per-call phase. Boundary-only hooks, like the
        notebook's, cost a tool call nothing."""
        return any(implements(hook, phase) for hook in self.tool_hooks
                   for phase in ("before", "after", "on_error"))

    def implementing(self, phase: str) -> list[ToolHook]:
        return [hook for hook in self.tool_hooks if implements(hook, phase)]

    def matching(self, phase: str, request: ToolRequest) -> list[ToolHook]:
        return [hook for hook in self.implementing(phase) if hook.match.matches(
            request.tool_name, request.family, request.kind, request.tags)]

    # -- decision hooks ----------------------------------------------------- #
    async def decide(self, request: ToolRequest) -> CombinedDecision | None:
        """Ask every matching before hook in order; None when none matches.

        The first deny stops the chain, a failing hook blocks the call (fail closed), and a
        defer waits for the host only when the tool can wait (an application executor).
        """
        hooks = self.matching("before", request)
        if not hooks:
            return None
        entries: list[JSON] = []
        state, reason = "allowed", None
        for hook in hooks:
            entry: JSON = {"hook": hook.id, "version": hook.version}
            try:
                decision = await bounded(hook.before(copy.deepcopy(request)), hook.timeout_seconds)
                if decision is not None and not isinstance(decision, ToolDecision):
                    raise TypeError("before must return a ToolDecision or None")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("tool_authorization_failed", extra={
                    "operation": "before", "hook_id": hook.id,
                    "error_type": type(exc).__name__,
                    "conversation_id": request.conversation_id})
                entries.append({**entry, "decision": "failed", "error_type": type(exc).__name__})
                return CombinedDecision("failed", None, None, entries)
            if decision is None:
                entries.append({**entry, "decision": "abstain"})
                continue
            entries.append({**entry, "decision": decision.kind, "reason": decision.reason,
                            "code": decision.code, "metadata": dict(decision.metadata)})
            if decision.kind == "deny":
                return CombinedDecision("denied", decision.reason, decision.code, entries)
            if decision.kind == "defer" and state == "allowed":
                state, reason = "deferred", decision.reason
        if state == "deferred" and request.family != "executor":
            return CombinedDecision("denied", "This tool cannot wait for approval.",
                                    "defer_unsupported", entries)
        return CombinedDecision(state, reason, None, entries)  # type: ignore[arg-type]

    async def authorize_completion(self, request: CompletionRequest) -> bool:
        if self.completion_hook is None:
            return True
        try:
            return (await bounded(self.completion_hook(request), COMPLETION_HOOK_TIMEOUT)) is True
        except asyncio.CancelledError:
            raise
        except Exception:
            return False  # fail closed

    async def gate(self, name: str, context: LifecycleContext) -> None:
        """Run a blocking lifecycle hook; refuse the operation if it raises or stalls."""
        hook = getattr(self.lifecycle, name, None) if self.lifecycle else None
        if hook is None:
            return
        assert self.lifecycle is not None
        try:
            await bounded(hook(context), self.lifecycle.timeout_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("lifecycle_gate_refused", extra={
                "operation": name, "error_type": type(exc).__name__,
                "conversation_id": context.conversation_id})
            raise LifecycleHookRejected(name) from exc

    # -- observers ------------------------------------------------------------ #
    async def observe_lifecycle(self, name: str, context: LifecycleContext) -> None:
        hook = getattr(self.lifecycle, name, None) if self.lifecycle else None
        if hook is None:
            return
        assert self.lifecycle is not None
        await self._observe(lambda: hook(context), self.lifecycle.timeout_seconds, name,
                            context.conversation_id)

    async def observe_tool(self, name: Literal["after", "on_error"],
                           payload: ToolOutcome | ToolError) -> list[tuple[str, str]]:
        """Run each matching observer in turn. Returns (hook id, error type) per failure."""
        failures: list[tuple[str, str]] = []
        for hook in self.matching(name, payload.request):
            method: Callable[[Any], Awaitable[None]] = getattr(hook, name)
            failed = await self._observe(partial(method, copy.deepcopy(payload)),
                                         hook.timeout_seconds, name,
                                         payload.request.conversation_id)
            if failed:
                failures.append((hook.id, failed))
        return failures

    @staticmethod
    async def _observe(factory: Callable[[], Awaitable[None]], seconds: float, name: str,
                       conversation_id: str) -> str | None:
        try:
            await bounded(factory(), seconds)
            return None
        except asyncio.CancelledError:
            raise
        except WaitBudgetExceeded:
            error_type = "HookTimeout"
        except Exception as exc:
            error_type = type(exc).__name__
        logger.warning("hook_failed", extra={"operation": name, "error_type": error_type,
                                             "conversation_id": conversation_id})
        return error_type
