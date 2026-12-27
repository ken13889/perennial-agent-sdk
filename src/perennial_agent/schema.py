"""Current schema. All IDs exposed to the model are conversation-local integers.

The immutable transcript is the source of truth. Operational tables cover supervised
execution (jobs, delivery ranges, a durable outbox, per-conversation work), the
per-conversation `history_search` toggle, learned context capacity, and the immutable
execution identity (tool/skill, backend, handler version, argument contract) that a
job was authorized with. Every schema change bumps migrations.HEAD and adds one in-place upgrade step.
"""
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    MetaData,
    Numeric,
    String,
    Table,
    Text,
    UniqueConstraint,
    text,
)

metadata = MetaData()
schema_revision = Table("sdk_schema_revision", metadata,
    Column("id", Integer, primary_key=True),
    Column("revision", Integer, nullable=False),
    CheckConstraint("id = 1", name="ck_schema_revision_singleton"))
sdk_state = Table("sdk_state", metadata,
    Column("id", Integer, primary_key=True),
    Column("feed_epoch", String(36), nullable=False),
    Column("infrastructure", String(64)),
    # When every stored blob was sealed (blobcrypt). NULL after an upgrade until
    # `manage seal-blobs` has encrypted the blobs written by earlier revisions.
    Column("blobs_sealed_at", Float),
    # When the beats of history archived before revision 26 were written. NULL after an
    # upgrade until `manage migrate-history` has run.
    Column("history_migrated_at", Float),
    CheckConstraint("id = 1", name="ck_sdk_state_singleton"))
partition_profiles = Table("partition_profiles", metadata,
    Column("partition_key", String(134), primary_key=True),
    Column("fingerprint", String(64), nullable=False))
