from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from .errors import ConfigurationError


def _env_int(name: str, default: int) -> int:
    """Read an integer setting, treating a blank value as absent.

    `MODEL_CONTEXT_WINDOW=` in a deployment file is a common escaping accident, and a raw
    `int("")` reports it as "invalid literal for int()" with no hint about which variable
    or what a valid value looks like. A non-numeric value is a configuration error, not a
    programming error, so it is named explicitly at construction time.
    """
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        raise ConfigurationError(
            f"{name} must be an integer (got {raw.strip()[:32]!r}); unset it to use the default"
        ) from None


class FrozenConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class ClaudeCodeSettings(FrozenConfig):
    """How an ``api_style="claude_code"`` endpoint runs the Claude Code CLI.

    The CLI is the one bundled with the ``claude-code`` extra (``claude-agent-sdk``), run
    unmodified on this machine with the developer's own sign-in. Intended for personal,
    single-user use of a Claude subscription; see docs/claude-code.md.

    ``auth`` selects the credential:

    * ``login``: a browser sign-in made for this backend (``python -m
      perennial_agent.manage claude-code login``), kept in ``config_dir``.
    * ``keyring``: a one-year token from ``claude-code setup-token``, read from the OS
      credential store and passed to the CLI as ``CLAUDE_CODE_OAUTH_TOKEN``.
    * ``environment``: ``CLAUDE_CODE_OAUTH_TOKEN`` already set in this process.

    Every mode runs the CLI with ``config_dir`` as its config folder, never the
    developer's ``~/.claude``: the backend's sign-in, sessions and cleanup are separate
    from the developer's interactive Claude Code. ``config_dir`` is per user, so one
    sign-in serves every project; ``data_dir`` is per project (session records, working
    folders, token calibration).

    Tool calls are returned to Perennial while the CLI process stays open for
    ``hold_seconds``; see the ``claude_code`` module.

    Perennial's compaction is the only one: Claude's auto-compaction is switched off for
    the CLI processes this backend starts, through settings passed with each start. The
    developer's own Claude Code settings files are never written.
    """

    auth: Literal["login", "keyring", "environment"] = "login"
    data_dir: str = ".perennial/claude-code"
    config_dir: str = "~/.perennial/claude-code"
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    cleanup_period_days: int = Field(default=3650, ge=1)
    # How long a CLI process waits, open, for the results of its reply's tool calls.
    # Perennial hands a call off to a background job after
    # AsyncToolConfig.foreground_yield_after_seconds (30 s by default), so results
    # normally arrive well within this. Later results seed a new session instead.
    hold_seconds: float = Field(default=300, gt=0)
    # Pay-as-you-go ("extra usage") beyond the plan's limit. Off: the backend stops
    # calling Claude as soon as a reply reports it was served from extra usage.
    allow_overage: bool = False
    # While the plan's limit is reached, one request is let through this often to see
    # whether it has been lifted early.
    limit_probe_seconds: float = Field(default=900, ge=60)
    # With several accounts: a conversation leaves one reporting this share of a limit
    # used, if another has more room.
    switch_threshold: float = Field(default=0.95, gt=0, le=1)
    cli_path: str | None = None
    keyring_service: str = "perennial-agent"
    keyring_username: str = "claude-code"


