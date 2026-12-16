# Architecture and invariants

## Components

`AgentSDK` owns the foreground generation/tool loop, `Compactor` owns the
source-derived handoff, `Store` owns SQL state, and `Memory` coordinates archival,
retrieval, and asynchronous embedding. `OpenAICompatible` uses asynchronous HTTP
for Chat Completions and Embeddings. `QdrantIndex` uses explicit REST requests so
native payload BM25 does not depend on a lagging generated client library.

The caller supplies `run_command(arguments, ToolContext)` and
`execute_skill(arguments, ToolContext)`. These are awaited, never imported or
implemented as local shell execution. `ToolContext.idempotency_key` is stable for
one durable tool invocation. Future MCP clients belong behind these callbacks.

## Permanent state

The SQL database is the source of truth:

- `conversations`: immutable system prompt, current summary pointer, active run,
  sequential message/event counters, and last durable state.
- `timelines`, `timeline_beats`, `run_items`: a conversation's history. Each turn takes
  a position (`seq`) on the conversation's timeline. User turns and final answers are
  beats (text and files); assistant turns with tool calls, tool results and run detail
  (reasoning, provider response, finish reason, run ID) are run items. The model's view
  of a position is built from both (`perennial_agent.history`).
- `runs`, `tool_executions`: request idempotency and external-action journals.
- `summary_attempts`, `summaries`: raw summarizer responses, failures, mode,
  covered message boundary, prior-summary linkage, and committed handoff.
- `events`: conversation-local event cursor and metadata-only progress records.
- `history_chunks`, `embedding_jobs`: the bounded index manifest, lexical outbox,
  and durable dense-vector job queue.
- `leases`, `index_profiles`: concurrency fencing and shared configuration identity.
- `context_checkpoints`: the effective request capacity a conversation learned from real
  endpoint rejections, per endpoint profile and request kind, plus the estimate, the
  reserved output, the summary identity and boundary, and the provider usage that
  produced the last decision. It stores no prompt text: the transcript and
  `model_requests` already own that.

No SDK operation deletes original messages. Summary generation requests/responses
are audit records, not fabricated assistant/user turns. Their raw reasoning is in
`summary_attempts`; actual model-turn reasoning is in `messages.reasoning`.

The asynchronous Store API runs short SQLAlchemy transactions in bounded worker
threads. It is **not an asyncpg/native-async database layer**. Network/SQL blocking
never occurs on the asyncio event-loop thread. Cancellation waits for the short
transaction before releasing its slot. PostgreSQL uses pooled connections; file
SQLite uses WAL, full synchronous commits, foreign keys, and serialized write
transactions. SQLite is for a single-machine small deployment/test scenario;
PostgreSQL is the supplied multi-process default.

## Context recovery

The configured `context_window` is a claim, not a measurement. It is validated only for
internal arithmetic consistency, so a deployment can legitimately describe more capacity
than the endpoint enforces. A rejection therefore has to *teach* the runtime:

* `RequestProfile` identifies who is being learned — endpoint, model, tokenizer, chat
  template. Capacity learned for one profile is never applied to another, and the probe
  that proves it is part of the regression suite.
* Capacity is tracked per request **kind**. A summary request carries its own
  instructions, its own output reservation and (in simple mode) no tool schemas, so "the
  agent request fits" is not evidence that the summary request fits. Treating them as one
  budget is what made a compaction overflow immediately after the request it was meant to
  relieve.
* A recognised rejection decreases the effective window geometrically, bounded by
  `context_recovery_attempts` and floored at a window that still leaves room for
  instructions plus a minimal output reservation. A provider-stated limit is used as an
  upper bound on that decrease, never as an exact capacity.
* A success is a lower bound, not permission to exceed a learned ceiling. Both the
  ceiling and reduced preview survive successful calls and restart. Their last overflow
  timestamp drives expiry; routine successful checkpoint writes do not extend that expiry.
* A retry must be *materially* smaller. If shrinking the projection does not reduce the
  total input-plus-output reservation, no identical provider retry is sent, because resending
  a byte-identical request that was just rejected can only burn a call.
* When every lever is spent the run pauses with `context_configuration_required` and an
  event payload naming the limiting component (`system_prompt_and_tools`, `summary`, or
  `retained_messages`) with its measured size. That pause is deliberately not
  auto-resumable: the limit is deployment state, and an automatic retry would repeat it.