conversations = Table(
    "conversations", metadata,
    Column("id", String(128), primary_key=True),
    Column("owner_id", String(128), nullable=False),
    Column("system_prompt", Text, nullable=False),
    Column("partition", String(128)),
    Column("profile_fingerprint", String(64)),
    Column("next_request_seq", BigInteger, nullable=False, default=1, server_default=text("1")),
    # Shared-history branching. A child conversation points at the ancestor that owns
    # message `parent_until`; it stores none of that history itself.
    Column("parent_id", ForeignKey("conversations.id")),
    Column("parent_until", BigInteger, nullable=False, default=0),
    # Client-supplied key/value pairs surfaced by the Conversations API.
    Column("metadata", JSON),
    # The timeline that holds this conversation's history: user turns and answers as
    # beats, run detail as run items. Positions (seq) count both.
    Column("timeline_id", String(128), nullable=False),
    Column("next_event_id", BigInteger, nullable=False, default=1),
    Column("summary_until", BigInteger, nullable=False, default=0),
    Column("archived_until", BigInteger, nullable=False, default=0),
    Column("events_archived_until", BigInteger, nullable=False, default=0),
    Column("archive_namespace", String(36), nullable=False, default=lambda: __import__("uuid").uuid4().hex),
    Column("summary_id", String(36)),
    Column("active_run_id", String(36)),
    Column("status", String(40), nullable=False, default="idle"),
    # Whether this conversation indexes its history for BM25/embedding retrieval.
    # Disabling it removes the history tools from the model's registry and skips the
    # indexing work entirely, which is the expensive part of compaction. The value is
    # durable because the persisted system prompt and the tool list must agree.
    Column("history_search", Boolean, nullable=False, default=True),
    # Trusted execution context (agent/project/sandbox identity). It comes from the
    # application's authenticated configuration, never from model output, and is
    # persisted so a different worker resumes the conversation with the same identity.
    Column("context", JSON),
    # Per-conversation signal sequence. Allocated in SQL so concurrent submissions
    # cannot receive the same number.
    Column("next_signal_id", BigInteger, nullable=False, default=1),
    Column("created_at", Float, nullable=False),
)
Index("ix_conversations_partition", conversations.c.partition, conversations.c.profile_fingerprint)
Index("ix_conversations_owner_created", conversations.c.owner_id, conversations.c.created_at)
files = Table(
    "files", metadata,
    Column("id", String(64), primary_key=True),
    Column("owner_id", String(128), nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("key", String(256), nullable=False),
    Column("byte_size", BigInteger, nullable=False),
    Column("media_type", String(128), nullable=False),
    Column("filename", String(200)),
    Column("kind", String(16), nullable=False),
    Column("purpose", String(32), nullable=False),
    # A row is inserted `pending` in a short transaction, its blob is written outside
    # any transaction, and a second short transaction marks it `ready`. Only a ready row
    # is visible to the Files API, FileRef resolution and rendering. A pending row still
    # counts as a blob reference, so cleanup cannot remove a blob an in-flight upload is
    # about to use; a pending row left behind by a crash is collected after a grace
    # period.
    Column("state", String(10), nullable=False),
    Column("created_at", Float, nullable=False),
)
Index("ix_files_owner_created", files.c.owner_id, files.c.created_at, files.c.id)
Index("ix_files_key", files.c.key)
Index("ix_files_state_created", files.c.state, files.c.created_at)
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
    Column("correlation_id", String(128)),
    # Durable control intent. A request is recorded first and applied by the runner at
    # its next safe boundary, so neither suspension nor cancellation can discard an
    # in-flight model response or tool call.
    Column("suspend_requested_at", Float),
    Column("suspend_reason", String(200)),
    Column("cancel_requested_at", Float),
    Column("cancel_acknowledged_at", Float),
    Column("cancel_reason", String(200)),
    Column("started_at", Float),
    Column("updated_at", Float),
    Column("created_at", Float, nullable=False),
    # The host's cost-attribution path of this run's usage (usage.py); "" when unassigned.
    Column("project", String(200), nullable=False, default=""),
    UniqueConstraint("conversation_id", "request_id", name="uq_run_request"),
)
Index("ix_runs_attention", runs.c.status, runs.c.updated_at, runs.c.id)
attachments = Table(
    "attachments", metadata,
    Column("conversation_id", ForeignKey("conversations.id"), primary_key=True),
    Column("file_id", ForeignKey("files.id"), primary_key=True),
    # Text the model is told about a file it cannot view natively. NULL means the
    # default notice is used. Only ever written by the attachment handler.
    Column("note", Text),
    # True once the handler has produced an answer. A handler that returns None is
    # an answer, not a failure, so it must not be retried.
    Column("note_answered", Boolean, nullable=False, default=False),
    Column("note_attempts", Integer, nullable=False, default=0),
    Column("created_at", Float, nullable=False),
)
Index("ix_attachments_file", attachments.c.file_id)
events = Table(
    "events", metadata,
    Column("conversation_id", ForeignKey("conversations.id"), primary_key=True),
    Column("id", BigInteger, primary_key=True),
    Column("run_id", String(36)),
    Column("kind", String(60), nullable=False),
    Column("data", JSON, nullable=False),
    Column("created_at", Float, nullable=False),
    # Stable, globally unique event identity for idempotent downstream consumption. The
    # per-conversation `id` is the replay cursor; `uid` is what a consumer deduplicates.
    Column("uid", String(40), nullable=False, unique=True),
    Column("correlation_id", String(128)),
    Column("causation_id", String(64)),
    Column("actor_id", String(256)),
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
    # The model's reason for the call (steps.py), taken out of the arguments.
    Column("step_reason", String(120)),
    Column("status", String(24), nullable=False),
    Column("result_message_id", BigInteger),
    Column("job_anchor", JSON),
    Column("error_type", String(100)),
    Column("attempts", Integer, nullable=False, default=0),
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
    # The job's short name for the model within its conversation (see shortcodes).
    Column("code", String(12), nullable=False),
    Column("run_id", String(36), nullable=False),
    Column("execution_key", String(64), nullable=False),
    Column("tool_name", String(256), nullable=False),
    Column("skill_name", String(256)),
    Column("backend", String(120), nullable=False, default="inprocess"),
    Column("handler_version", String(64), nullable=False, default="1"),
    Column("arguments", JSON, nullable=False),
    Column("requested_mode", String(16), nullable=False),
    # Where a detached job's result goes when its conversation was forked after the
    # call: ``origin`` or ``follow`` (also every fork whose history holds the call).
    Column("delivery", String(16), nullable=False),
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
    # Physical launch identity and dispatch journal. `launch_number` is zero before the
    # first launch is reserved and increments once per permitted replacement; a
    # reconnect reuses it unchanged. `dispatch_intent_at` is committed before any
    # backend I/O, so a crash after it is treated as "may have been sent".
    Column("launch_number", Integer, nullable=False, default=0),
    Column("dispatch_intent_at", Float),
    Column("recovery_due_at", Float),
    Column("recovery_policy", String(32), nullable=False, default="manual"),
    Column("max_launches", Integer, nullable=False, default=1),
    Column("observation_policy", String(16), nullable=False, default="active"),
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
)
Index("ix_async_job_scope", async_jobs.c.conversation_id, async_jobs.c.archived_at,
      async_jobs.c.created_at, async_jobs.c.id)