class EndpointConfig(FrozenConfig):
    base_url: str = "http://127.0.0.1:8000/v1"
    model: str = "local-model"
    api_key: SecretStr | None = None
    context_window: int | None = Field(default=None, ge=1024)
    rpm: float | None = Field(default=None, gt=0)
    tpm: float | None = Field(default=None, gt=0)
    rpd: int | None = Field(default=None, gt=0)
    queue_key: str | None = None
    stream: bool = True
    # ``None`` means the first token is bounded only by ``timeout_seconds``. A local
    # model evaluating a large prompt can legitimately take longer than a minute before
    # its first token, and a fixed first-token deadline turned that work into a failed
    # run. The gap between chunks still has its own bound below.
    first_token_timeout_seconds: float | None = Field(default=None, gt=0)
    stream_idle_timeout_seconds: float = Field(default=30, gt=0)
    # For a streamed request ``timeout_seconds`` bounds only the wait for the response
    # headers and the first chunk; it is not a total budget. After data starts flowing
    # only the idle timeout applies, so a slow local model can finish a long answer.
    # Set ``max_generation_seconds`` to impose an optional total cap; ``None`` (default)
    # means the stream is bounded only by liveness.
    max_generation_seconds: float | None = Field(default=None, gt=0)
    timeout_seconds: float = Field(default=120, gt=0)
    retries: int = Field(default=3, ge=0, le=10)
    retry_base_seconds: float = Field(default=0.25, ge=0)
    extra_body: dict[str, Any] = Field(default_factory=dict)
    # A transport failure (timeout, dropped connection) leaves the server's processing
    # state unknown. Retrying such a request on a generation endpoint can bill a second
    # full completion for work the first request may have finished, so the chat default
    # refuses it. Embeddings are idempotent and cheap, so their subclass default is True.
    retry_ambiguous_transport: bool = False
    # Content kinds this endpoint accepts. "text" is always present in practice; a
    # vision endpoint adds "image" and a PDF-capable endpoint adds "document".
    input_modalities: frozenset[str] = frozenset({"text"})
    # Which provider API the adapter speaks. ``chat`` is ``/chat/completions``.
    # ``responses`` is ``/responses``, which some reasoning models require for function
    # tools and which accepts ``extra_body={"reasoning": {"effort": "low"}}``
    # (``low``, ``medium``, ``high``, ...). It is non-streaming: ``timeout_seconds``
    # bounds the whole generation and ``stream`` is ignored.
    # ``claude_code`` runs the Claude Code CLI with a Claude subscription instead of an
    # HTTP endpoint: ``base_url`` and ``api_key`` are unused, ``model`` is a Claude alias
    # or model ID, ``timeout_seconds`` bounds one whole turn, and ``claude_code`` holds
    # its settings (docs/claude-code.md).
    api_style: Literal["chat", "responses", "claude_code"] = "chat"
    synthetic_tool_calls: Literal["auto", "always", "never"] = "auto"
    claude_code: ClaudeCodeSettings | None = None

    @model_validator(mode="after")
    def validate_endpoint(self) -> EndpointConfig:
        parsed = urlparse(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username:
            raise ValueError("base_url must be an HTTP(S) URL without embedded credentials")
        forbidden = {"messages", "tools", "tool_choice", "stream", "model", "max_completion_tokens", "max_tokens", "max_output_tokens", "input", "stream_options"}
        if forbidden.intersection(self.extra_body):
            raise ValueError("extra_body cannot override SDK-controlled request fields")
        if self.claude_code is not None and self.api_style != "claude_code":
            raise ValueError("claude_code settings apply only to api_style='claude_code'")
        if self.api_style == "claude_code":
            if self.api_key is not None:
                raise ValueError("api_style='claude_code' signs in through Claude Code, not api_key")
            if self.synthetic_tool_calls == "always":
                raise ValueError("api_style='claude_code' cannot replay synthetic tool calls")
        unknown = self.input_modalities - {"text", "image", "document"}
        if unknown:
            raise ValueError(f"input_modalities accepts text, image and document (got {sorted(unknown)})")
        return self


class EmbeddingConfig(EndpointConfig):
    model: str = "local-embedding-model"
    dimensions: int = Field(default=768, gt=0)
    revision: str = "1"
    timeout_seconds: float = Field(default=45, gt=0)
    retry_ambiguous_transport: bool = True

    @model_validator(mode="after")
    def validate_embedding_style(self) -> EmbeddingConfig:
        if self.api_style == "claude_code":
            raise ValueError("Claude Code has no embeddings endpoint; use an embeddings server")
        return self

    @property
    def vector_name(self) -> str:
        identity = f"{self.model}:{self.revision}:{self.dimensions}"
        return "dense_" + hashlib.sha256(identity.encode()).hexdigest()[:12]


class DatabaseConfig(FrozenConfig):
    url: str = "postgresql+psycopg://agent:agent@127.0.0.1:5432/agent"
    workers: int = Field(default=8, ge=1, le=128)
    auto_migrate: bool = False
    # A bounded Python wait cannot stop a hung database thread, so the engine itself
    # needs deadlines. PostgreSQL applies these to every connection; SQLite already has
    # a 30 s busy timeout and WAL.
    connect_timeout_seconds: float = Field(default=10, gt=0, le=300)
    statement_timeout_seconds: float = Field(default=30, ge=0.001, le=3600)


class MemoryConfig(FrozenConfig):
    # Off: no history index, no embedding workers and no history tools. A host that
    # keeps its own search (or none) runs without Qdrant or an embedding endpoint.
    enabled: bool = True
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_api_key: SecretStr | None = None
    collection: str = Field(default="agent_history_v1", pattern=r"^[A-Za-z0-9_-]{1,100}$")
    max_chunks_per_conversation: int = Field(default=1000, ge=1)
    chunk_chars: int = Field(default=2400, ge=64, le=100_000)
    overlap_chars: int = Field(default=240, ge=0)
    embedding_workers: int = Field(default=2, ge=0, le=32)
    embedding_batch_size: int = Field(default=16, ge=1, le=256)
    embedding_attempts: int = Field(default=6, ge=1)
    embedding_job_ttl: float = Field(default=300, ge=1)
    retry_base_seconds: float = Field(default=2, ge=0)
    poll_seconds: float = Field(default=0.5, gt=0)
    query_embedding_timeout: float = Field(default=3, gt=0)
    query_cache_size: int = Field(default=128, ge=0)
    qdrant_timeout_seconds: float = Field(default=30, gt=0)
    # Default for new conversations. A host may override per conversation. When off,
    # the conversation is never offered search_history/read_history and compaction skips
    # chunking, BM25 indexing, and embedding enqueueing entirely.
    history_search: bool = True

    @model_validator(mode="after")
    def validate_memory(self) -> MemoryConfig:
        parsed = urlparse(self.qdrant_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username:
            raise ValueError("qdrant_url must be an HTTP(S) URL without embedded credentials")
        if self.overlap_chars >= self.chunk_chars:
            raise ValueError("overlap_chars must be smaller than chunk_chars")
        if not self.enabled:
            if self.history_search and "history_search" in self.model_fields_set:
                raise ValueError("history_search needs memory: set enabled=True or history_search=False")
            # Without memory no conversation searches its history.
            object.__setattr__(self, "history_search", False)
        return self


class AsyncToolConfig(FrozenConfig):
    """Settings for supervised tool/skill execution.

    On by default: a slow call is handed off instead of holding the agent, and the agent
    gets the job tools to follow it. ``enabled=False`` keeps every call in the
    foreground, bounded by ``agent.tool_timeout_seconds``.
    """

    enabled: bool = True
    # Not model-facing. It bounds how long a foreground call waits before the call is
    # answered with a job handle; it never cancels or restarts the execution.
    foreground_yield_after_seconds: float = Field(default=30, gt=0)
    # What a call becomes when it outlives that wait. ``detached`` (default): the run
    # may finish, the result is delivered later (starting a run when the conversation is
    # idle), and the agent calls background_jobs (action wait) when it wants the result first.
    # ``background``: the run does not complete until the job has finished.
    handoff_mode: Literal["background", "detached"] = "detached"
    # The execution modes offered to the model. ``detached`` covers "do not wait" and,
    # with background_jobs (action wait), "collect before answering"; models read
    # ``background`` as "do not wait", so it is offered only when an application wants
    # turns that cannot end before their results (ASYNC_MODEL_MODES, comma-separated).
    model_modes: tuple[Literal["foreground", "background", "detached"], ...] = ("foreground", "detached")
    default_delivery: Literal["automatic", "manual"] = "automatic"
    # Where a detached call's result goes when its conversation was forked after the
    # call, for tools that do not choose: ``origin`` (only the conversation that made
    # the call) or ``follow`` (also every fork whose history holds the call).
    fork_delivery: Literal["origin", "follow"] = "origin"
    execution_timeout_seconds: float = Field(default=3600, gt=0)
    # Bounds concurrent executions for one conversation. There is deliberately no
    # process-wide or database-wide cap: the number of calls in one model response
    # (``AgentConfig.max_tool_calls_per_response``) is the parallelism bound for a round,
    # and a host that must protect a backend limits it in its executor.
    max_running_jobs_per_conversation: int = Field(default=16, ge=1)
    max_queued_jobs: int = Field(default=128, ge=1)
    wait_default_seconds: float = Field(default=30, gt=0)
    wait_max_seconds: float = Field(default=60, gt=0)
    result_preview_chars: int = Field(default=12000, ge=256)
    # A run that finished its answer while required results are still unread gets this
    # many extra model turns to fetch them before the run pauses explicitly.
    unread_grace_turns: int = Field(default=2, ge=0, le=10)
    max_progress_bytes: int = Field(default=4096, ge=64)
    max_retained_jobs_per_conversation: int = Field(default=10000, ge=1)
    cleanup_batch_size: int = Field(default=100, ge=1, le=1000)
    retrieved_retention_seconds: float = Field(default=7 * 86400, ge=0)
    archived_retention_seconds: float = Field(default=30 * 86400, ge=0)
    scheduler_poll_seconds: float = Field(default=1, gt=0)
    reconcile_interval_seconds: float = Field(default=30, gt=0)
    # Wakeups are dispatched per conversation so one blocked model call cannot delay
    # every other conversation's resume, reconciliation, or retention.
    max_concurrent_resumes: int = Field(default=4, ge=1, le=64)
    outbox_publish_seconds: float = Field(default=5, gt=0)
    shutdown_grace_seconds: float = Field(default=10, ge=0)
    # How long the supervisor allows `adapter.cancel()` to *confirm* termination before it
    # records the outcome as uncertain. This used to be an implicit one second, which made
    # a backend whose own terminate grace exceeded one second report `uncertain` on a
    # cancellation it had actually carried out. It is bounded so a wedged adapter cannot
    # block the supervisor, and it must be at least as long as the adapter's own grace.
    cancel_confirm_seconds: float = Field(default=5, gt=0, le=60)
    expose_job_tools: bool = True
    allow_model_cancel: bool = True
    heartbeat_seconds: float = Field(default=5, gt=0)
    # Capped automatic replacement launches for a recovery policy that permits them.
    max_launches: int = Field(default=3, ge=1, le=100)
    # Bounded probe/backoff for recovering a dispatched operation.
    recovery_probe_timeout_seconds: float = Field(default=5, gt=0, le=60)
    recovery_retry_base_seconds: float = Field(default=2, gt=0)
    recovery_retry_max_seconds: float = Field(default=300, gt=0)
    recovery_backoff_jitter: float = Field(default=0.2, ge=0, le=1)

    @model_validator(mode="after")
    def validate_async(self) -> AsyncToolConfig:
        if self.enabled and self.default_delivery == "automatic" and not self.expose_job_tools:
            raise ValueError("automatic background delivery requires exposed job tools")
        if self.wait_default_seconds > self.wait_max_seconds:
            raise ValueError("wait_default_seconds cannot exceed wait_max_seconds")
        if self.heartbeat_seconds >= self.execution_timeout_seconds:
            raise ValueError("heartbeat_seconds must be shorter than execution_timeout_seconds")
        if self.foreground_yield_after_seconds >= self.execution_timeout_seconds:
            raise ValueError(
                "foreground_yield_after_seconds must be shorter than execution_timeout_seconds"
            )
        if "foreground" not in self.model_modes or len(set(self.model_modes)) != len(self.model_modes):
            raise ValueError("model_modes must include 'foreground' and list each mode once")
        return self

    @property
    def job_tools_enabled(self) -> bool:
        return self.enabled and self.expose_job_tools


class AgentConfig(FrozenConfig):
    failover_trip_failures: int = Field(default=3, ge=1)
    failover_cooldown_seconds: float = Field(default=30, gt=0)
    gate_retry_base_seconds: float = Field(default=5, gt=0)
    gate_retry_max_seconds: float = Field(default=300, gt=0)
    context_window: int = Field(default=32768, ge=1024)
    max_output_tokens: int = Field(default=4096, ge=1)
    summary_output_tokens: int = Field(default=4096, ge=1)
    safety_tokens: int = Field(default=1024, ge=0)
    compaction_ratio: float = Field(default=0.75, gt=0, lt=1)
    max_steps: int = Field(default=100, ge=1)
    # Every tool offered to the model gets the reserved argument `perennial_step_reason`
    # (see steps.py): the model's reason for each call, shown to users as tool steps.
    tool_reasons: bool = True
    max_queued_requests: int = Field(default=100, ge=1, le=10000)
    max_queued_request_bytes: int = Field(default=16 * 1024 * 1024, ge=1)
    # Shared-history branching depth is bounded at creation so a lineage read stays a
    # bounded walk.
    max_branch_depth: int = Field(default=256, ge=1, le=10_000)
    max_tool_calls_per_response: int = Field(default=16, ge=1, le=128)
    # Consecutive unusable responses (truncated and empty) before pausing for the host.
    # A reasoning model legitimately returns `length` with no content while it spends its
    # budget on reasoning, so the bound must be a safety valve rather than a fast path:
    # a live run paused after only 3, on legitimate traffic. It still stops the pathology
    # the lab found (518 continuation prompts in one run) because it caps the streak.
    max_stalled_responses: int = Field(default=8, ge=1, le=100)
    # A `length` finish that carries no content and no tool calls means the model spent
    # the entire output budget without emitting an action. Repeating the request is both
    # identical and expensive (one full generation each), so this streak is bounded much
    # tighter than an empty `stop`, which is usually a transient endpoint glitch. When the
    # bound is reached the run pauses with `output_budget_exhausted`: the fix is a larger
    # max_output_tokens or a less verbose reasoning budget, not another retry.
    max_truncated_responses: int = Field(default=3, ge=1, le=50)
    max_tool_context_chars: int = Field(default=12000, ge=128)
    # -- context-overflow recovery ---------------------------------------- #
    # A configured window is a claim, not a measurement. When the endpoint actually
    # rejects the request, the effective target must shrink; these fields bound how far
    # and how often. Recovery is per request kind (agent vs summary) because the two
    # requests differ in prompt, tool surface and output reservation: a summary request
    # fitting is not evidence that an agent request over the same history fits.
    context_recovery_attempts: int = Field(default=4, ge=0, le=16)
    context_recovery_ratio: float = Field(default=0.75, gt=0.1, lt=1)
    # The smallest input budget worth attempting. Below this a retry would carry framing
    # and an output reservation with no room for instructions, so the run pauses with an
    # actionable reason instead of sending a request that cannot succeed.
    context_recovery_min_input_tokens: int = Field(default=512, ge=64)
    context_recovery_floor_tokens: int = Field(default=2048, ge=256)
    # A learned window is remembered for this long. Capacity is deployment state that can
    # legitimately change, so the checkpoint is allowed to expire rather than permanently
    # capping a conversation that was corrected on the server side.
    context_recovery_memory_seconds: float = Field(default=3600, gt=0)
    context_recovery_min_tool_chars: int = Field(default=512, ge=32)
    context_recovery_min_output_tokens: int = Field(default=256, ge=1)
    lease_ttl: float = Field(default=90, ge=1)
    # External signals: how many are shown to the model per boundary, how much of each
    # payload is rendered into the transcript (the host keeps the full payload), and the
    # largest payload a producer may submit.
    signal_batch_size: int = Field(default=20, ge=1, le=200)
    signal_render_chars: int = Field(default=4000, ge=64)
    max_signal_payload_bytes: int = Field(default=65536, ge=64, le=1_000_000)
    # A producer that floods a conversation cannot grow its inbox without bound; the
    # submission is refused (nothing is dropped) until the agent consumes some.
    max_pending_signals: int = Field(default=1000, ge=1)
    tool_timeout_seconds: float = Field(default=300, gt=0)
    event_callback_timeout: float = Field(default=2, gt=0)
    # A context_provider that does not answer in time fails the run (it can be resumed).
    turn_context_timeout_seconds: float = Field(default=10, gt=0)
    turn_context_max_chars: int = Field(default=20_000, ge=1)
    replay_reasoning_field: Literal["reasoning_content", "reasoning"] | None = None
    skills_directory: str = "/skills"
    system_prompt: str = (
        "You are an autonomous software agent. Work toward the user's request, use tools when "
        "needed, verify results, and distinguish observations from hypotheses. "
        "Do not claim an action succeeded without a confirming tool result."
    )

    @model_validator(mode="after")
    def validate_budget(self) -> AgentConfig:
        if self.gate_retry_base_seconds > self.gate_retry_max_seconds:
            raise ValueError("gate_retry_base_seconds cannot exceed gate_retry_max_seconds")
        if max(self.max_output_tokens, self.summary_output_tokens) + self.safety_tokens >= self.context_window:
            raise ValueError("Output reservation plus safety margin must be smaller than context_window")
        # Recovery has to have somewhere to go. A configuration whose floor already
        # exceeds the configured window can never build a viable smaller request, so it
        # is rejected at construction instead of surfacing as a mysterious pause later.
        if (self.safety_tokens + self.context_recovery_min_input_tokens
                + self.context_recovery_min_output_tokens) >= self.context_window:
            raise ValueError(
                "context_recovery_min_input_tokens plus the minimum output reservation and "
                "safety margin must be smaller than context_window")
        return self

    @property
    def input_budget(self) -> int:
        return self.context_window - self.max_output_tokens - self.safety_tokens

    @property
    def summary_input_budget(self) -> int:
        return self.context_window - self.summary_output_tokens - self.safety_tokens


class AdmissionConfig(FrozenConfig):
    redis_url: SecretStr | None = None
    namespace: str = "perennial:admission"
    busy_threshold_seconds: float = Field(default=120, gt=0)
    rate_limit_requeues: int = Field(default=3, ge=0, le=100)
    # When true, generation admissions are fair between owners. False restores plain
    # first-in-first-out ordering; it is a behavior switch, not a legacy path.
    fair_by_owner: bool = True


def _env_list(name: str, default: str) -> tuple[Any, ...]:
    """A comma-separated setting. Items are validated by the field they are passed to."""
    return tuple(value.strip() for value in os.getenv(name, default).split(",") if value.strip())


def _optional_env_int(name: str) -> int | None:
    value = os.getenv(name)
    return int(value) if value and value.strip() else None


class ArchiveConfig(FrozenConfig):
    """Cold storage of a conversation's history. Once the second-last summary covers a
    range (and it is older than ``cold_after_days``), its run detail and the text of its
    beats move to encrypted segments; what only the current summary covers stays hot."""

    enabled: bool = True
    directory: str = "./archive"
    cold_after_days: float = Field(default=30, ge=0)
    segment_max_messages: int = Field(default=500, ge=1)
    segment_max_bytes: int = Field(default=8 * 1024 * 1024, ge=256)
    # Bounded by decoded bytes, not segment count: a decoded 8 MiB segment is far
    # larger than its compressed form, and a fixed count of them can exhaust memory.
    cache_max_bytes: int = Field(default=64 * 1024 * 1024, ge=0)
    sweep_interval_seconds: float = Field(default=3600, gt=0)
    # One sweep keeps archiving eligible segments until this budget is spent, so a
    # backlog drains at a useful rate without delaying wakeups and reconciliation.
    sweep_budget_seconds: float = Field(default=60, gt=0)


class AttachmentConfig(FrozenConfig):
    """Limits and storage for uploaded files.

    Files are accepted regardless of type: unrecognised content is stored and described
    to the model, never executed or interpreted. A deployment that has not thought about
    blob storage should set ``max_total_bytes_per_owner``.
    """

    enabled: bool = True
    directory: str = "./attachments"
    max_bytes_per_file: int = Field(default=100 * 1024 * 1024, ge=1)
    max_files_per_message: int = Field(default=8, ge=1)
    max_bytes_per_message: int = Field(default=100 * 1024 * 1024, ge=1)
    # Optional summed byte quota per owner. ``None`` disables the quota.
    max_total_bytes_per_owner: int | None = Field(default=None, ge=1)
    max_text_chars: int = Field(default=200_000, ge=1)
    image_tokens: int = Field(default=1600, ge=1)
    # Images sent as images in one request, newest first; older ones are shown by
    # their note (a host beat's image also by its description).
    max_context_images: int = Field(default=8, ge=0)
    document_tokens_max: int = Field(default=50_000, ge=1)
    # Attachment handler: bounded timeout and retry budget. A failure never fails a run.
    handler_timeout_seconds: float = Field(default=30, gt=0)
    handler_max_attempts: int = Field(default=3, ge=1)
    note_max_chars: int = Field(default=2000, ge=1)
    # A ``pending`` upload row left behind by a crash is collected by the maintenance
    # cycle once it is older than this. It must comfortably exceed the time a legal
    # maximum-size upload takes against a slow object store.
    pending_grace_seconds: float = Field(default=6 * 3600, gt=0)


class ToolResultConfig(FrozenConfig):
    inline_max_chars: int = Field(default=12000, ge=1024)
    page_max_chars: int = Field(default=8000, ge=1024)
    max_bytes: int = Field(default=104857600, ge=1)
    max_total_bytes_per_owner: int | None = Field(default=None, ge=1)
    pending_grace_seconds: float = Field(default=21600, gt=0)
    regex_max_line_chars: int = Field(default=8192, ge=2)
    regex_overlap_chars: int = Field(default=512, ge=0)
    regex_scan_seconds: float = Field(default=10, gt=0)
    regex_max_mem_bytes: int = Field(default=8388608, ge=1024)
    summarize: bool = False
    summary_context_turns: int = Field(default=3, ge=1)
    summary_max_output_tokens: int = Field(default=1500, ge=1)
    summary_max_chars: int = Field(default=6000, ge=1)
    summary_max_input_chars: int = Field(default=400000, ge=1)
    summary_max_requests: int = Field(default=8, ge=1)
    summary_timeout_seconds: float = Field(default=60, gt=0)
    summary_endpoint: EndpointConfig | None = None

    @model_validator(mode="after")
    def validate_results(self) -> ToolResultConfig:
        if self.regex_overlap_chars >= self.regex_max_line_chars:
            raise ValueError("regex_overlap_chars must be smaller than regex_max_line_chars")
        if self.summary_max_chars + 1500 > self.inline_max_chars:
            raise ValueError("summary_max_chars must leave 1500 characters for the envelope")
        return self


class NotebookConfig(FrozenConfig):
    """The agent's own notes, kept across conversations of a project (docs/notebook.md)."""

    enabled: bool = False
    categories: tuple[str, ...] = ("final_report", "important", "decision", "reference")
    # The model cannot delete these or move a note out of them; edits keep every version.
    protected_categories: tuple[str, ...] = ("final_report",)
    max_body_chars: int = Field(default=20000, ge=200, le=200_000)
    max_entries_per_scope: int = Field(default=500, ge=1)
    max_citations: int = Field(default=50, ge=0, le=200)
    resolve_timeout_seconds: float = Field(default=10, gt=0)
    watch_limit: int = Field(default=50, ge=1, le=500)   # notes rechecked at a boundary
    index_limit: int = Field(default=100, ge=0, le=500)  # titles shown at run start

    @model_validator(mode="after")
    def validate_notebook(self) -> NotebookConfig:
        if not self.categories or len(set(self.categories)) != len(self.categories):
            raise ValueError("categories must be unique and nonempty")
        for name in self.categories:
            if not re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name):
                raise ValueError("category names match [a-z][a-z0-9_]{0,31}")
        if not set(self.protected_categories) <= set(self.categories):
            raise ValueError("protected_categories must be categories")
        return self


class SuggestionConfig(FrozenConfig):
    """The agent may ask for a tool or skill it does not have (docs/suggestions.md)."""

    enabled: bool = False
    # The groups of the skills directory a suggested skill can join, as relative paths
    # ("office", "data/sql"). Empty: any path inside the directory is accepted.
    skill_groups: tuple[str, ...] = ()
    max_per_run: int = Field(default=5, ge=1, le=100)

    @model_validator(mode="after")
    def validate_suggestions(self) -> SuggestionConfig:
        from .suggestions import normalize_skill_path
        if len(set(self.skill_groups)) != len(self.skill_groups):
            raise ValueError("skill_groups must be unique")
        for group in self.skill_groups:
            if group == "." or len(group) > 200 or normalize_skill_path(group, "") != group:
                raise ValueError("skill_groups are relative paths such as 'office' or 'data/sql'")
        return self


class SDKConfig(FrozenConfig):
    tool_results: ToolResultConfig = Field(default_factory=ToolResultConfig)
    archive: ArchiveConfig = Field(default_factory=ArchiveConfig)
    attachments: AttachmentConfig = Field(default_factory=AttachmentConfig)
    model_fallbacks: tuple[EndpointConfig, ...] = ()
    admission: AdmissionConfig = Field(default_factory=AdmissionConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    model: EndpointConfig = Field(default_factory=EndpointConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    notebook: NotebookConfig = Field(default_factory=NotebookConfig)
    suggestions: SuggestionConfig = Field(default_factory=SuggestionConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    async_tools: AsyncToolConfig = Field(default_factory=AsyncToolConfig)
    # Who claims and dispatches recoverable work. ``sdk`` is the standalone default;
    # set every worker serving the same host-managed partitions to ``host`` so the SDK
    # only maintains durable facts and never starts model turns or tool operations.
    execution_scheduling: Literal["sdk", "host"] = "sdk"

    @model_validator(mode="after")
    def validate_cross_section(self) -> SDKConfig:
        if self.tool_results.inline_max_chars > self.agent.max_tool_context_chars:
            raise ValueError("tool_results.inline_max_chars cannot exceed agent.max_tool_context_chars")
        if self.tool_results.page_max_chars + 1024 > self.agent.max_tool_context_chars:
            raise ValueError("tool_results.page_max_chars must leave room for the page header")
        # A full round of parallel-safe calls must always fit the per-conversation
        # capacity, otherwise a legitimate response would be refused mid-round.
        if (self.async_tools.max_running_jobs_per_conversation
                < self.agent.max_tool_calls_per_response):
            raise ValueError(
                "async_tools.max_running_jobs_per_conversation must be at least "
                "agent.max_tool_calls_per_response so one round can run")
        return self

    @classmethod
    def from_env(cls) -> SDKConfig:
        """Environment values are read only when explicitly requested, not at import time."""
        key = os.getenv("MODEL_API_KEY")
        embed_key = os.getenv("EMBEDDING_API_KEY")
        result_values: dict[str, Any] = {}
        for name in ToolResultConfig.model_fields:
            raw = os.getenv("TOOL_RESULTS_" + name.upper())
            if raw is not None and raw.strip():
                result_values[name] = json.loads(raw) if name == "summary_endpoint" else raw
        return cls(
            tool_results=ToolResultConfig.model_validate(result_values),
            model_fallbacks=tuple(EndpointConfig.model_validate(value) for value in
                json.loads(os.getenv("MODEL_FALLBACKS_JSON", "[]"))),
            admission=AdmissionConfig(
                redis_url=SecretStr(os.environ["ADMISSION_REDIS_URL"]) if os.getenv("ADMISSION_REDIS_URL") else None,
                namespace=os.getenv("ADMISSION_NAMESPACE", "perennial:admission"),
                busy_threshold_seconds=float(os.getenv("ADMISSION_BUSY_THRESHOLD_SECONDS", "120")),
                rate_limit_requeues=int(os.getenv("ADMISSION_RATE_LIMIT_REQUEUES", "3")),
                fair_by_owner=(
                    os.getenv("ADMISSION_FAIR_BY_OWNER", "true").lower() == "true")),
            archive=ArchiveConfig(enabled=os.getenv("ARCHIVE_ENABLED", "true").lower() == "true",
                                  directory=os.getenv("ARCHIVE_DIRECTORY", "./archive"),
                                  cold_after_days=float(os.getenv("ARCHIVE_COLD_AFTER_DAYS", "30"))),
            attachments=AttachmentConfig(
                enabled=os.getenv("ATTACHMENTS_ENABLED", "true").lower() == "true",
                directory=os.getenv("ATTACHMENTS_DIRECTORY", "./attachments"),
                max_bytes_per_file=_env_int("ATTACHMENTS_MAX_BYTES_PER_FILE", 100 * 1024 * 1024),
                max_files_per_message=_env_int("ATTACHMENTS_MAX_FILES_PER_MESSAGE", 8),
                max_bytes_per_message=_env_int(
                    "ATTACHMENTS_MAX_BYTES_PER_MESSAGE", 100 * 1024 * 1024),
                max_text_chars=_env_int("ATTACHMENTS_MAX_TEXT_CHARS", 200_000),
                max_total_bytes_per_owner=_optional_env_int(
                    "ATTACHMENTS_MAX_TOTAL_BYTES_PER_OWNER"),
                note_max_chars=_env_int("ATTACHMENTS_NOTE_MAX_CHARS", 2000),
                pending_grace_seconds=float(
                    os.getenv("ATTACHMENTS_PENDING_GRACE_SECONDS", str(6 * 3600))),
                handler_timeout_seconds=float(
                    os.getenv("ATTACHMENTS_HANDLER_TIMEOUT_SECONDS", "30")),
                handler_max_attempts=_env_int("ATTACHMENTS_HANDLER_MAX_ATTEMPTS", 3),
            ),
            database=DatabaseConfig(
                url=os.getenv("DATABASE_URL", DatabaseConfig().url),
                workers=int(os.getenv("DATABASE_WORKERS", "8")),
                auto_migrate=os.getenv("AUTO_MIGRATE", "false").lower() == "true",
                connect_timeout_seconds=float(
                    os.getenv("DATABASE_CONNECT_TIMEOUT_SECONDS", "10")),
                statement_timeout_seconds=float(
                    os.getenv("DATABASE_STATEMENT_TIMEOUT_SECONDS", "30")),
            ),
            model=EndpointConfig(
                queue_key=os.getenv("MODEL_QUEUE_KEY") or None,
                rpm=_optional_env_int("MODEL_RPM"), tpm=_optional_env_int("MODEL_TPM"), rpd=_optional_env_int("MODEL_RPD"),
                base_url=os.getenv("MODEL_BASE_URL", "http://127.0.0.1:8000/v1"),
                model=os.getenv("MODEL_NAME", "local-model"),
                api_key=SecretStr(key) if key else None,
                api_style=os.getenv("MODEL_API_STYLE", "chat"),  # type: ignore[arg-type]
                synthetic_tool_calls=os.getenv("MODEL_SYNTHETIC_TOOL_CALLS", "auto"),  # type: ignore[arg-type]
                input_modalities=frozenset(_env_list("MODEL_INPUT_MODALITIES", "text")),
            ),
            embedding=EmbeddingConfig(
                queue_key=os.getenv("EMBEDDING_QUEUE_KEY") or None,
                rpm=_optional_env_int("EMBEDDING_RPM"), tpm=_optional_env_int("EMBEDDING_TPM"), rpd=_optional_env_int("EMBEDDING_RPD"),
                base_url=os.getenv("EMBEDDING_BASE_URL", os.getenv("MODEL_BASE_URL", "http://127.0.0.1:8000/v1")),
                model=os.getenv("EMBEDDING_MODEL", "local-embedding-model"),
                dimensions=int(os.getenv("EMBEDDING_DIMENSIONS", "768")),
                revision=os.getenv("EMBEDDING_REVISION", "1"),
                api_key=SecretStr(embed_key) if embed_key else None,
            ),
            memory=MemoryConfig(
                enabled=os.getenv("MEMORY_ENABLED", "true").lower() == "true",
                qdrant_url=os.getenv("QDRANT_URL", "http://127.0.0.1:6333"),
                qdrant_api_key=SecretStr(os.environ["QDRANT_API_KEY"]) if os.getenv("QDRANT_API_KEY") else None,
                collection=os.getenv("QDRANT_COLLECTION", "agent_history_v1"),
                embedding_workers=int(os.getenv("EMBEDDING_WORKERS", "2")),
                max_chunks_per_conversation=int(os.getenv("HISTORY_MAX_CHUNKS", "1000")),
                # The chunking profile is part of the index fingerprint. Every process
                # that opens the same collection must derive the same values, including
                # operational CLIs, so they are configurable from the environment and
                # not only through the in-process config object.
                chunk_chars=int(os.getenv("HISTORY_CHUNK_CHARS", "2400")),
                overlap_chars=int(os.getenv("HISTORY_OVERLAP_CHARS", "240")),
                # Default for new conversations; an env-only process (the operational
                # CLI) must agree with the service about whether retrieval is on.
                history_search=(os.getenv("MEMORY_HISTORY_SEARCH", "true").lower() == "true"
                                and os.getenv("MEMORY_ENABLED", "true").lower() == "true"),
            ),
            agent=AgentConfig(
                context_window=_env_int("MODEL_CONTEXT_WINDOW", 32768),
                max_output_tokens=_env_int("MODEL_OUTPUT_TOKENS", 4096),
                summary_output_tokens=_env_int("SUMMARY_OUTPUT_TOKENS", 4096),
                max_stalled_responses=int(os.getenv("AGENT_MAX_STALLED_RESPONSES", "8")),
                max_truncated_responses=int(
                    os.getenv("AGENT_MAX_TRUNCATED_RESPONSES", "3")),
                # Recovery policy must be visible to every process: the operational CLI
                # reports the same targets the service acts on, and a second service
                # instance must not learn a different floor for the same endpoint.
                context_recovery_attempts=_env_int(
                    "AGENT_CONTEXT_RECOVERY_ATTEMPTS", 4),
                context_recovery_ratio=float(
                    os.getenv("AGENT_CONTEXT_RECOVERY_RATIO", "0.75")),
                context_recovery_min_input_tokens=_env_int(
                    "AGENT_CONTEXT_MIN_INPUT_TOKENS", 512),
                context_recovery_floor_tokens=_env_int(
                    "AGENT_CONTEXT_FLOOR_TOKENS", 2048),
                context_recovery_memory_seconds=float(
                    os.getenv("AGENT_CONTEXT_MEMORY_SECONDS", "3600")),
                context_recovery_min_tool_chars=_env_int(
                    "AGENT_CONTEXT_MIN_TOOL_CHARS", 512),
                context_recovery_min_output_tokens=_env_int(
                    "AGENT_CONTEXT_MIN_OUTPUT_TOKENS", 256),
                skills_directory=os.getenv("SKILLS_DIRECTORY", "/skills"),
            ),
            async_tools=AsyncToolConfig(
                enabled=os.getenv("ASYNC_TOOLS_ENABLED", "true").lower() == "true",
                foreground_yield_after_seconds=float(
                    os.getenv("ASYNC_FOREGROUND_YIELD_SECONDS", "30")),
                default_delivery=os.getenv("ASYNC_DEFAULT_DELIVERY", "automatic"),  # type: ignore[arg-type]
                fork_delivery=os.getenv("ASYNC_FORK_DELIVERY", "origin"),  # type: ignore[arg-type]
                handoff_mode=os.getenv("ASYNC_HANDOFF_MODE", "detached"),  # type: ignore[arg-type]
                model_modes=_env_list("ASYNC_MODEL_MODES", "foreground,detached"),
                execution_timeout_seconds=float(os.getenv("ASYNC_EXECUTION_TIMEOUT_SECONDS", "3600")),
                max_running_jobs_per_conversation=int(
                    os.getenv("ASYNC_MAX_RUNNING_PER_CONVERSATION", "16")),
                wait_default_seconds=float(os.getenv("ASYNC_WAIT_DEFAULT_SECONDS", "30")),
                wait_max_seconds=float(os.getenv("ASYNC_WAIT_MAX_SECONDS", "60")),
                # Retention policy must be visible to every process, including the
                # operational CLI; otherwise `manage jobs cleanup` silently applies a
                # different window than the running service.
                retrieved_retention_seconds=float(
                    os.getenv("ASYNC_RETRIEVED_RETENTION_SECONDS", str(7 * 86400))),
                archived_retention_seconds=float(
                    os.getenv("ASYNC_ARCHIVED_RETENTION_SECONDS", str(30 * 86400))),
                cleanup_batch_size=int(os.getenv("ASYNC_CLEANUP_BATCH_SIZE", "100")),
                # Operational controls that must match between the CLI and the service.
                max_queued_jobs=int(os.getenv("ASYNC_MAX_QUEUED_JOBS", "128")),
                result_preview_chars=int(os.getenv("ASYNC_RESULT_PREVIEW_CHARS", "12000")),
                max_retained_jobs_per_conversation=int(
                    os.getenv("ASYNC_MAX_RETAINED_JOBS", "10000")),
                unread_grace_turns=int(os.getenv("ASYNC_UNREAD_GRACE_TURNS", "2")),
                scheduler_poll_seconds=float(os.getenv("ASYNC_SCHEDULER_POLL_SECONDS", "1")),
                reconcile_interval_seconds=float(
                    os.getenv("ASYNC_RECONCILE_INTERVAL_SECONDS", "30")),
                max_concurrent_resumes=int(os.getenv("ASYNC_MAX_CONCURRENT_RESUMES", "4")),
                heartbeat_seconds=float(os.getenv("ASYNC_HEARTBEAT_SECONDS", "5")),
                shutdown_grace_seconds=float(os.getenv("ASYNC_SHUTDOWN_GRACE_SECONDS", "10")),
                cancel_confirm_seconds=float(
                    os.getenv("ASYNC_CANCEL_CONFIRM_SECONDS", "5")),
                expose_job_tools=os.getenv("ASYNC_EXPOSE_JOB_TOOLS", "true").lower() == "true",
                allow_model_cancel=os.getenv("ASYNC_ALLOW_MODEL_CANCEL", "true").lower() == "true",
            ),
        )