The levers, in order: compact (or **refine** the existing summary at the same boundary,
which the previous strictly-advancing cursor made impossible), shrink the rendered tool
preview, then pause. Refinement keeps the prior summary and the immutable transcript, and
uses compare-and-swap on the summary identity so a stale writer cannot overwrite it.

Recovery never re-executes a tool, and a rejected request never acknowledges a result:
coverage is committed by `record_completion`, which is only reached for an accepted
response, and the intent row for a rejected request is discarded.

## Foreground compaction transaction sequence

1. Resolve the conversation policy and count the system prompt, previous handoff,
   active messages and the conversation's own schema list against the **effective**
   budget (configured capacity reduced by anything a real rejection taught). Reserve
   generation output and safety tokens. At the threshold, pause generation.
2. Select a boundary that does not split any assistant/tool-result group. Preserve
   the latest complete current tool round or latest user turn.
3. Construct deterministic overlapping chunks only for messages crossing the
   boundary. In SQL, stage the newest chunks and mark excess old ones inactive.
4. Under a per-conversation memory lease, delete evicted Qdrant points and upsert
   text-only points. Wait for Qdrant operations to complete, then mark lexical
   readiness. Dense jobs become claimable. At this point BM25 is usable.
5. Call the model with the copied upstream structured prompt. Tools are disabled.
   If full native history fails, use the source-derived simplified history path.
6. Validate the complete handoff, reduction, and remaining context budget. Save the
   audit attempt and atomically commit the new summary/cursor in SQL.
7. Emit completion, reconstruct context from committed state, and resume the agent.

Failure before the cursor commit leaves the original active history intact. A
Qdrant outage blocks summary publication rather than promising inaccessible
memory. Already indexed chunks may remain if summarization fails; originals are
still authoritative. The critical path does not wait for dense embedding.

**Explicit tradeoff.** Because step 4 precedes the summary commit, an index outage
makes otherwise-local context recovery unavailable with history search enabled. That is
deliberate: committing a summary whose archive is not ready would let the model be told to
search history that cannot answer. Deployments that prefer inference availability over
that retrieval guarantee must turn history search off for the affected conversations
rather than weaken the guarantee for all of them.

System instructions are never replaced by a model-generated summary. Tool output
previews can be shortened in context, but stored results are complete and carry
message-ID pointers. History reads adapt page size to the model-facing preview
budget so `next_offset` is not lost through ordinary preview truncation.

When supervised execution is enabled the summarizer also receives an explicit
preservation rule: keep every job id it still depends on, record per job whether the
outcome is **known** or **unknown**, and never assert that a job succeeded, failed or
was cancelled unless its result was read. A summary is the durable record of what the
run still owes, so a dropped job id or an invented outcome is unrecoverable.

Awareness of those jobs does not depend on the summarizer. The runtime appends to each
committed summary a list, read from the job table, of the conversation's background jobs
that are unfinished or finished but unread: short id, tool and state, unfinished jobs
first, at most 20 and then a count of the rest. It is a snapshot, and says so: the model
checks current state with `background_jobs`.

## Conversations without history search

Step 4 above is the expensive part: it chunks the compacted prefix and synchronizes
BM25. A conversation may opt out (`run(..., history_search=False)`), because not every
workload benefits from retrieval over its own history. The opt-out is one durable flag
with four coordinated consequences, never a partial one:

* `memory.archive()` returns before chunking, so no chunks, BM25 points, or embedding
  jobs are created. It emits `history_indexing_skipped` so the absence is observable
  rather than looking like a stalled index.
* The conversation's model-facing schema excludes `search_history` and `read_history`,
  and the runtime allowlist agrees: a call the model should not have been able to make
  is answered with a normal error and performs nothing.
* The persisted system prompt says so explicitly. Telling a model to search when it has
  no search tool is an instruction it cannot follow, which invites invented citations.
* The summary handoff omits the retrieval hint for the same reason.

The flag is stored because the prompt is stored: a prompt describing tools the model
does not have is a configuration bug, so an implicit change is refused and
`reconfigure_history_search()` is the only way to change it.

## Search representation

All conversations use one collection. A point contains `conversation_id`,
`message_id`, channel (`content`, `reasoning`, or `tool_calls`), ordinal,
`start_char`, `end_char`, original chunk text, and schema version. UUID point IDs
are deterministic internal identities, never the model-facing message IDs.
Chunks use Unicode **character offsets**, not tokenizer-specific token offsets.
They preserve message/channel boundaries and overlap within oversized messages.

