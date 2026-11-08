"""Public errors. Messages intentionally avoid prompts, command output, and credentials."""


class AgentError(Exception):
    """Base class for actionable SDK failures."""


class ConfigurationError(AgentError):
    pass


class GenerationHookError(AgentError):
    """A pre-generation hook refused or failed; no model call was made."""

    def __init__(self, generation_id: str) -> None:
        self.generation_id = generation_id
        super().__init__(f"Pre-generation hook rejected generation {generation_id}")


class ConversationBusy(AgentError):
    """Another live runner owns this conversation."""


class LeaseLost(AgentError):
    """The runner has lost its fencing token and must stop."""


class PendingRun(AgentError):
    """Resume or explicitly abandon the existing run before adding a new request."""


class ContextBudgetExceeded(AgentError):
    """No safe context reduction can fit the configured model window."""


class CompactionError(AgentError):
    """Both summarization attempts failed; original active history is unchanged."""


class ProviderError(AgentError):
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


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