Index("ix_async_job_claim", async_jobs.c.state, async_jobs.c.lease_until, async_jobs.c.created_at)
Index("ix_async_job_recovery", async_jobs.c.state, async_jobs.c.recovery_due_at,
      async_jobs.c.lease_until)
Index("ix_async_job_retention", async_jobs.c.conversation_id, async_jobs.c.state,
      async_jobs.c.retrieved_at)
Index("ix_async_job_purge", async_jobs.c.archived_at, async_jobs.c.purge_after)
Index("ux_async_job_code", async_jobs.c.conversation_id, async_jobs.c.code, unique=True)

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

# Run-scoped async state keeps durable waiting and delivery state together.
run_async_state = Table(
    "run_async_state", metadata,
    Column("run_id", ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True),
    Column("gate_attempts", Integer, nullable=False, default=0),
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

# --- v10: distributed orchestration --------------------------------------- #
# A blocking external tool: the executor accepted the work and returned a job reference,
# and the run is released until the result is submitted. One row per execution key. The
# row is written in the same transaction that parks the job, before the run waits.
tool_continuations = Table(
    "tool_continuations", metadata,
    Column("execution_key", String(64), primary_key=True),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("run_id", ForeignKey("runs.id"), nullable=False),
    Column("tool_call_id", String(256), nullable=False),
    Column("tool_name", String(256), nullable=False),
    Column("external_job_id", Text, nullable=False),
    Column("executor_ref", String(256)),
    Column("metadata", JSON, nullable=False),
    Column("dispatched_at", Float, nullable=False),
    Column("deadline_at", Float),
    # waiting -> submitted -> applied; waiting -> cancelled | expired. Terminal rows are
    # never revived, which is what makes a late result harmless.
    Column("state", String(16), nullable=False),
    # False for a detached background tool: its reply already exists, so the result
    # completes a job instead of a tool call.
    Column("blocking", Boolean, nullable=False, default=True),
    Column("result", Text),
    Column("result_is_error", Boolean, nullable=False, default=False),
    Column("result_digest", String(64)),
    Column("result_usage", JSON),
    Column("completed_by", String(256)),
    Column("submitted_at", Float),
    Column("applied_at", Float),
    Column("late_at", Float),
    Column("duplicate_count", Integer, nullable=False, default=0),
    Column("updated_at", Float, nullable=False),
)
Index("ix_continuation_run", tool_continuations.c.run_id, tool_continuations.c.state)
Index("ix_continuation_state", tool_continuations.c.state, tool_continuations.c.deadline_at)

# A deliberate policy decision that blocks a tool before any side effect. The request ID
# is derived from the execution key, so it is stable across crashes and re-asks.
tool_authorizations = Table(
    "tool_authorizations", metadata,
    Column("execution_key", String(64), primary_key=True),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("run_id", ForeignKey("runs.id"), nullable=False),
    Column("request_id", String(64), nullable=False, unique=True),
    Column("tool_name", String(256), nullable=False),
    # deferred -> allowed | denied | cancelled; a hook may also decide allowed, denied or
    # failed directly. A decision is final: it is never asked twice.
    Column("state", String(16), nullable=False),
    Column("source", String(16), nullable=False),
    Column("reason", String(500)),
    Column("metadata", JSON, nullable=False),
    Column("decided_by", String(256)),
    Column("requested_at", Float, nullable=False),
    Column("decided_at", Float),
)
Index("ix_authorization_run", tool_authorizations.c.run_id, tool_authorizations.c.state)

# Durable inbox for external signals. Deduplication scope is (conversation, event_id).
signals = Table(
    "signals", metadata,
    Column("conversation_id", ForeignKey("conversations.id"), primary_key=True),
    Column("seq", BigInteger, primary_key=True),
    Column("event_id", String(128), nullable=False),
    Column("event_type", String(128), nullable=False),
    Column("schema_version", String(32), nullable=False),
    Column("source", String(256), nullable=False),
    Column("occurred_at", Float, nullable=False),
    Column("target_agent", String(256)),
    Column("correlation_id", String(128)),
    Column("causation_id", String(128)),
    Column("payload", JSON, nullable=False),
    Column("delivery", JSON, nullable=False),
    Column("payload_digest", String(64), nullable=False),
    Column("received_at", Float, nullable=False),
    Column("status", String(12), nullable=False),
    Column("consumed_run_id", String(36)),
    Column("consumed_message_id", BigInteger),
    Column("consumed_at", Float),
    UniqueConstraint("conversation_id", "event_id", name="uq_signal_event"),
)
Index("ix_signal_pending", signals.c.status, signals.c.conversation_id, signals.c.seq)

# Public Responses API mapping. Public IDs are opaque and globally unique; SDK message
# IDs are conversation-local integers and are never reused as public identifiers.
responses = Table(
    "responses", metadata,
    Column("id", String(64), primary_key=True),
    Column("principal_id", String(128), nullable=False),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("sequence", Integer, nullable=False),
    Column("previous_response_id", String(64)),
    Column("last_message_id", BigInteger),
    Column("run_id", String(36)),
    Column("idempotency_key", String(128)),
    Column("request_hash", String(64), nullable=False),
    Column("model", String(128), nullable=False),
    Column("background", Boolean, nullable=False, default=False),
    Column("status", String(16), nullable=False),
    Column("input_text", Text, nullable=False),
    # NULL identifies pre-v22 staging rows whose attachment inventory is unknown.
    Column("input_files", JSON),
    Column("metadata", JSON, nullable=False),
    Column("output", JSON),
    Column("usage", JSON),
    Column("error", JSON),
    Column("cancel_requested", Boolean, nullable=False, default=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
    Column("completed_at", Float),
    UniqueConstraint("conversation_id", "sequence", name="uq_response_sequence"),
    UniqueConstraint("principal_id", "idempotency_key", name="uq_response_idempotency"),
)
Index("ix_response_status", responses.c.status, responses.c.background)

response_input_files = Table(
    "response_input_files", metadata,
    Column("response_id", ForeignKey("responses.id"), primary_key=True),
    Column("file_id", ForeignKey("files.id"), primary_key=True),
)
Index("ix_response_input_file", response_input_files.c.file_id)

archive_segments = Table(
    "archive_segments", metadata,
    Column("conversation_id", ForeignKey("conversations.id"), primary_key=True),
    Column("stream", String(16), primary_key=True),
    Column("clear_run_ids", Boolean, nullable=False, default=False),
    Column("first_id", BigInteger, primary_key=True),
    Column("last_id", BigInteger, nullable=False),
    Column("key", String(256), nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("byte_size", BigInteger, nullable=False),
    Column("row_count", Integer, nullable=False),
    Column("created_at", Float, nullable=False),
)
Index("ix_archive_key", archive_segments.c.key)

archive_gc = Table(
    "archive_gc", metadata,
    Column("key", String(256), primary_key=True),
    # "archive" for cold segments, "attachments" for user-turn blobs. One mechanism,
    # two blob namespaces.
    Column("store", String(16), primary_key=True, nullable=False, default="archive"),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("created_at", Float, nullable=False),
)


# Independent replay projection: deliberately no foreign key to conversation history.
event_feed = Table("event_feed", metadata,
    Column("seq", BigInteger().with_variant(Integer, "sqlite"), Identity(), primary_key=True),
    Column("tx_id", Numeric(20, 0), nullable=False, default=0),
    Column("event_id", String(40), nullable=False, unique=True),
    Column("conversation_id", String(128), nullable=False),
    Column("owner_id", String(128), nullable=False),
    Column("partition", String(128)),
    Column("profile_fingerprint", String(64)),
    Column("kind", String(60), nullable=False),
    Column("record", JSON, nullable=False),
    sqlite_autoincrement=True)
Index("ix_event_feed_order", event_feed.c.tx_id, event_feed.c.seq)
Index("ix_event_feed_partition_order", event_feed.c.partition, event_feed.c.tx_id, event_feed.c.seq)
Index("ix_event_feed_conversation_kind", event_feed.c.conversation_id, event_feed.c.kind, event_feed.c.seq)
run_requests = Table("run_requests", metadata,
    Column("conversation_id", ForeignKey("conversations.id"), primary_key=True),
    Column("request_id", String(128), primary_key=True),
    Column("seq", BigInteger, nullable=False),
    Column("input_hash", String(64), nullable=False),
    Column("text", Text, nullable=False),
    Column("correlation_id", String(128)),
    Column("file_ids", JSON, nullable=False),
    Column("state", String(16), nullable=False),
    Column("run_id", String(36)),
    Column("created_at", Float, nullable=False),
    Column("project", String(200), nullable=False, default=""),
    UniqueConstraint("conversation_id", "seq"))
run_request_files = Table("run_request_files", metadata,
    Column("conversation_id", String(128), primary_key=True),
    Column("request_id", String(128), primary_key=True),
    Column("file_id", ForeignKey("files.id"), primary_key=True),
    ForeignKeyConstraint(["conversation_id", "request_id"],
                         ["run_requests.conversation_id", "run_requests.request_id"]))
Index("ix_run_request_files_file", run_request_files.c.file_id)
Index("ix_pending_external_job", tool_continuations.c.external_job_id)


# Immutable application outputs; large text lives in the environment-selected blob store.
tool_results = Table(
    "tool_results", metadata,
    Column("id", String(36), primary_key=True),
    Column("conversation_id", String, ForeignKey("conversations.id"), nullable=False),
    Column("owner_id", String, nullable=False),
    Column("run_id", String),
    Column("call_id", String(256), nullable=False),
    Column("execution_key", String(64)),
    Column("tool_name", String(256), nullable=False),
    Column("job_id", String),
    Column("message_id", BigInteger),
    Column("key", String, nullable=False),
    Column("sha256", String(64), nullable=False),
    Column("byte_size", BigInteger, nullable=False),
    Column("char_count", BigInteger, nullable=False),
    Column("line_count", BigInteger, nullable=False),
    Column("original_byte_size", BigInteger, nullable=False),
    Column("truncated", Boolean, nullable=False),
    Column("truncated_reason", String(16)),
    Column("is_error", Boolean, nullable=False),
    Column("state", String(16), nullable=False),
    Column("summary", Text),
    Column("summary_status", String(16), nullable=False),
    Column("summary_error", String(64)),
    Column("summary_covered_chars", BigInteger),
    Column("created_at", Float, nullable=False),
)
Index("ix_results_conversation_created", tool_results.c.conversation_id, tool_results.c.created_at)
Index("ix_results_state_created", tool_results.c.state, tool_results.c.created_at)
Index("ix_results_key", tool_results.c.key)
Index("ix_results_execution", tool_results.c.conversation_id, tool_results.c.execution_key)
Index("ix_results_job", tool_results.c.job_id)


# --- revision 26: run detail on the timeline --- #
# What a model run needs and a user does not see: assistant turns with tool calls, tool
# results, SDK-generated data messages, and the provider detail (reasoning, raw output,
# run) of user turns and answers. An item takes a position (seq) on the conversation's
# timeline from the same counter as beats; at a position that is also a beat, the beat
# holds the text and files and the item holds only the detail.
run_items = Table(
    "run_items", metadata,
    Column("timeline_id", ForeignKey("timelines.id", ondelete="CASCADE"), primary_key=True),
    Column("seq", BigInteger, primary_key=True),
    Column("conversation_id", String(128), nullable=False),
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
Index("ix_run_items_run", run_items.c.run_id)

# --- revision 24: multimodal timelines (docs/multimodal-conversations.md) --- #
# A timeline is the chronological, multimodal record of one conversation, and the only
# one: an SDK conversation's model runs read and write it too (run detail is in
# `run_items`). Media bytes stay in the files table and blob store; a part only
# references a ready file of the same owner.
timelines = Table(
    "timelines", metadata,
    Column("id", String(128), primary_key=True),
    Column("owner_id", String(128), nullable=False),
    Column("kind", String(16), nullable=False),
    Column("conversation_id", String(128)),
    Column("parent_id", ForeignKey("timelines.id")),
    Column("parent_seq", BigInteger),
    # How this timeline hangs from its parent: "session" (a call; one beat in the parent
    # stands for it), "branch" (a retry: it continues the parent's beats up to parent_seq
    # and becomes its root's head) or "fork" (an SDK fork: a conversation of its own that
    # continues the parent's positions up to parent_seq).
    Column("link", String(16)),
    # The conversation's root timeline, for every branch. Branches share the root's
    # revision counter, so a reader's cursor works across the whole lineage.
    Column("root_id", String(128)),
    # On a root: the timeline new beats go to (NULL: the root itself).
    Column("head_id", String(128)),
    Column("title", String(200)),
    Column("state", String(16), nullable=False),
    Column("settings", JSON, nullable=False),
    Column("next_seq", BigInteger, nullable=False, default=1),
    # Every change to the timeline (a beat, a derivation, a child session) takes the next
    # revision, so a reader can fetch exactly what changed since its cursor.
    Column("revision", BigInteger, nullable=False, default=0),
    Column("created_at", Float, nullable=False),
    Column("closed_at", Float),
)
Index("ix_timelines_owner_created", timelines.c.owner_id, timelines.c.created_at, timelines.c.id)
Index("ix_timelines_parent", timelines.c.parent_id)
Index("ix_timelines_root", timelines.c.root_id)
timeline_beats = Table(
    "timeline_beats", metadata,
    Column("timeline_id", ForeignKey("timelines.id", ondelete="CASCADE"), primary_key=True),
    Column("seq", BigInteger, primary_key=True),
    Column("kind", String(16), nullable=False),
    Column("actor_type", String(16), nullable=False),
    Column("actor_id", String(128)),
    Column("parts", JSON, nullable=False),
    Column("relations", JSON, nullable=False),
    # Plain text of the text parts, for bounded search and compact rendering.
    Column("text", Text, nullable=False),
    # "pending" (waiting for its text), "complete" or "failed". Complete and failed are final.
    Column("state", String(16), nullable=False),
    # Why a failed beat failed: a short safe code, never provider text.
    Column("error", String(200)),
    # The host's own small metadata about the beat (its source, display hints), set once.
    Column("meta", JSON),
    Column("client_ref", String(128)),
    Column("occurred_at", Float, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("revision", BigInteger, nullable=False),
    UniqueConstraint("timeline_id", "client_ref", name="uq_timeline_beat_client_ref"),
)
Index("ix_timeline_beats_revision", timeline_beats.c.timeline_id, timeline_beats.c.revision)
# A host sweeps requests that stayed pending (Timelines.stale_pending).
Index("ix_timeline_beats_state", timeline_beats.c.state, timeline_beats.c.created_at)
timeline_derivations = Table(
    "timeline_derivations", metadata,
    Column("timeline_id", ForeignKey("timelines.id", ondelete="CASCADE"), primary_key=True),
    # seq 0 and part 0 address the whole timeline (summaries, transcript, briefing).
    Column("seq", BigInteger, primary_key=True),
    Column("part", Integer, primary_key=True),
    Column("kind", String(32), primary_key=True),
    Column("state", String(16), nullable=False),
    Column("text", Text),
    Column("data", JSON),
    Column("producer", String(128)),
    Column("version", String(64)),
    Column("through_seq", BigInteger, nullable=False, default=0),
    Column("attempts", Integer, nullable=False, default=0),
    Column("lease_owner", String(36)),
    Column("lease_until", Float, nullable=False, default=0),
    Column("retry_at", Float, nullable=False, default=0),
    Column("last_error", String(200)),
    Column("revision", BigInteger, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False),
)
Index("ix_timeline_derivations_claim", timeline_derivations.c.state, timeline_derivations.c.retry_at,
      timeline_derivations.c.lease_until)
Index("ix_timeline_derivations_revision", timeline_derivations.c.timeline_id, timeline_derivations.c.revision)


# Model vendors (vendors.py). `secret` is sealed (secretbox.py) and never returned.
vendors = Table("vendors", metadata,
    Column("id", String(36), primary_key=True),
    Column("label", String(64), nullable=False, unique=True),
    Column("kind", String(32), nullable=False),
    Column("base_url", String(512)),
    Column("api_style", String(16), nullable=False),
    Column("settings", JSON, nullable=False),
    Column("created_at", Float, nullable=False))
vendor_keys = Table("vendor_keys", metadata,
    Column("id", String(36), primary_key=True),
    Column("vendor_id", ForeignKey("vendors.id"), nullable=False),
    Column("label", String(64), nullable=False),
    Column("secret", Text, nullable=False),
    Column("hint", String(4), nullable=False),
    Column("enabled", Boolean, nullable=False),
    Column("held_until", Float),
    Column("held_reason", String(16)),
    Column("created_at", Float, nullable=False),
    UniqueConstraint("vendor_id", "label"))
vendor_models = Table("vendor_models", metadata,
    Column("vendor_id", ForeignKey("vendors.id"), primary_key=True),
    Column("model", String(200), primary_key=True),
    Column("context_window", Integer),
    Column("input_modalities", JSON, nullable=False),
    Column("source", String(8), nullable=False),
    Column("created_at", Float, nullable=False))


# Running token totals (usage.py): no money, and no tie to conversations.
usage_totals = Table("usage_totals", metadata,
    Column("bucket", BigInteger, primary_key=True, autoincrement=False),
    Column("project", String(200), primary_key=True),
    Column("vendor", String(64), primary_key=True),
    Column("key", String(64), primary_key=True),
    Column("model", String(200), primary_key=True),
    Column("service_tier", String(32), primary_key=True),
    Column("prompt_band", Integer, primary_key=True, autoincrement=False),
    Column("token_type", String(32), primary_key=True),
    Column("tokens", BigInteger, nullable=False))
Index("ix_usage_totals_project", usage_totals.c.project, usage_totals.c.bucket)


# Price rules (prices.py). Prices are decimal text; times are epoch seconds, open when NULL.
price_rules = Table("price_rules", metadata,
    Column("id", String(36), primary_key=True),
    Column("vendor", String(64), nullable=False),
    Column("model", String(200), nullable=False),
    Column("token_type", String(32), nullable=False),
    Column("service_tier", String(32), nullable=False),
    Column("min_prompt_tokens", Integer, nullable=False),
    Column("currency", String(3), nullable=False),
    Column("price", String(32), nullable=False),
    Column("valid_from", BigInteger),
    Column("valid_to", BigInteger),
    Column("recurrence", JSON(none_as_null=True)),
    Column("created_at", Float, nullable=False))


# Spending alerts (budgets.py). `amount` is the limit as decimal text.
budgets = Table("budgets", metadata,
    Column("id", String(36), primary_key=True),
    Column("project", String(200), nullable=False),
    Column("vendor", String(64), nullable=False),
    Column("key", String(64), nullable=False),
    Column("period", String(8), nullable=False),
    Column("currency", String(3), nullable=False),
    Column("amount", String(32), nullable=False),
    Column("created_at", Float, nullable=False))
budget_alerts = Table("budget_alerts", metadata,
    Column("id", BigInteger().with_variant(Integer, "sqlite"), Identity(), primary_key=True),
    Column("budget_id", ForeignKey("budgets.id"), nullable=False),
    Column("period_start", BigInteger, nullable=False),
    Column("amount", String(32), nullable=False),
    Column("threshold", Integer, nullable=False),
    Column("message", Text, nullable=False),
    Column("created_at", Float, nullable=False),
    Column("acknowledged", Boolean, nullable=False),
    Column("delivered", Boolean, nullable=False),
    Column("retry_at", Float, nullable=False),
    UniqueConstraint("budget_id", "period_start", "amount", "threshold"),
    sqlite_autoincrement=True)

# Notices tool hooks showed the model, at most once per conversation and key.
hook_notices = Table(
    "hook_notices", metadata,
    Column("conversation_id", ForeignKey("conversations.id"), primary_key=True),
    Column("key", String(200), primary_key=True),
    Column("hook_id", String(64), nullable=False),
    Column("message_id", BigInteger, nullable=False),
    Column("created_at", Float, nullable=False))

# --- revision 35: the agent's notebook --- #
# Notes outlive conversations: no column is named conversation_id (except in
# notebook_watch), so deleting a conversation never removes a project's notes.
notebook_entries = Table(
    "notebook_entries", metadata,
    Column("id", String(32), primary_key=True),          # uuid4().hex
    Column("owner_id", String(128), nullable=False),
    Column("scope", String(300), nullable=False),        # project:<id> | conversation:<id>
    Column("category", String(32), nullable=False),
    Column("title", String(200), nullable=False),
    Column("body", Text, nullable=False),
    Column("revision", Integer, nullable=False),
    Column("state", String(12), nullable=False),         # active | deleted
    Column("created_at", Float, nullable=False),
    Column("updated_at", Float, nullable=False))
Index("ix_notebook_scope", notebook_entries.c.owner_id, notebook_entries.c.scope,
      notebook_entries.c.state, notebook_entries.c.updated_at)

notebook_versions = Table(
    "notebook_versions", metadata,
    Column("entry_id", ForeignKey("notebook_entries.id", ondelete="CASCADE"), primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("action", String(8), nullable=False),         # write | edit | delete
    Column("category", String(32), nullable=False),
    Column("title", String(200), nullable=False),
    Column("body", Text, nullable=False),
    # One tool call writes at most one version: a re-run after a crash finds it here.
    Column("execution_key", String(64), unique=True),    # NULL for host deletions
    Column("source_conversation", String(128)),
    Column("source_run", String(36)),
    Column("created_at", Float, nullable=False))

notebook_citations = Table(
    "notebook_citations", metadata,
    Column("entry_id", ForeignKey("notebook_entries.id", ondelete="CASCADE"), primary_key=True),
    Column("revision", Integer, primary_key=True),
    Column("ordinal", Integer, primary_key=True),
    Column("line", Integer, nullable=False),             # 1-based line of the body
    Column("kind", String(8), nullable=False),           # file | symbol | text
    Column("path", String(1024), nullable=False),
    Column("target", String(1024)),
    Column("fingerprint", String(100)))                  # NULL: could not be checked when written

# Notes a conversation has read or written: the ones its boundary rechecks.
notebook_watch = Table(
    "notebook_watch", metadata,
    Column("conversation_id", ForeignKey("conversations.id"), primary_key=True),
    Column("entry_id", ForeignKey("notebook_entries.id", ondelete="CASCADE"), primary_key=True),
    Column("seen_at", Float, nullable=False))

# --- revision 36: tools and skills the agent asked for --- #
# Written once by ``suggest_tool_or_skill`` and never changed. The text may quote the
# conversation, so deleting the conversation deletes its suggestions.
tool_suggestions = Table(
    "tool_suggestions", metadata,
    Column("id", String(32), primary_key=True),          # uuid4().hex
    Column("owner_id", String(128), nullable=False),
    Column("conversation_id", ForeignKey("conversations.id"), nullable=False),
    Column("run_id", String(36), nullable=False),
    # One tool call writes at most one row: a re-run after a crash finds it here.
    Column("execution_key", String(64), nullable=False, unique=True),
    Column("kind", String(8), nullable=False),           # tool | skill
    Column("name", String(128), nullable=False),
    Column("description", Text, nullable=False),
    Column("problem", Text, nullable=False),
    Column("input_schema", JSON, nullable=False),
    Column("implementation", Text),
    Column("code", Text),
    Column("code_language", String(32)),
    Column("skill_path", String(300)),                   # relative to the skills directory
    # Who asked, and what it could call then.
    Column("agent_id", String(256)),
    Column("agent_profile_revision", String(256)),
    Column("project_id", String(256)),
    Column("partition", String(128)),
    Column("profile_fingerprint", String(64)),
    Column("available_tools", JSON, nullable=False),
    Column("available_skills", JSON, nullable=False),
    Column("created_at", Float, nullable=False))
Index("ix_tool_suggestions_owner", tool_suggestions.c.owner_id, tool_suggestions.c.created_at,
      tool_suggestions.c.id)
Index("ix_tool_suggestions_run", tool_suggestions.c.conversation_id, tool_suggestions.c.run_id)
