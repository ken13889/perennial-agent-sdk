"""Tool and lifecycle hooks.

Two different things are called "hooks" and they are kept apart on purpose:

* **Decision hooks** can change what happens. ``before_tool`` (allow / deny / defer),
  ``authorize_completion``, ``before_run`` and ``before_resume`` run *before* the
  guarded effect, are bounded by a timeout, and **fail closed**: an exception, a timeout
  or a malformed answer refuses the operation. They never run while a database
  transaction is open.
* **Observers** report something already committed: ``after_tool``, ``on_tool_error`` and
  the remaining lifecycle hooks. They are bounded, cannot alter the outcome, and a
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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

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
    """The answer of a ``before_tool`` hook. Build it with the class methods."""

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
    """A definitive tool result that has been committed (``after_tool``)."""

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
    """A tool did not produce a clean result (``on_tool_error``).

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


BeforeTool = Callable[[ToolRequest], Awaitable[ToolDecision]]
AfterTool = Callable[[ToolOutcome], Awaitable[None]]
OnToolError = Callable[[ToolError], Awaitable[None]]
AuthorizeCompletion = Callable[[CompletionRequest], Awaitable[bool]]


def _check_timeout(value: float) -> None:
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Hook timeout must be finite and positive")


@dataclass(frozen=True, slots=True)
class ToolHooks:
    """Optional hooks around every external tool call.

    Without any hook the SDK dispatches exactly as before. With ``before_tool`` configured
    **every** external call needs an ``allow`` (or a resolved deferral) before it is
    dispatched; a failing hook blocks the call. This is a policy checkpoint, not a
    sandbox: the executor must still enforce its own permissions.
    """

    before_tool: BeforeTool | None = None
    after_tool: AfterTool | None = None
    on_tool_error: OnToolError | None = None
    authorize_completion: AuthorizeCompletion | None = None
    timeout_seconds: float = 5.0
    metadata: JSON = field(default_factory=dict)

    def __post_init__(self) -> None:
        _check_timeout(self.timeout_seconds)
        for hook in (self.before_tool, self.after_tool, self.on_tool_error,
                     self.authorize_completion):
            if hook is not None and not callable(hook):
                raise TypeError("Tool hooks must be async callables")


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

    def __init__(self, tool_hooks: ToolHooks | None, lifecycle: LifecycleHooks | None) -> None:
        self.tool_hooks = tool_hooks
        self.lifecycle = lifecycle

    # -- decision hooks ----------------------------------------------------- #
    async def decide_tool(self, request: ToolRequest) -> ToolDecision:
        """Ask ``before_tool``. Any failure raises; the caller treats that as a block."""
        hooks = self.tool_hooks
        assert hooks is not None and hooks.before_tool is not None
        decision = await bounded(hooks.before_tool(copy.deepcopy(request)), hooks.timeout_seconds)
        if not isinstance(decision, ToolDecision):
            raise TypeError("before_tool must return a ToolDecision")
        return decision

    async def authorize_completion(self, request: CompletionRequest) -> bool:
        hooks = self.tool_hooks
        if hooks is None or hooks.authorize_completion is None:
            return True
        try:
            return (await bounded(hooks.authorize_completion(request),
                                  hooks.timeout_seconds)) is True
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

    async def observe_tool(self, name: Literal["after_tool", "on_tool_error"],
                           payload: ToolOutcome | ToolError) -> str | None:
        """Run an observer. Returns the error type if it failed, else ``None``."""
        hooks = self.tool_hooks
        hook = getattr(hooks, name, None) if hooks else None
        if hook is None:
            return None
        assert hooks is not None
        return await self._observe(lambda: hook(copy.deepcopy(payload)), hooks.timeout_seconds,
                                   name, payload.request.conversation_id)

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
