"""Public errors. Messages intentionally avoid prompts, command output, and credentials."""


class AgentError(Exception):
    """Base class for actionable SDK failures."""


class ConfigurationError(AgentError):
    pass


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
    pass


class IndexUnavailable(AgentError):
    pass


class ProtocolError(AgentError):
    pass


class RecoveryRequired(AgentError):
    def __init__(self, execution_key: str) -> None:
        self.execution_key = execution_key
        super().__init__(
            f"Tool outcome is unknown for execution {execution_key}. "
            "Resolve it through resolve_tool(), or use an executor that deduplicates idempotency keys."
        )
