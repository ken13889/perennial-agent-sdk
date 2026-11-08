"""Schema version 8. All IDs exposed to the model are conversation-local integers.

Version 2 added supervised tool execution (job records, delivery ranges, a durable
completion outbox, per-conversation pending work). Version 5 adds the per-conversation
`history_search` toggle: a conversation that opts out never indexes its history and is
never offered the history tools, which removes the BM25/embedding cost from its
compaction path. Version 6 adds `context_checkpoints`: the effective capacity a
conversation learned from real endpoint rejections, plus the request/usage metadata
needed to rebuild a recovery decision after a restart. Version 8 widens
`async_jobs.remote_operation_id` so an opaque backend handle round-trips exactly, and
adds `async_jobs.identity_hash`: the immutable identity (tool/skill, backend, handler
version, argument contract) a job was authorized with, which recovery must match. The
immutable transcript stays the source of truth; a checkpoint stores no prompt text.
Every step is additive, so older databases upgrade in place.
"""
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Column,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
)

SCHEMA_VERSION = 8
metadata = MetaData()
versions = Table("schema_versions", metadata, Column("version", Integer, primary_key=True))
conversations = Table(
    "conversations", metadata,
    Column("id", String(128), primary_key=True),
    Column("system_prompt", Text, nullable=False),
    Column("next_message_id", BigInteger, nullable=False, default=1),
    Column("next_event_id", BigInteger, nullable=False, default=1),
    Column("summary_until", BigInteger, nullable=False, default=0),
    Column("summary_id", String(36)),
    Column("active_run_id", String(36)),
    Column("status", String(40), nullable=False, default="idle"),
    # Whether this conversation indexes its history for BM25/embedding retrieval.
    # Disabling it removes the history tools from the model's registry and skips the
    # indexing work entirely, which is the expensive part of compaction. The value is
    # durable because the persisted system prompt and the tool list must agree.
    Column("history_search", Boolean, nullable=False, default=True),
    Column("created_at", Float, nullable=False),
)
leases = Table(
    "leases", metadata,
    Column("resource", String(180), primary_key=True),
    Column("owner", String(36), nullable=False),
    Column("fence", BigInteger, nullable=False),
    Column("expires_at", Float, nullable=False),
)
runs = Table(
    "runs", metadata,
    Column("id", String(36), primary_key=True),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("request_id", String(128), nullable=False),
    Column("input_hash", String(64), nullable=False),
    Column("status", String(40), nullable=False),
    Column("input_message_id", BigInteger),
    Column("final_message_id", BigInteger),
    Column("steps", Integer, nullable=False, default=0),
    Column("reason", String(100)),
    Column("created_at", Float, nullable=False),
    UniqueConstraint("conversation_id", "request_id", name="uq_run_request"),
)
messages = Table(
    "messages", metadata,
    Column("conversation_id", ForeignKey("conversations.id"), primary_key=True),
    Column("id", BigInteger, primary_key=True),
    Column("run_id", ForeignKey("runs.id")),
    Column("role", String(16), nullable=False),
    Column("finish_reason", String(30)),
    Column("content", Text, nullable=False),
    Column("reasoning", Text, nullable=False),
    Column("tool_calls", JSON, nullable=False),
    Column("tool_call_id", String(256)),
    Column("name", String(256)),
    Column("raw", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
)
events = Table(
    "events", metadata,
    Column("conversation_id", ForeignKey("conversations.id"), primary_key=True),
    Column("id", BigInteger, primary_key=True),
    Column("run_id", String(36)),
    Column("kind", String(60), nullable=False),
    Column("data", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
)
summary_attempts = Table(
    "summary_attempts", metadata,
    Column("id", String(36), primary_key=True),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("run_id", String(36), nullable=False),
    Column("through_id", BigInteger, nullable=False),
    Column("mode", String(16), nullable=False),
    Column("raw", JSON, nullable=False),
    Column("error", String(100)),
    Column("elapsed_ms", Integer, nullable=False),
    Column("created_at", Float, nullable=False),
)
summaries = Table(
    "summaries", metadata,
    Column("id", String(36), primary_key=True),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("through_id", BigInteger, nullable=False),
    Column("previous_id", String(36)),
    Column("attempt_id", ForeignKey("summary_attempts.id"), nullable=False),
    Column("text", Text, nullable=False),
    Column("created_at", Float, nullable=False),
)
tool_executions = Table(
    "tool_executions", metadata,
    Column("key", String(64), primary_key=True),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("run_id", ForeignKey("runs.id"), nullable=False),
    Column("assistant_message_id", BigInteger, nullable=False),
    Column("ordinal", Integer, nullable=False),
    Column("call_id", String(256), nullable=False),
    Column("name", String(256), nullable=False),
    Column("arguments", Text, nullable=False),
    Column("status", String(24), nullable=False),
    Column("result_message_id", BigInteger),
    Column("job_anchor", JSON),
    Column("error_type", String(100)),
    Column("attempts", Integer, nullable=False, default=0),
    ForeignKeyConstraint(["conversation_id", "assistant_message_id"], ["messages.conversation_id", "messages.id"]),
    UniqueConstraint("conversation_id", "assistant_message_id", "call_id", name="uq_tool_call"),
)
chunks = Table(
    "history_chunks", metadata,
    Column("id", String(36), primary_key=True),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("message_id", BigInteger, nullable=False),
    Column("channel", String(24), nullable=False),
    Column("ordinal", Integer, nullable=False),
    Column("start_char", Integer, nullable=False),
    Column("end_char", Integer, nullable=False),
    Column("text", Text, nullable=False),
    Column("active", Boolean, nullable=False, default=True),
    Column("lexical_ready", Boolean, nullable=False, default=False),
    Column("dense_ready", Boolean, nullable=False, default=False),
    ForeignKeyConstraint(["conversation_id", "message_id"], ["messages.conversation_id", "messages.id"]),
)
embedding_jobs = Table(
    "embedding_jobs", metadata,
    Column("chunk_id", ForeignKey("history_chunks.id", ondelete="CASCADE"), primary_key=True),
    Column("state", String(24), nullable=False, default="pending"),
    Column("owner", String(36)),
    Column("generation", Integer, nullable=False, default=0),
    Column("attempts", Integer, nullable=False, default=0),
    Column("lease_until", Float, nullable=False, default=0),
    Column("retry_at", Float, nullable=False, default=0),
    Column("last_error", String(100)),
)
Index("ix_chunks_retention", chunks.c.conversation_id, chunks.c.active, chunks.c.message_id, chunks.c.ordinal)
Index("ix_jobs_claim", embedding_jobs.c.state, embedding_jobs.c.retry_at, embedding_jobs.c.lease_until)
Index("ix_tools_pending", tool_executions.c.run_id, tool_executions.c.status)
Index("ix_summaries_conversation", summaries.c.conversation_id, summaries.c.through_id)
index_profiles = Table(
    "index_profiles", metadata,
    Column("collection", String(100), primary_key=True),
    Column("fingerprint", String(64), nullable=False),
)

# --- v2: supervised tool execution -------------------------------------- #
# One row per eligible external invocation, foreground or background. Only
# background-visible rows appear in the model-facing job list.
async_jobs = Table(
    "async_jobs", metadata,
    Column("id", String(36), primary_key=True),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("run_id", String(36), nullable=False),
    Column("execution_key", String(64), nullable=False),
    Column("tool_name", String(256), nullable=False),
    Column("skill_name", String(256)),
    Column("backend", String(120), nullable=False, default="inprocess"),
    Column("handler_version", String(64), nullable=False, default="1"),
    Column("arguments", JSON, nullable=False),
    Column("requested_mode", String(16), nullable=False),
    Column("background_visible", Boolean, nullable=False, default=False),
    Column("background_reason", String(48)),
    Column("state", String(24), nullable=False, default="queued"),
    Column("state_revision", Integer, nullable=False, default=1),
    Column("generation", Integer, nullable=False, default=1),
    Column("owner", String(36)),
    Column("lease_until", Float, nullable=False, default=0),
    Column("heartbeat_at", Float, nullable=False, default=0),
    Column("attempts", Integer, nullable=False, default=0),
    # The requested execution budget. `deadline_at` is derived from it at dispatch, not
    # at registration, so time spent queued does not consume the execution budget.
    Column("timeout_seconds", Float),
    Column("deadline_at", Float),
    Column("created_at", Float, nullable=False),
    Column("started_at", Float),
    Column("finished_at", Float),
    # Opaque backend identity. It is deliberately *not* length-bounded to the SQL type's
    # historical 256 characters: truncating an opaque handle silently addressed a
    # different (or nonexistent) operation after a restart.
    Column("remote_operation_id", Text),
    # Digest of the authorized execution identity (tool/skill, backend, handler version,
    # argument contract). Recovery refuses to run a different identity.
    Column("identity_hash", String(64)),
    # Fencing token for the current claim. Every terminal/progress/lease write must
    # match it, so a stale claimant cannot overwrite a successor's outcome.
    Column("claim_generation", Integer, nullable=False, default=0),
    Column("progress", JSON, nullable=False),
    Column("progress_revision", Integer, nullable=False, default=0),
    Column("cancel_requested_at", Float),
    Column("cancel_reason", String(200)),
    Column("cancel_confirmed_at", Float),
    Column("awaiting_detail", String(200)),
    Column("error_type", String(100)),
    Column("side_effects_certain", Boolean, nullable=False, default=True),
    Column("result", Text),
    Column("result_bytes", Integer, nullable=False, default=0),
    Column("result_revision", Integer, nullable=False, default=0),
    Column("is_error", Boolean, nullable=False, default=False),
    Column("result_digest", String(64)),
    Column("transcript_message_id", BigInteger),
    # True when the operational copy is shorter than the authoritative output. Never set
    # silently: an oversized result keeps its full text and reports this explicitly.
    Column("result_truncated", Boolean, nullable=False, default=False),
    Column("retrieved_at", Float),
    Column("retrieved_revision", Integer, nullable=False, default=0),
    Column("archived_at", Float),
    Column("purge_after", Float),
    Column("archive_revision", Integer, nullable=False, default=0),
    UniqueConstraint("conversation_id", "execution_key", name="uq_async_job_execution"),
    ForeignKeyConstraint(["conversation_id", "transcript_message_id"],
                         ["messages.conversation_id", "messages.id"]),
)
Index("ix_async_job_scope", async_jobs.c.conversation_id, async_jobs.c.archived_at,
      async_jobs.c.created_at, async_jobs.c.id)
Index("ix_async_job_claim", async_jobs.c.state, async_jobs.c.lease_until, async_jobs.c.created_at)
Index("ix_async_job_retention", async_jobs.c.conversation_id, async_jobs.c.state,
      async_jobs.c.retrieved_at)
Index("ix_async_job_purge", async_jobs.c.archived_at, async_jobs.c.purge_after)

# Which ranges of a result were materialized into the transcript and which were
# actually returned to a durable model response.
async_job_deliveries = Table(
    "async_job_deliveries", metadata,
    Column("id", String(36), primary_key=True),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("job_id", ForeignKey("async_jobs.id", ondelete="CASCADE"), nullable=False),
    Column("result_revision", Integer, nullable=False),
    Column("kind", String(24), nullable=False),
    Column("start_char", Integer, nullable=False, default=0),
    Column("end_char", Integer, nullable=False, default=0),
    Column("delivery_key", String(128), nullable=False),
    Column("message_id", BigInteger),
    Column("materialized_at", Float),
    Column("retrieved_at", Float),
    Column("model_request_message_id", BigInteger),
    Column("request_id", String(64)),
    Column("content_start", Integer),
    Column("encoding", String(16), nullable=False, default="plain"),
    UniqueConstraint("job_id", "delivery_key", name="uq_job_delivery_key"),
    ForeignKeyConstraint(["conversation_id", "message_id"],
                         ["messages.conversation_id", "messages.id"]),
)

# Durable completion/state events. Written in the same transaction as the outcome so
# a crash before notification cannot lose the wakeup.
async_job_outbox = Table(
    "async_job_outbox", metadata,
    Column("id", String(36), primary_key=True),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("job_id", ForeignKey("async_jobs.id", ondelete="CASCADE"), nullable=False),
    Column("revision", Integer, nullable=False),
    Column("event_kind", String(48), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("claim_generation", Integer, nullable=False, default=0),
    Column("attempts", Integer, nullable=False, default=0),
    Column("retry_at", Float, nullable=False, default=0),
    Column("published_at", Float),
    Column("created_at", Float, nullable=False),
    UniqueConstraint("job_id", "revision", "event_kind", name="uq_job_outbox_event"),
    Column("owner", String(36)),
    Column("event_id", BigInteger),
)

# Coalesced per-conversation wakeup intent. Revisions only ever increase.
conversation_work = Table(
    "conversation_work", metadata,
    Column("conversation_id", ForeignKey("conversations.id"), primary_key=True),
    Column("pending_revision", Integer, nullable=False, default=0),
    Column("handled_revision", Integer, nullable=False, default=0),
    Column("eligible_run_id", String(36)),
    Column("claim_generation", Integer, nullable=False, default=0),
    Column("claim_until", Float, nullable=False, default=0),
    Column("attempts", Integer, nullable=False, default=0),
    Column("retry_at", Float, nullable=False, default=0),
    Column("updated_at", Float, nullable=False, default=0),
)
Index("ix_conversation_work_pending", conversation_work.c.pending_revision,
      conversation_work.c.handled_revision, conversation_work.c.retry_at)

# Run-scoped async state. A separate table instead of adding columns to `runs` keeps
# the v1 -> v2 migration purely additive (CREATE TABLE only) on both engines.
run_async_state = Table(
    "run_async_state", metadata,
    Column("run_id", ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True),
    Column("waiting_reason", String(64)),
    Column("draft_message_id", BigInteger),
    Column("required_jobs", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    ForeignKeyConstraint(["run_id"], ["runs.id"]),
)

# Exact result ranges in a submitted prompt. Response and retrieval commit together.
model_requests = Table(
    "model_requests", metadata,
    Column("id", String(36), primary_key=True),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("run_id", ForeignKey("runs.id"), nullable=False),
    Column("coverage", JSON, nullable=False),
    Column("response_message_id", BigInteger),
    Column("created_at", Float, nullable=False),
)

# Learned request capacity, per conversation, endpoint profile and request kind. The
# configured window is a claim; this row is what actual rejections taught the runtime.
# It deliberately stores no prompt text: the transcript and `model_requests` already own
# that, and copying every prompt into another unbounded table would be a new retention
# problem rather than a recovery feature.
context_checkpoints = Table(
    "context_checkpoints", metadata,
    Column("conversation_id", ForeignKey("conversations.id"), primary_key=True),
    Column("profile_key", String(32), primary_key=True),
    Column("kind", String(16), primary_key=True),
    Column("window", Integer, nullable=False),
    Column("overflowed", Boolean, nullable=False, default=False),
    Column("observations", Integer, nullable=False, default=0),
    Column("estimated_input", Integer, nullable=False, default=0),
    Column("requested_output", Integer, nullable=False, default=0),
    Column("summary_id", String(36)),
    Column("summary_through", BigInteger, nullable=False, default=0),
    Column("usage", JSON, nullable=False),
    Column("updated_at", Float, nullable=False),
)