Each point can initially have no dense vector. A scoring-enabled `text` index
provides native BM25. The named dense vector encodes embedding model, declared
revision, and dimension identity. Changing models requires a new index/rebuild;
identical dimensions alone are not treated as compatibility.

Hybrid queries prefetch lexical and dense candidates with mandatory conversation
filters on **each branch and the final query**, then use native RRF. An optional
reasoning-exclusion filter is applied consistently. Search response ownership is
validated again. Duplicate overlapping hits are collapsed per message/channel;
results include surrounding message-ID suggestions for `read_history`.

BM25 term statistics are Qdrant's native collection/shard statistics, not a
separately maintained per-conversation IDF corpus. Filtering restricts returned
records; it is not a replacement for host-side access control.

Until dense data exists, or if query embedding fails/times out, semantic/hybrid
requests return BM25 with explicit `mode` and `degraded_reason`. Query vectors
have a bounded process-local LRU cache. No semantic-quality claims are made for
an unspecified embedding model.

The retention cap applies **per conversation**, across all indexed channels.
Original transcript reads have no retention cutoff. Search absence is therefore
not proof that an old fact never occurred. `read_history` supports an inclusive
range of up to 101 messages with character pagination; pages reconstruct full
original source even after eviction.

## Concurrency, failures, and recovery

One renewable `run:<conversation>` lease protects a runner. Its fencing counter
monotonically increases after ownership changes and is checked on transactional
writes. Many different conversations can proceed concurrently. A separate
`memory:<conversation>` lease serializes retention and embedding application.
Lease loss cancels the operation and prevents a stale owner from committing state.

Assistant messages and prepared tool journal entries are saved atomically before
external execution. Completed tool results are saved atomically with the journal
state. A crash between an external effect and its acknowledgment is inherently
ambiguous: the SDK raises `RecoveryRequired` instead of repeating an effect. The
host resolves it, or supplies an explicitly durable-idempotent executor.

Dense workers claim rows with PostgreSQL `FOR UPDATE SKIP LOCKED`, an owner,
generation, and expiring claim. Expired claims can be reclaimed; stale generations
cannot mark jobs complete. Embedding output is dimension/finite/nonzero checked.
Application uses **vectors-only updates**, never an upsert that could resurrect
an evicted point. Failed jobs retry with backoff, then become visible dead letters.

SQL and Qdrant are not a distributed atomic transaction. Durable staging and
idempotent operations recover partial writes; `memory.reconcile(conversation_id)`
repairs retained-index drift after restore/outage. This is eventual consistency,
not an exactly-once cross-database claim. Restoring a different database and
Qdrant snapshot independently requires reconciliation before normal use.

## Supervised execution

`execution.py` supervises external tool and skill execution. It is a separate module
from the run loop because the two have different failure domains: a job worker must
survive the run pausing, and the run must never append a message on a worker's
behalf.

```text
dispatch(lease)
  ├─ admission check (capacity refusal happens before side effects)
  ├─ register_execution  → durable row, unique per tool_execution_key
  ├─ claim_job           → running, fenced by (job_id, owner, generation)
  ├─ asyncio.Task(handler) with a strong reference in `_running`
  └─ answer:
       foreground  → wait on an Event, not on the task (never cancels work)
                     inline result, or promote_to_background at the threshold
       background  → envelope immediately
```

Writing rules that the code enforces:

* The worker writes only its own job row, an outbox event, and a pending-work
  revision. It never appends a transcript message or changes a run's status.
* Only the run lease holder performs delivery, and only at a boundary where no tool
  round is outstanding.
* `settle_job` is one fenced transaction: state + payload + digest + error flag +
  revision + outbox + wakeup. A stale claim generation is rejected, so an expired
  attempt can never overwrite a successor's outcome.
* Foreground replies and background batches are acknowledged only when the successful
  consuming model response commits, using durable request coverage of the characters
  that survived rendering and compaction.
* Materializing a result or notice and recording its job-to-delivery links is **one
  transaction** (`append_delivery_message`). Two transactions leave a window in which
  the transcript shows a payload that no delivery row accounts for, so a concurrent
  reader can neither deduplicate nor prove retrieval for it.
* A wakeup revision clears any pending retry delay, and pausing a run re-arms it. A
  deferral recorded while a run was still live is stale the moment that run pauses;
  leaving it in place delays the resume by a full retry interval for no reason, which
  looks exactly like a lost wakeup from the outside. The revision increment happens in
  SQL, because read-then-write loses a concurrent completion's bump.
