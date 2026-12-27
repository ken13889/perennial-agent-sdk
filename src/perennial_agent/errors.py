"""Public errors. Messages intentionally avoid prompts, command output, and credentials."""


class AgentError(Exception):
    """Base class for actionable SDK failures."""


class ConfigurationError(AgentError):
    pass


class GenerationDeferred(AgentError):
    """A host gate refused generation; retry without invoking the model."""

    def __init__(self, reason: str, retry_after_seconds: float | None = None) -> None:
        import math
        import re
        if not isinstance(reason, str) or re.fullmatch(r"[a-z0-9_.-]{1,64}", reason) is None:
            raise ValueError("reason must be a machine label of 1..64 characters")
        if retry_after_seconds is not None and (
                isinstance(retry_after_seconds, bool) or not math.isfinite(retry_after_seconds)
                or retry_after_seconds < 0):
            raise ValueError("retry_after_seconds must be finite and nonnegative")
        self.reason = reason
        self.retry_after_seconds = retry_after_seconds
        self.generation_id: str | None = None
        super().__init__(reason)


class GenerationHookError(AgentError):
    """A pre-generation hook refused or failed; no model call was made."""

    def __init__(self, generation_id: str) -> None:
        self.generation_id = generation_id
        super().__init__(f"Pre-generation hook rejected generation {generation_id}")


class ConversationBusy(AgentError):
    """Another live runner owns this conversation."""


class ConversationHasBranches(AgentError):
    """A conversation cannot be deleted while another conversation branches from it."""

    def __init__(self, conversation_id: str, count: int) -> None:
        self.conversation_id = conversation_id
        self.count = count
        super().__init__(
            f"Conversation {conversation_id} has {count} branch(es); delete them first")


class LeaseLost(AgentError):
    """The runner has lost its fencing token and must stop."""


class PendingRun(AgentError):
    """Resume or explicitly abandon the existing run before adding a new request."""


class RecoveryTargetUnavailable(AgentError):
    """The pinned target cannot be loaded right now; recovery must defer, not refuse."""


class ContextBudgetExceeded(AgentError):
    """No safe context reduction can fit the configured model window."""


class CompactionError(AgentError):
    """Both summarization attempts failed; original active history is unchanged."""


class ProviderError(AgentError):
    def __init__(self, message: str, *, status_code: int | None = None,
                 error_type: str | None = None, error_code: str | None = None,
                 provider_message: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type[:128] if error_type else None
        self.error_code = error_code[:128] if error_code else None
        self.provider_message = provider_message[:1000] if provider_message else None
        self.generation_id: str | None = None


class ProviderRateLimited(ProviderError):
    def __init__(self, retry_after_seconds: float | None = None) -> None:
        self.retry_after_seconds = retry_after_seconds
        super().__init__("Provider rate limited generation", status_code=429)


class ProviderConnectionError(ProviderError):
    """Connection retries exhausted before the provider received a request."""


class ProviderContextOverflow(ProviderError):
    """The endpoint rejected the request because the context did not fit.

    ``limit_tokens`` is the capacity the provider *stated*, when it stated one. It is
    advisory: a provider may report a limit that is not the number it enforces. Recovery
    therefore treats it as an upper bound on a geometric decrease, never as a measurement.
    ``requested_tokens`` is the size this SDK believed it was sending, so the recovery
    decision can be explained from the event stream alone.
    """

    def __init__(self, message: str, *, status_code: int | None = None,
                 limit_tokens: int | None = None,
                 requested_tokens: int | None = None) -> None:
        super().__init__(message, status_code=status_code)
        self.limit_tokens = limit_tokens
        self.requested_tokens = requested_tokens


class IndexUnavailable(AgentError):
    pass


class ProtocolError(AgentError):
    pass


class ExecutionIdentityError(AgentError, ValueError):
    """The current registry no longer matches the identity a job was registered with.

    The durable row records which backend, handler version, tool/skill identity and
    argument contract were authorized. Relaunching through a different one would run
    business logic the original request never authorized, so the job is left unstarted
    and the mismatch is reported instead of being silently relabelled.
    """

    code = "ExecutionIdentityMismatch"


class RecoveryRequired(AgentError):
    def __init__(self, execution_key: str) -> None:
        self.execution_key = execution_key
        super().__init__(
            f"Tool outcome is unknown for execution {execution_key}. "
            "Resolve it through resolve_tool(), or use an executor that deduplicates idempotency keys."
        )


class UnknownConversation(AgentError, KeyError):
    """The conversation does not exist; create it before using it."""


class LifecycleHookRejected(AgentError):
    """A blocking lifecycle hook refused the operation; no state was changed."""

    def __init__(self, hook: str) -> None:
        self.hook = hook
        super().__init__(f"The {hook} hook refused this operation")


class RunStateError(AgentError):
    """The run is not in a state that permits the requested transition."""

    def __init__(self, message: str, *, state: str | None = None) -> None:
        super().__init__(message)
        self.state = state


class SignalError(AgentError):
    """Base class for signal submission failures."""


class InvalidSignal(SignalError, ValueError):
    """The signal failed validation and was not persisted."""


class SignalInboxFull(SignalError):
    """The conversation already holds the maximum number of undelivered signals."""


class SignalConflict(SignalError):
    """An event ID was reused with different content; the original is kept and the
    conflict is audited."""


class ToolCompletionError(AgentError):
    """Base class for failures completing a pending external tool."""


class UnknownExecution(ToolCompletionError):
    """No pending tool exists for this conversation and execution key."""


class ToolResultConflict(ToolCompletionError):
    """A different result was already recorded for this execution; it was audited."""


class ToolCompletionRejected(ToolCompletionError):
    """The caller was not authorized to complete this execution."""


class ToolNotAwaiting(ToolCompletionError):
    """The execution is not waiting for a result (already resolved, expired, or not
    an externally pending tool)."""


class AuthorizationError(AgentError):
    """Base class for failures resolving a deferred authorization."""


class UnknownAuthorization(AuthorizationError):
    """No deferred authorization exists for this conversation and request ID."""


class AuthorizationConflict(AuthorizationError):
    """A different decision was already recorded; it was audited."""


class ArchiveUnavailable(AgentError):
    """An immutable history segment could not be read or verified."""


class RequestQueueFull(AgentError):
    """The bounded durable user-turn queue has no capacity."""


class EventCursorExpired(AgentError):
    """Replay epoch changed or the cursor predates retained coverage."""


class UnknownNote(AgentError, KeyError):
    """The note does not exist, or belongs to another owner."""


class UnknownSuggestion(AgentError, KeyError):
    """The tool suggestion does not exist, or belongs to another owner."""
