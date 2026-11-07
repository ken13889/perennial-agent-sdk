from __future__ import annotations

import hashlib
import os
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator


class FrozenConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class EndpointConfig(FrozenConfig):
    base_url: str = "http://127.0.0.1:8000/v1"
    model: str = "local-model"
    api_key: SecretStr | None = None
    timeout_seconds: float = Field(default=120, gt=0)
    retries: int = Field(default=3, ge=0, le=10)
    retry_base_seconds: float = Field(default=0.25, ge=0)
    extra_body: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_endpoint(self) -> EndpointConfig:
        parsed = urlparse(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username:
            raise ValueError("base_url must be an HTTP(S) URL without embedded credentials")
        forbidden = {"messages", "tools", "tool_choice", "stream", "model", "max_completion_tokens", "input"}
        if forbidden.intersection(self.extra_body):
            raise ValueError("extra_body cannot override SDK-controlled request fields")
        return self


class EmbeddingConfig(EndpointConfig):
    model: str = "local-embedding-model"
    dimensions: int = Field(default=768, gt=0)
    revision: str = "1"
    timeout_seconds: float = Field(default=45, gt=0)

    @property
    def vector_name(self) -> str:
        identity = f"{self.model}:{self.revision}:{self.dimensions}"
        return "dense_" + hashlib.sha256(identity.encode()).hexdigest()[:12]


class DatabaseConfig(FrozenConfig):
    url: str = "postgresql+psycopg://agent:agent@127.0.0.1:5432/agent"
    workers: int = Field(default=8, ge=1, le=128)
    auto_migrate: bool = False


class MemoryConfig(FrozenConfig):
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
        return self


class AsyncToolConfig(FrozenConfig):
    """Settings for supervised tool/skill execution.

    Disabled by default: the legacy four-tool behaviour is preserved exactly.
    """

    enabled: bool = False
    # Not model-facing. It bounds how long a foreground call waits before the call is
    # answered with a job handle; it never cancels or restarts the execution.
    foreground_yield_after_seconds: float = Field(default=30, gt=0)
    default_delivery: Literal["automatic", "notifications", "manual"] = "automatic"
    execution_timeout_seconds: float = Field(default=3600, gt=0)
    max_running_jobs: int = Field(default=16, ge=1)
    max_running_jobs_per_conversation: int = Field(default=4, ge=1)
    max_queued_jobs: int = Field(default=128, ge=1)
    wait_default_seconds: float = Field(default=30, gt=0)
    wait_max_seconds: float = Field(default=60, gt=0)
    result_preview_chars: int = Field(default=12000, ge=256)
    # The operational copy is authoritative. An oversized result is stored in full and
    # reported honestly rather than silently replaced, so this bound throttles *growth*
    # (new work is refused) instead of truncating existing output.
    max_result_bytes: int = Field(default=1_000_000, ge=1024)
    max_retained_result_bytes: int = Field(default=256_000_000, ge=1024)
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
    expose_job_tools: bool = True
    allow_model_cancel: bool = True
    allow_model_cleanup: bool = True
    heartbeat_seconds: float = Field(default=5, gt=0)

    @model_validator(mode="after")
    def validate_async(self) -> AsyncToolConfig:
        if self.max_result_bytes > self.max_retained_result_bytes:
            raise ValueError("max_result_bytes cannot exceed max_retained_result_bytes")
        if self.wait_default_seconds > self.wait_max_seconds:
            raise ValueError("wait_default_seconds cannot exceed wait_max_seconds")
        if self.max_running_jobs_per_conversation > self.max_running_jobs:
            raise ValueError("max_running_jobs_per_conversation cannot exceed max_running_jobs")
        if self.heartbeat_seconds >= self.execution_timeout_seconds:
            raise ValueError("heartbeat_seconds must be shorter than execution_timeout_seconds")
        if self.foreground_yield_after_seconds >= self.execution_timeout_seconds:
            raise ValueError(
                "foreground_yield_after_seconds must be shorter than execution_timeout_seconds"
            )
        return self

    @property
    def job_tools_enabled(self) -> bool:
        return self.enabled and self.expose_job_tools


class AgentConfig(FrozenConfig):
    context_window: int = Field(default=32768, ge=1024)
    max_output_tokens: int = Field(default=4096, ge=1)
    summary_output_tokens: int = Field(default=4096, ge=1)
    safety_tokens: int = Field(default=1024, ge=0)
    compaction_ratio: float = Field(default=0.75, gt=0, lt=1)
    max_steps: int = Field(default=100, ge=1)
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
    lease_ttl: float = Field(default=90, ge=1)
    tool_timeout_seconds: float = Field(default=300, gt=0)
    event_callback_timeout: float = Field(default=2, gt=0)
    replay_reasoning_field: Literal["reasoning_content", "reasoning"] | None = None
    skills_directory: str = "/skills"
    system_prompt: str = (
        "You are an autonomous software agent. Work toward the user's request, use tools when "
        "needed, verify results, and distinguish observations from hypotheses. "
        "Do not claim an action succeeded without a confirming tool result."
    )

    @model_validator(mode="after")
    def validate_budget(self) -> AgentConfig:
        if max(self.max_output_tokens, self.summary_output_tokens) + self.safety_tokens >= self.context_window:
            raise ValueError("Output reservation plus safety margin must be smaller than context_window")
        return self

    @property
    def input_budget(self) -> int:
        return self.context_window - self.max_output_tokens - self.safety_tokens

    @property
    def summary_input_budget(self) -> int:
        return self.context_window - self.summary_output_tokens - self.safety_tokens


class SDKConfig(FrozenConfig):
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)
    model: EndpointConfig = Field(default_factory=EndpointConfig)
    embedding: EmbeddingConfig = Field(default_factory=EmbeddingConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    async_tools: AsyncToolConfig = Field(default_factory=AsyncToolConfig)

    @classmethod
    def from_env(cls) -> SDKConfig:
        """Environment values are read only when explicitly requested, not at import time."""
        key = os.getenv("MODEL_API_KEY")
        embed_key = os.getenv("EMBEDDING_API_KEY")
        return cls(
            database=DatabaseConfig(
                url=os.getenv("DATABASE_URL", DatabaseConfig().url),
                workers=int(os.getenv("DATABASE_WORKERS", "8")),
                auto_migrate=os.getenv("AUTO_MIGRATE", "false").lower() == "true",
            ),
            model=EndpointConfig(
                base_url=os.getenv("MODEL_BASE_URL", "http://127.0.0.1:8000/v1"),
                model=os.getenv("MODEL_NAME", "local-model"),
                api_key=SecretStr(key) if key else None,
            ),
            embedding=EmbeddingConfig(
                base_url=os.getenv("EMBEDDING_BASE_URL", os.getenv("MODEL_BASE_URL", "http://127.0.0.1:8000/v1")),
                model=os.getenv("EMBEDDING_MODEL", "local-embedding-model"),
                dimensions=int(os.getenv("EMBEDDING_DIMENSIONS", "768")),
                revision=os.getenv("EMBEDDING_REVISION", "1"),
                api_key=SecretStr(embed_key) if embed_key else None,
            ),
            memory=MemoryConfig(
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
                history_search=os.getenv("MEMORY_HISTORY_SEARCH", "true").lower() == "true",
            ),
            agent=AgentConfig(
                context_window=int(os.getenv("MODEL_CONTEXT_WINDOW", "32768")),
                max_output_tokens=int(os.getenv("MODEL_OUTPUT_TOKENS", "4096")),
                summary_output_tokens=int(os.getenv("SUMMARY_OUTPUT_TOKENS", "4096")),
                max_stalled_responses=int(os.getenv("AGENT_MAX_STALLED_RESPONSES", "8")),
                max_truncated_responses=int(
                    os.getenv("AGENT_MAX_TRUNCATED_RESPONSES", "3")),
                skills_directory=os.getenv("SKILLS_DIRECTORY", "/skills"),
            ),
            async_tools=AsyncToolConfig(
                enabled=os.getenv("ASYNC_TOOLS_ENABLED", "false").lower() == "true",
                foreground_yield_after_seconds=float(
                    os.getenv("ASYNC_FOREGROUND_YIELD_SECONDS", "30")),
                default_delivery=os.getenv("ASYNC_DEFAULT_DELIVERY", "automatic"),  # type: ignore[arg-type]
                execution_timeout_seconds=float(os.getenv("ASYNC_EXECUTION_TIMEOUT_SECONDS", "3600")),
                max_running_jobs=int(os.getenv("ASYNC_MAX_RUNNING_JOBS", "16")),
                max_running_jobs_per_conversation=int(
                    os.getenv("ASYNC_MAX_RUNNING_PER_CONVERSATION", "4")),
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
                max_result_bytes=int(os.getenv("ASYNC_MAX_RESULT_BYTES", "1000000")),
                max_retained_result_bytes=int(
                    os.getenv("ASYNC_MAX_RETAINED_RESULT_BYTES", "256000000")),
                max_retained_jobs_per_conversation=int(
                    os.getenv("ASYNC_MAX_RETAINED_JOBS", "10000")),
                unread_grace_turns=int(os.getenv("ASYNC_UNREAD_GRACE_TURNS", "2")),
                scheduler_poll_seconds=float(os.getenv("ASYNC_SCHEDULER_POLL_SECONDS", "1")),
                reconcile_interval_seconds=float(
                    os.getenv("ASYNC_RECONCILE_INTERVAL_SECONDS", "30")),
                max_concurrent_resumes=int(os.getenv("ASYNC_MAX_CONCURRENT_RESUMES", "4")),
                heartbeat_seconds=float(os.getenv("ASYNC_HEARTBEAT_SECONDS", "5")),
                shutdown_grace_seconds=float(os.getenv("ASYNC_SHUTDOWN_GRACE_SECONDS", "10")),
                expose_job_tools=os.getenv("ASYNC_EXPOSE_JOB_TOOLS", "true").lower() == "true",
                allow_model_cancel=os.getenv("ASYNC_ALLOW_MODEL_CANCEL", "true").lower() == "true",
                allow_model_cleanup=(
                    os.getenv("ASYNC_ALLOW_MODEL_CLEANUP", "true").lower() == "true"),
            ),
        )