* Wakeup claims are fenced: acknowledge and defer only while the claim generation is
  still current, so an expired scheduler cannot clear a successor's claim.
* Required in-flight work pauses the run. Required terminal work remains blocking until
  fully consumed; bounded reminders precede an `awaiting_result_read` pause. The saved
  assistant message is a draft: resume consumes its marker and issues another model
  request, allowing the model to retrieve remaining pages.
* An `uncertain` outcome never auto-resumes. It is resolvable only by the host, so
  resuming it would retry an unknown external effect forever.
* A page read acknowledges only the character range that was returned, and coverage is
  a contiguous union from zero for the current revision. Minimum-start/maximum-end
  would let a read of the first and last character mark eight unread middle characters
  as retrieved, which then became purge-eligible.
* The operational result copy is authoritative and is never truncated. Growth is
  bounded by refusing new work at the retained-byte budget, so the only copy of a
  payload is never silently replaced by a preview.
* A live execution is guarded by a heartbeat/control task, independent of model turns.
  It renews the lease only for the current generation, observes cross-process
  cancellation requests, and stops writing once ownership is lost.
* Delivery and finalization are separate observations, so a job can finish between
  them. The boundary is retried once before completing, instead of finalizing a run
  whose result the model was never shown.
* Each wakeup runs as its own bounded task (`max_concurrent_resumes`), so a slow model
  call in one conversation cannot delay another's resume, reconciliation, or retention.
  The resume revalidates the run's status and permitted reason *under* the lease, so a
  step-limit or host pause that happened after the claim is never overridden.
* Consecutive unusable model responses are bounded, and the shapes are reported
  separately because they need different fixes. No model-authored response fails a run:
  an unsupported finish reason (`content_filter`) is recorded, any tool calls it carried
  are answered with a "NOT executed" error, and a reminder asks for a different attempt;
  a round over `max_tool_calls_per_response` is likewise refused whole with per-call error
  replies; a `tool_calls` finish with no calls counts as an empty response. All of these
  share the `max_stalled_responses` streak and pause with `model_stalled`, the event's
  `cause` naming which. An empty `stop` (a hosted-endpoint
  glitch) pauses with `model_stalled` after `max_stalled_responses`. A `length` finish
  that carries no content and no tool calls means the model spent the entire output
  budget on reasoning; that streak is bounded much tighter
  (`max_truncated_responses`, default 3) and pauses with `output_budget_exhausted`,
  because repeating the identical request costs a full generation each time and cannot
  succeed. The diagnosis requires evidence: an empty `length` counts as truncation only
  when the endpoint reports it consumed the budget (`completion_tokens` at
  `max_output_tokens`). An empty `length` with no reported usage is what a front end
  returns when it answers on the model's behalf, and guessing that shape as truncation
  stopped a healthy lab run after three synthetic continuations. The live lab hit exactly this: eight consecutive 8192-token generations that
  emitted nothing, reported as `model_stalled`, which names the wrong cause. The
  continuation reminder for a truncation now names the output limit and asks for one
  tool call, rather than suggesting an unspecified "different action". The 518
  continuation prompts that motivated the original bound are still capped.
* A host call waits for this instance's own scheduler resume rather than reporting
  `ConversationBusy` for an internal race, while two host calls stay mutually
  exclusive. Sharing the outcome with a second host call would silently convert a
  documented error into an unrequested join, so only the scheduler path is shared.

Retrieval coverage compares **character** offsets (delivery ranges) with the
character length of the stored result. Using UTF-8 byte counts there silently left
any result containing multi-byte characters permanently "unretrieved" — a bug found
by live testing, not by unit tests.

Concurrency is bounded in three places: a global running limit, a per-conversation
running limit, and a queue limit. Admission failure returns an explicit capacity
message instead of creating an unbounded number of detached tasks.

An in-process execution is not restartable merely because its row is durable. After
process loss the outcome becomes `uncertain` unless a backend adapter can reconnect;
it is never silently re-run. `close()` stops admission, requests cancellation, waits
`shutdown_grace_seconds`, then cancels and marks unfinished work uncertain. The SDK
allows up to 250 ms beyond that grace for bounded shutdown bookkeeping. If storage
is unavailable, expired leases drive reconciliation on restart; external termination
is confirmed only when the backend establishes it.


## Orchestration layer

Run control, external tool continuations, authorizations, signals and the Responses mapping
extend the same SQL store: `runs` gained control columns, `events` gained stable IDs and
correlation fields, and `tool_continuations`, `tool_authorizations`, `signals` and `responses` were
added. Each external-facing state change is **one transaction that also writes its events**, so
the event log is a transactional outbox. Fencing still protects every runner write; external actors
(a result, a decision, a suspend request) are compare-and-set on the row they change and lock it
first. See [orchestration](orchestration.md), [lifecycle](lifecycle.md), [tools](tools.md) and
[events](events.md).

## v4 lifecycle guarantees

Model requests persist final rendered result coverage. `record_completion` commits
its assistant response, contiguous current-revision coverage, and dependency discharge
in one transaction. No process-local acknowledgement queue participates in correctness.
Full result archives are separate from model previews and carry a permanent execution
journal anchor. Hidden archive messages are excluded from normal inference; they remain
available to compaction/history archival and exact `read_history` retrieval.

PostgreSQL row locks serialize supervised claims and terminal transitions. Worker
mutations also match owner/generation/state/lease predicates. Admission reserves capacity
under a database lock. Reconciliation excludes queued registrations with a live run
lease and resolves the exact backend/name/version before adoption. Outbox claims are
fenced; logical events are persisted exactly once in the event journal with their run
attribution. Observer callbacks remain best effort and can replay the durable event
stream by cursor. Progress persistence is coalesced and flushed before settlement.


## Cold history

SQL owns the ordered transcript and archive manifests. Optional immutable gzip JSONL
segments hold aged summarized prefixes and old events; a bounded read-through cache
merges cold rows with hot rows. There is no rehydration or second database. Watermarks,
manifest insertion and hot-row deletion commit together after blob verification, under
the conversation lease. Operational references keep their messages hot. A missing or
corrupt blob raises `ArchiveUnavailable` instead of returning partial history.

Blob names include a hashed conversation incarnation, so deleting and recreating an
ID cannot overwrite immutable files still used by a branch. Only authorized conversation
manifests address blobs; neither the model nor the public API accepts a blob key.

Uploaded files use a separate rooted store selected by the deployment environment
(`PERENNIAL_ATTACHMENTS_BACKEND=local|s3`; no constructor argument). The `files` table is
an owner-scoped registry: one row per upload with its own ID and name, one blob per
distinct `(owner, content)` key. `attachments` is the per-conversation link
`(conversation_id, file_id)` with an optional handler note; `messages.attachments` is an
ordered file-ID list. Deleting a conversation removes its links, then file rows no link
references, then blobs no file row references. File bytes never enter SQL, events, hooks
or the search index. See [attachments](attachments.md).

A file row is inserted `pending`, its blob is written with no transaction open and no
database worker held, and a second short transaction marks it `ready`. Only a `ready` row
is visible to the API, `FileRef` resolution and rendering; a `pending` row still counts
as a reference so cleanup cannot remove the blob an in-flight transfer is about to use,
and one left by a crash is collected after a grace period. This is why a 100 MiB upload
to a remote store cannot stall unrelated database work: no blob read or write ever runs
inside a database transaction.

## Shared-history branching

A branch is a conversation with `parent_id` and `parent_until`; it stores none of its
parent's messages, chunks, manifests or summary text. History reads resolve the lineage
once into ordered `(conversation, first_id, last_id)` segments and split a requested
range across them, reading each segment from its owner's hot rows and archive manifests.
Inherited rows are returned with the requested conversation ID and no run ID. Events are
not inherited. The branch references the nearest ancestor's newest summary at or before
the branch point and starts `archived_until` at that point, so its sweep archives only
its own rows. History search indexes the prefix a conversation summarizes, inherited
rows included: an uncompacted parent indexes its own copy when it compacts, and without
this a branch's inherited content could end up in no index. Search deduplicates excerpts
by message/channel, so a message present in two conversations yields one hit. Search
scopes are
`[(conversation_id, max_message_id | None), ...]`; a Qdrant query uses one filter with a
`should` clause per scope. Branch normalization attaches a branch at an inherited message
to the ancestor that owns it, so chains only grow when a branch adds its own messages.
Validation walks hot rows from the branch point back to the start of the open tool round
and never reads cold segments. The single branch implementation (`Store.create_branch`)
is used by both `fork_conversation` and continuations through `previous_response_id`, and
it locks the parent row so a branch cannot attach to a conversation being deleted. A
branch always belongs to its parent's owner. A parent with branches cannot be deleted
until they are (`ConversationHasBranches`).
