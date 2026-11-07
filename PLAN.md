Current implementation note: schema v7 permits immutable summary refinements at the same
boundary. Context recovery retains learned previews across successes/restarts and retries
only when the total input/output request shrinks. See docs/operations.md for migration.

# Implementation plan: supervised tool and skill execution

Status: implemented, opt-in (`SDKConfig.async_tools.enabled=False` by default).
Schema version: **6**. Updated: 2026-11-07.

The second-audit remediation adds durable consuming-request coverage, permanent
result archives anchored in the execution journal, fenced SQL lifecycle operations,
transactional admission, bounded cancellation/shutdown, and fair maintenance.
See `FIX_REPORT.md` for the finding-by-finding implementation and verification.
The historical `plan_fix.md` and `plan_fix2.md` describe the earlier revisions.

v5 adds the per-conversation `history_search` flag: a conversation can skip chunking,
BM25 and embedding work entirely and is then never offered `search_history` /
`read_history`. The migration backfills `TRUE`, so existing conversations keep the
behaviour they had. All steps are additive and re-runnable; run
`python -m continuum_agent.manage migrate` before deploying.

v6 adds `context_checkpoints`: the effective request capacity a conversation learned
from real endpoint rejections, per endpoint profile and request kind, with the estimate,
the reserved output, the summary identity and boundary, and the provider usage behind
the last decision. It is purely additive (a new table, no backfill) and stores no prompt
text. See `docs/architecture.md` ("Context recovery") and `docs/api.md` ("Context overflow
recovery"); the finding-by-finding remediation is `plan_fix3.md`.

Before deploying v4, stop older workers and run `python -m continuum_agent.manage migrate`.
The v3-to-v4 migration conservatively invalidates legacy retrieval/archival eligibility
because v3 acknowledgements were not bound to successful consuming requests. Outputs
already lost by an earlier purge cannot be reconstructed by this migration.

## 1. Objective and agreed behavior

Extend `AgentSDK` with one supervised execution lifecycle for application tools
and executable skills. Preserve the existing PostgreSQL transcript, run leases,
recovery rules, compaction, and Qdrant history retrieval.

The agent chooses an execution mode in each eligible tool call:

| Mode | Behavior |
| --- | --- |
| `foreground` | Default when omitted. Wait for the result until the internal foreground wait threshold; if still running, return a background job handle and continue the same execution. |
| `background` | Return a job handle after durable registration, without waiting for the handler to finish. |

`foreground_yield_after_seconds` defaults to **30 seconds** and is editable by
the application through SDK configuration. It is not a model-facing argument.
There is no third model-facing `auto` mode. The threshold limits foreground
waiting, not execution lifetime, and crossing it must not cancel or restart work.

The SDK must also:

- Register background executions in a conversation-scoped, queryable job list.
- Deliver results and resume eligible agent runs without relying on model polling.
- Allow the agent to wait on an existing job when it blocks further work.
- Support progress, cooperative cancellation, backend termination where supported,
  and explicit recovery when an external outcome is unknown.
- Remove completed, retrieved jobs from the operational list through a cleanup
  tool and automatic retention, while preserving permanent transcript history.

The async tool lab is a behavioral reference, not an implementation contract.
Port generic orchestration ideas; exclude its procurement domain, dashboard, and
artifact writer. The invariants below take precedence over lab parity.

## 2. Scope and compatibility

### Included in the first release

- An opt-in tool registry and per-skill execution capability registry.
- Agent-selected foreground/background execution and automatic foreground handoff.
- In-process supervision with durable execution records and fenced ownership.
- Durable completion events, retryable conversation wakeups, and reconciliation.
- List/get/wait/cancel/cleanup tools and corresponding host APIs.
- Atomic delivery acknowledgement, retention, migration, and operational tooling.
- An adapter contract for application-owned subprocesses and remote operations.

### Deferred

- A packaged distributed worker service and deployment topology.
- Streaming model tokens or interruption of an in-flight model request.
- A hosted execution environment or security sandbox.
- Immediate Qdrant indexing outside the existing compaction archive path.

An in-process execution is not restartable merely because its record is durable.
After process loss, reconnect through a supported backend or mark the outcome
`uncertain`; never silently rerun an arbitrary side effect.

When the feature is disabled, preserve the existing four tool schemas and callback
behavior. Enabling it explicitly changes eligible execution schemas and adds job
tools. `TOOL_SCHEMAS` remains the legacy constant; `sdk.tool_schemas` exposes the
effective registry used consistently for inference and token accounting.

## 3. SDK invariants

1. Every model tool call receives exactly one `role="tool"` response. That response
   is either its final result or a job envelope. Later completion never reuses the
   originating `tool_call_id`.
2. Only the current conversation run lease holder appends transcript messages.
   Job workers update their fenced execution records and durable events, not the
   transcript or conversation run status.
3. Preserve `Store.finish_tool()` ordering. Do not inject a completion event in
   the middle of an assistant tool-call round with outstanding tool responses.
4. Register execution before dispatch. Once a background envelope is committed,
   recovery must not invoke the originating callback again as a new execution.
5. Job execution state, result delivery state, and archival state are independent.
6. Completion, cancellation, recovery, and cleanup use transactional conditional
   updates. Stale workers cannot overwrite a newer attempt or host resolution.
7. External side effects have no general exactly-once guarantee. Preserve a stable
   idempotency key; retries require an explicit idempotency/reconciliation policy.
8. All job operations enforce conversation scope and application authorization.
   A job ID alone is not an access capability.

## 4. Public contracts

All APIs in this section are proposed additions, not existing functionality.

### 4.1 Tool and skill registration

```python
ToolSpec(
    name="fetch_report",
    description="Fetch and prepare a report.",
    arguments=ReportArgs,
    handler=fetch_report,
    background_supported=True,
    execution_timeout_seconds=3600,
)

SkillSpec(
    name="research",
    handler=research,
    background_supported=True,
)
```

`background_supported=True` is the application/skill author's async capability
flag. It means the execution can safely outlive the foreground wait and supplies
the required supervisor/backend contract. It does not choose the invocation mode.
The agent chooses that mode, with `foreground` as the universal default.

- `ToolSpec.arguments` accepts a Pydantic model or raw JSON Schema. Raw schemas
  require an explicit standards-compliant validator dependency, not a best-effort
  structural check. Reject invalid registrations before accepting runs.
- Existing `run_command=` and `execute_skill=` callbacks remain supported.
- Skill capability resolution uses a host-registered `SkillSpec`, a validated
  manifest, or a host resolver. Do not import code or infer permissions from
  arbitrary `SKILL.md` prose.
- Instructions-only skills do not independently run in the background. They need
  an executable handler or an application-owned child-agent/backend run.
- For `execute_skill`, validate the named skill's capability before dispatch.
  A skill marked foreground-only rejects `background` with a normal validation
  response and retains its bounded legacy execution path.
- Foreground-only integrations cannot promise automatic handoff; documentation
  must identify that exception. Registered background-capable external handlers
  receive the 30-second behavior by default when the feature is enabled.

### 4.2 Model-facing invocation

Add the optional reserved argument `execution_mode` to eligible tool schemas:

```json
{
  "skill": "research",
  "arguments": {"topic": "battery supply chains"},
  "execution_mode": "background"
}
```

Schema: `enum: ["foreground", "background"]`, default `foreground`. Some model
providers may require all schema fields to be supplied; document that compatibility
mapping while retaining the runtime default for omitted values.

The SDK extracts orchestration arguments before validating/passing the business
payload to existing handlers. Reject conflicting custom argument names at
registration. For `execute_skill`, preserve its existing nested `arguments` shape.
History and job-management tools do not receive `execution_mode` and cannot
recursively background themselves. Handler `async def` syntax does not determine
foreground/background behavior.

Example handoff envelope, persisted as the original call's only tool response:

```json
{
  "job_id": "<uuid>",
  "state": "running",
  "execution_mode": "foreground",
  "background_reason": "foreground_wait_exceeded",
  "elapsed_seconds": 30.01,
  "progress": {"message": "Preparing report", "fraction": 0.6},
  "message": "Execution continues. Continue independent work or wait on this job."
}
```

Use `background_reason="requested"` for explicit background calls. Report the
actual state, including `queued`, rather than claiming work has started. Progress
is nullable and timestamped; elapsed time is not evidence of meaningful progress.
Avoid repeating full arguments or secrets in envelopes and events.

### 4.3 Execution context and wrapper

Extend `ToolContext` additively with an execution controller (default `None` for
legacy callers). The controller provides these methods:

```python
async def research(arguments, context):
    execution = context.execution
    await execution.report_progress(message="Collecting sources", fraction=0.2)
    execution.raise_if_cancelled()
    return await produce_report(arguments)
```

Controller contract:

- Stable `job_id`, existing `idempotency_key`, attempt generation, deadline,
  and cancellation-request visibility.
- Async `report_progress(...)` with bounded payload, throttling, and monotonic
  revision numbers; synchronous `raise_if_cancelled()` using local token state.
- Access to the application adapter's declared cancellation/reconnection
  capabilities. Never expose mutable database internals or completion credentials
  to model-generated arguments.

The SDK wrapper registers, dispatches, supervises, normalizes `ToolResult`, and
persists completion. A normal handler returns once; it does not also call
`complete()` or send its own orchestration signal.

For remote operations, define a separate `ExecutionAdapter` protocol with
`start`, `status`, `cancel`, and optional `reconnect`. Store the remote operation
ID and adapter/version identity. An optional authenticated completion ingress
calls a fenced SDK host API with job ID, attempt, event ID, and outcome. It must
validate scope, reject stale attempts, and deduplicate callbacks. Transport and
credentials are application-owned; a public webhook server is not part of v1.

Blocking Python work must not run on the event-loop thread. Thread execution
supports cooperative cancellation only; applications needing hard termination
must supply a subprocess or other terminable backend. A subprocess adapter must
own and reap its process tree using platform-appropriate facilities.

## 5. Execution and foreground handoff

### 5.1 Lifecycle

```text
queued -> running -> completed | failed | cancelled | uncertain
queued -> cancelled
running -> awaiting_external -> running
awaiting_external -> completed | failed | cancelled | uncertain
uncertain -> host/backend reconciliation -> completed | failed | cancelled
uncertain -> explicit authorized retry -> queued (new fenced attempt)
```

`cancel_requested_at` is orthogonal to execution state until termination is
confirmed. `uncertain` requires attention and is not cleanup-eligible. Store
append-only resolution/attempt events rather than erasing the uncertain outcome.

### 5.2 Registration and dispatch ordering

For each eligible external invocation:

1. Validate business arguments, mode, scope, and capabilities before side effects.
2. In one transaction under the run lease, create or locate the unique execution
   record associated with `tool_execution_key`; persist its requested mode,
   effective limits, backend identity, and stable idempotency key.
3. For explicit background mode, atomically commit the job envelope and dispatch
   readiness with the tool journal. Dispatch only after this commit.
4. For foreground mode, a supervisor claims and starts the registered execution
   once; the tool journal remains pending until a result or handoff is committed.
5. At the threshold, atomically choose the tool response from current state:
   a final result if available, otherwise a background envelope. Mark the execution
   background-visible in the same transaction as `finish_tool()`.

The foreground wait must not cancel the supervised task: use `asyncio.wait()` or
an equivalent non-cancelling wait. Keep strong task references in the supervisor.
Do not wrap the handoff wait in the existing cancellation-based tool timeout.
The supervisor separately enforces the execution deadline from actual dispatch.
Admission/queue waiting has its own bound and is included in caller-visible
foreground elapsed time; use monotonic clocks for local duration measurement.
The threshold is a scheduling target, not a hard real-time guarantee. Blocking
handlers must run through a suitable adapter so they cannot prevent the event
loop from observing the threshold or renewing leases.

Recover all crash windows: before dispatch, after dispatch/before envelope,
after outcome/before tool response, and after envelope/before worker pickup.
A prepared/queued job with a confirmed never-dispatched claim can be picked up;
an expired started attempt cannot be blindly restarted.

Foreground completions use their original tool reply as their result-delivery
channel. Do not also emit an automatic completion message for them. Explicit
background calls return an envelope even if they finish quickly; their result
uses the background channel. A threshold/completion race chooses exactly one
response path transactionally.

### 5.3 Admission and concurrent work

Enforce global and per-conversation running/queued limits. Admission failure
returns an explicit capacity response before side effects. Bound waiting and do
not create unlimited detached tasks behind a semaphore. Completion/progress
bookkeeping and lease heartbeats must remain responsive at capacity.

Tool response commits remain ordered. Background handlers overlap; sequential
foreground dispatch may still delay later calls within the same tool round.
Do not claim concurrent dispatch for every tool call in v1.

## 6. Completion, delivery, and continuation

### 6.1 Durable completion and wakeups

The worker conditionally commits the outcome using `(job_id, owner, generation)`
and valid ownership. In that same transaction, write a durable completion event
and upsert pending conversation work. A separate best-effort `EventBus` callback
or in-memory event is an optimization, never the sole completion signal.

The existing `EventBus.emit()` is not by itself this transaction boundary.
Add store-level atomic completion/outbox operations, then publish observer
callbacks after commit. Use one transactional lock order for job, conversation,
and event-counter writes to avoid deadlocks; retry transient DB conflicts.

A live scheduler consumes pending conversation work with retry/backoff. If the
run lease is busy, retain the request. Never discard it just because a runner is
active. Before pausing, the runner atomically records its wait reason and checks
pending completion work. A completion racing with pause must leave durable work
for the scheduler. Startup and periodic reconciliation scan for missed wakeups.

Wakeups are at-least-once; handling is idempotent. Coalesce them by conversation
using increasing work revisions. A scheduler may acknowledge only the revision
it handled, without clearing newer arrivals.

Automatic model continuation requires a live SDK supervisor or worker process.
Closing the application does not leave a magic autonomous continuation service.

### 6.2 Delivery policy

Default to `automatic`: at a safe inference boundary, batch available background
outcomes into an SDK-generated data message. Never interrupt a pending tool round
or mutate an in-flight model request. Support optional `notifications` and
`manual` policies, but all use the same execution and acknowledgement model.

- Automatic delivery uses a conversation-scoped message with
  `raw={"sdk_generated":"background_job_result", "delivery_id": ..., ...}`.
- Notifications use a compact SDK-generated data notice at a safe boundary;
  fetch payloads through job tools. Do not append suffixes to old tool results.
- Manual mode delivers payloads only through get/wait tools.
- Label external payloads as untrusted data. SDK event metadata does not make
  a handler's result trusted instructions.
- Include completed, failed, and confirmed-cancelled outcomes. An uncertain
  outcome produces an attention notice, never a success result.

Persist materialization and job-to-delivery links together under the run lease.
Use a stable delivery key incorporating job ID, result revision, channel, and
chunk/range identity to deduplicate automatic materialization during recovery.
Repeated explicit get/wait calls may reuse stored range coverage while linking
each new tool reply separately. One batch per boundary is useful, but batches must be bounded by job
count and the remaining context budget. Paginate remaining work.

### 6.3 Retrieval acknowledgement

Distinguish `available`, `materialized`, and `retrieved` delivery states.

- Committing a notice, listing status, or returning data to a host observer does
  not mean the model retrieved a result.
- Persist get/wait tool payloads and delivery links atomically with their tool
  response; never mark a job retrieved before that transaction commits.
- Record the exact delivery IDs/result ranges included in each model request.
  Determine coverage after rendering, truncation, and compaction; a range removed
  from the outgoing prompt cannot be acknowledged as retrieved.
  Mark those delivered ranges retrieved only when that model response is durably
  recorded. A provider error or crash before response persistence leaves them
  unacknowledged and safe to replay.
- Fully acknowledged outcomes discharge the corresponding run dependencies in
  that same transaction. This permits subsequent cleanup without retaining a
  dependency forever; the permanent transcript keeps the outcome available.
- For paginated/truncated results, acknowledge only ranges actually supplied.
  Cleanup requires complete retrieval coverage, or an explicit bounded terminal
  artifact manifest contract defined by the tool. A status preview is insufficient.
- Acknowledgement proves delivery to a successful model request, not human-like
  comprehension. Store this definition in API documentation.

Host-only workflows can use an explicit `acknowledge_job_result` API after
retrieving the full result; ordinary `get_job()` calls must not silently acknowledge.
This is an alternative host-consumer contract, not evidence of model retrieval.

### 6.4 Final answers and eligible resume

Treat foreground calls handed off and explicit background calls as required work
for the current run by default. A premature final answer is a persisted draft,
not a completed run. Deliver available outcomes; otherwise pause with
`reason="awaiting_background_jobs"` and release the run lease. Avoid the previous
five-minute final-answer hold as the default.

On completion, resume only the same active run paused for that reason. Do not
automatically resume a run paused for user input, manual intervention, cancellation,
recovery, or exhausted budgets. Preserve cumulative model/step budgets across
automatic resumes; a wakeup must not reset them. Coalesce multiple completions.

Update the existing `_drive()` crash recovery shortcut that treats the last
assistant `stop` message as final. Recovery must consult persisted draft state,
required jobs, pending deliveries, and current work revision before finalizing.
Checking those conditions and committing final status must be race-safe with
completion registration. After all required outcomes are retrieved, give the
model a chance to use them before accepting a final answer.

For notifications/manual mode, pause rather than force a final answer or spin if
results remain unread. The model can use get/wait after an explicit resume;
automatic mode is the default that provides unattended completion.

## 7. Job management and cancellation

Expose these tools only when supervised execution is enabled:

| Tool | Contract |
| --- | --- |
| `list_background_jobs(state?, cursor?, limit=50)` | Status/progress only. Default view contains active, uncertain, and not-fully-retrieved terminal jobs; excludes archived and fully retrieved terminal jobs. Maximum page size 100. |
| `get_background_job(job_id, cursor?, max_chars?)` | Read status and paginated terminal result; persist delivery links for returned ranges. |
| `wait_for_background_job(job_id, timeout_seconds?)` | Attach to the existing execution, then return status/result. Default 30 seconds; host-configured maximum 60 seconds. A wait timeout never cancels or reruns work. |
| `cancel_background_job(job_id, reason?)` | Persist an idempotent cancellation request and report supported action/current outcome. |
| `cleanup_background_jobs(job_ids?, older_than_seconds?)` | Archive eligible terminal jobs whose results have been fully retrieved. Return archived IDs/counts and skipped counts/reasons, using bounded batches. |

Every list uses stable keyset pagination with a deterministic tie-breaker.
Explicit filters can show retrieved terminal and archived jobs while retained.
Cleanup does not run as a side effect of list/get/wait.

Equivalent scoped host APIs: `jobs`, `get_job`, `wait_for_job`, `cancel_job`,
`cleanup_jobs`, `resolve_async_job`, and `acknowledge_job_result`. The application
authorizes access and may disable model cancellation or cleanup independently.

Cancellation behavior:

- Before dispatch: atomically revoke dispatch eligibility and confirm `cancelled`.
- After dispatch: set `cancel_requested_at`; notify the owning supervisor/backend.
- Cooperative handlers observe a token and return/raise through the wrapper.
- Terminable backends stop and reap owned work, then confirm the terminal outcome.
- If an external side effect may continue, report `uncertain` or the still-running
  cancellation request. A local await cancellation is not remote termination.
- Completion racing cancellation is resolved by one fenced conditional terminal
  write; return the actual winner. Cancellation does not undo completed effects.
- Requests to cancel another process's job are durable and picked up by its owner;
  cancellation is not limited to a local task dictionary.

`close()` stops admission, drains for a configurable interval, and requests
cancellation for owned in-process work. Confirm cancellation where possible;
otherwise mark started work uncertain. Do not cancel application-owned remote
operations merely because an SDK client closes unless configured to do so.
Bound shutdown and do not wait forever for a handler suppressing cancellation.

## 8. Cleanup, retention, and storage bounds

Cleanup is lifecycle maintenance, not transcript deletion.

A job is eligible only if all these conditions hold transactionally:

1. State is `completed`, `failed`, or confirmed `cancelled`.
2. Its final result revision is fully retrieved by the model, or explicitly
   acknowledged through the documented host-consumer contract.
3. Its full bounded result (or durable artifact manifest) has a permanent
   transcript representation; pagination alone must not leave missing content.
4. No pending delivery, unresolved cancellation, active waiter reference, or
   required run dependency needs the operational record.

The model cleanup tool archives eligible records immediately and is idempotent.
It cannot force-delete running, awaiting, uncertain, unread, or partially retrieved
jobs. Automatic cleanup uses the same eligibility checks after a configurable
retention interval, default seven days after retrieval. Process bounded batches;
never scan or return an unbounded list in a model response.

Archived jobs disappear from operational lists. A periodic host retention task
may physically purge archived job rows and redundant result blobs after a further
30 days, once callback, outbox, delivery, and foreign-key references are safely
settled. Preserve the original tool execution journal and an authoritative terminal
deduplication anchor there (job ID, final generation/revision, outcome,
transcript pointer, archive time). Late callbacks must never recreate a purged job
or redispatch its tool execution. Do not retain a second unbounded tombstone table
when the permanent execution journal can supply that anchor.

Historical lookups of purged jobs use the journal/transcript pointer and report
that operational details expired. Cleanup does not delete permanent messages,
summaries, or Qdrant history. Permanent transcript retention remains an independent
application policy; this feature bounds the operational job store, not all history.

Enforce separate limits for result bytes, progress bytes, queued jobs, retained
operational rows, and model preview tokens. A preview limit is not a storage limit.
Oversized outputs require a host-owned durable artifact reference/manifest or a
clear `result_too_large` failure, with any unknown side-effect outcome recorded.
Artifact authorization, durability, and retention are part of that adapter contract.

## 9. Storage and migration

Migrate schema versions 1 through 4 with ordered, restart-safe migrations for PostgreSQL
and SQLite. `check_schema()` continues to reject unsupported versions; document
the explicit `python -m continuum_agent.manage migrate` deployment step.

### 9.1 `async_jobs`

Despite the name, create a record for every supervised eligible invocation before
dispatch, including foreground work. Only background-visible records appear in
the background list. Retain foreground records only until their journal/delivery
and retention obligations are satisfied.

Fields grouped by purpose:

- Identity: UUID ID, conversation ID, run ID, unique `tool_execution_key`, tool
  name, optional skill name, backend/handler version, validated arguments.
- Execution: requested mode, background reason/time, state, state revision,
  attempt generation, owner, lease expiry, heartbeat, attempts, effective deadline,
  creation/start/finish timestamps, remote operation ID.
- Status: bounded progress with timestamp/revision, cancellation request/reason,
  awaiting-external description, error classification, side-effect certainty.
- Result: content or artifact manifest, byte count, result revision, `is_error`,
  result digest, permanent transcript pointer.
- Delivery/retention: full retrieval acknowledgement time/revision, archive time,
  purge eligibility time. Detailed coverage belongs in delivery records.

Use constraints and compound foreign keys that enforce conversation-local message
pointers; `messages.id` alone is not globally unique in the existing schema.
Index conversation/state/archive visibility and keyset ordering, claim eligibility,
lease expiry, and retention eligibility. Require generation checks even in v1.

### 9.2 Delivery and pending-work records

- `async_job_deliveries`: delivery ID, job/result revision, kind, returned range or
  manifest coverage, conversation/message pointer, materialized/retrieved times,
  and model-request correlation. Persist deduplication constraints.
- A durable model-request delivery association, including acknowledgement when
  `record_completion()` commits. Extend the current request/event representation
  or add a table; do not rely on local memory to reconstruct acknowledgements.
- `async_job_outbox`: unique event identity, job/result or state revision, event
  kind, payload metadata, claim generation, retry/backoff, publication status.
- `conversation_work`: conversation key, pending/handled revisions, eligible run
  ID, claim/retry state. Separate wakeup intent from whether a run may resume.
- Extend run metadata for draft message, required job dependencies, waiting reason,
  and continuation budgets; extend the execution journal for purge-safe anchors.

Commit each group atomically: outcome/outbox/pending work; message append/delivery
materialization under the run lease; model response/retrieval acknowledgements/
discharged dependencies; and cleanup eligibility/archival. Implement these as
store primitives, not sequences of independent public store calls.

Use PostgreSQL row locking/`SKIP LOCKED` where appropriate; SQLite needs a tested
transactional claim strategy rather than copied PostgreSQL SQL. Heartbeats renew
execution leases independently of run leases. Reconcile only expired ownership,
not every running job observed by a newly opened SDK instance.

## 10. Compaction, memory, and prompt budgeting

- Change `select_boundary()` to identify actual user requests through message
  metadata/run association. SDK result/notification/continuation messages must
  not silently redefine the current user request.
- Keep the original request, relevant job dependencies, and durable retrieval
  pointers represented in active context or its summary.
- Preserve valid assistant/tool pairs across handoff, delivery, and compaction.
- Inject the effective schema registry into inference, token counting, and the
  compactor. Reserve budget for result batches and notices before rendering.
- Apply bounded previews to SDK result messages as well as tool messages;
  the current `Message.wire()` only truncates `role="tool"` content.
- Paginated retrieval must not repeatedly return the same truncated full result.
  Include stable cursors and permanent transcript/artifact references.
- Summaries preserve job IDs, outcome certainty, unresolved dependencies, and
  retrieval pointers. Summarization is not retrieval acknowledgement.
- Archive delivered result messages through normal compaction/Qdrant indexing.
  Operational cleanup must not remove the only retrievable copy of a result.

## 11. Configuration and observability

Proposed `SDKConfig.async_tools` settings:

```python
class AsyncToolConfig(FrozenConfig):
    enabled: bool = False
    foreground_yield_after_seconds: float = 30
    default_delivery: Literal["automatic", "notifications", "manual"] = "automatic"
    execution_timeout_seconds: float = 3600
    max_running_jobs: int = 16
    max_running_jobs_per_conversation: int = 4
    max_queued_jobs: int = 128
    wait_default_seconds: float = 30
    wait_max_seconds: float = 60
    result_preview_chars: int = 12000
    max_result_bytes: int = 1_000_000
    max_progress_bytes: int = 4096
    max_retained_jobs_per_conversation: int = 10000
    cleanup_batch_size: int = 100
    retrieved_retention_seconds: float = 7 * 86400
    archived_retention_seconds: float = 30 * 86400
    scheduler_poll_seconds: float = 1
    reconcile_interval_seconds: float = 30
    shutdown_grace_seconds: float = 10
    expose_job_tools: bool = True
    allow_model_cancel: bool = True
    allow_model_cleanup: bool = True
```

Validate finite positive timing/size bounds, capacity relationships, and wait
defaults. Individual execution limits can override host defaults within host
policy. No model argument can change the foreground threshold or execution
deadline. Keep execution timeout semantics distinct from the existing inline
`agent.tool_timeout_seconds`, which remains for legacy foreground-only callbacks.
Document environment mappings and read them only in `SDKConfig.from_env()`.

When retained storage reaches its bound, run eligible cleanup or reject admission;
never discard unread outcomes to make room. Expose counters and reasons so the
host can resolve blocked retention.

Emit durable, versioned events for registration, dispatch, handoff, progress,
cancellation request/confirmation, terminal outcome, uncertain reconciliation,
delivery, retrieval acknowledgement, wakeup retry, archival, and purge. Observer
failures must not cause execution retries. Bound/redact event payloads.

`status()` should report active/queued/uncertain/unretrieved counts, oldest running
age, pending wakeup age, cancellation age, retained result bytes, and cleanup
backlog. Add scoped `manage jobs`, `manage jobs reconcile`, and
`manage jobs cleanup --dry-run` operational commands.

## 12. Implementation sequence

Each stage must leave legacy operation working. Enable the feature for users only
after lifecycle, recovery, and acknowledgement tests pass together.

1. **Contracts and schemas** — `tools.py`, `types.py`, `config.py`, `__init__.py`:
   registry, skill capabilities, reserved mode argument, execution controller,
   adapter protocol, job-tool models, and effective schema export.
2. **Durable foundation** — `schema.py`, `store.py`: versioned migrations,
   execution rows, attempt fencing, draft/dependency metadata, outbox, pending work,
   delivery/request associations, retention anchors, atomic store primitives.
3. **Execution supervisor** — new `execution.py` / `async_jobs.py`: bounded
   admission, dispatch, foreground wait/handoff, progress, deadlines, cancellation,
   heartbeats, backend recovery, and bounded shutdown.
4. **Agent integration** — `sdk.py`: resolve per-skill capability, dispatch once,
   preserve ordered tool replies, handle pending execution recovery, persist
   drafts, pause eligible runs, schedule durable continuation, preserve budgets.
5. **Delivery and memory** — new delivery/scheduler modules plus `events.py` and
   `compaction.py`: safe boundaries, batch budgeting, transactional retrieval
   acknowledgement, semantic boundary selection, observer publication.
6. **Job control and retention** — get/list/wait/cancel/cleanup tools and host APIs,
   periodic cleanup/purge, late callback deduplication, CLI diagnostics/dry-run.
7. **Examples and documentation** — foreground default and background skill
   examples, a handoff/blocker example, remote adapter cancellation, lifecycle and
   retention docs, updated API/architecture/operations docs and schema fixtures.
8. **Integration and release** — legacy suite, deterministic race/crash suite,
   PostgreSQL/Qdrant integration, package/export/schema checks, and migration
   deployment instructions.

A future distributed worker must use the same fenced store and adapter contracts,
handler/version matching, and explicit uncertain-outcome policy. It must not
introduce automatic retries of non-idempotent work.

## 13. Required verification and acceptance criteria

Use scripted models, fake adapters, controlled futures/events, and an injectable
clock. Avoid tests that sleep for the real 30-second threshold. Live-model tests
remain optional and cannot substitute for deterministic lifecycle tests.

### Agent contract and compatibility

- Omitted mode means foreground; explicit background returns a durable envelope.
- No model-facing `auto` mode or configurable handoff threshold exists.
- Mode is stripped before legacy callback/business validation.
- Skill capability is resolved per name; reject unsupported background requests
  without side effects. Instructions-only skills are not falsely executable.
- Legacy disabled-feature behavior and four schemas remain unchanged.
- Effective schemas are used everywhere token accounting/inference require them.

### Handoff and dispatch

- Fast foreground work returns one normal tool reply and no duplicate delivery.
- Slow foreground work hands off at the configured threshold and invokes its
  handler exactly once in the uninterrupted attempt.
- Threshold/completion races produce exactly one original tool reply.
- Explicit background work finishing immediately still follows its envelope path.
- Capacity, queue timeouts, execution deadlines, and task references are bounded.
- Crash injection covers each registration/dispatch/envelope/outcome boundary.

### Completion and recovery

- Crash after outcome commit/before notification still delivers after restart.
- Completion during model inference or between final check and pause cannot lose
  the wakeup. Busy leases retain pending work.
- Coalesced events do not clear newer work revisions; duplicate callbacks and
  outbox publication are harmless.
- Expired started attempts become uncertain or reconnect; live ownership is not
  stolen. Stale completion/progress writes are rejected after generation changes.
- Premature final-answer drafts survive restart without bypassing required jobs.
- User/manual/budget/recovery pauses are never silently auto-resumed.
- Automatic continuation does not reset cumulative budgets or repeat completed
  tool actions.

### Retrieval, context, and cleanup

- Materialized notices and host reads do not imply model retrieval.
- Crash before model-response commit leaves retrieval unacknowledged; response
  persistence and acknowledgement are atomic.
- Partial ranges/previews cannot authorize cleanup of a full result.
- Tool-round pairing and true user-request boundaries survive repeated background
  batches and compaction; oversized batches are paginated within token budgets.
- Archived/purged operational jobs remain readable through permanent history.
- Cleanup skips active, uncertain, unread, partly retrieved, and referenced jobs;
  repeated cleanup is harmless and scoped to the authorized conversation.
- Automatic retention and purge are bounded; late callbacks cannot recreate jobs.
- List pagination remains stable with simultaneous completion and cleanup.

### Cancellation and deployment

- Queued cancellation prevents dispatch; running cancellation reports actual
  capabilities and confirmed/unknown outcome honestly.
- Completion/cancellation races preserve one authoritative outcome.
- Cross-process cancellation requests reach the owner; shutdown cannot hang on
  an uncooperative handler.
- Migration v1 to v2 is repeatable and tested on SQLite and PostgreSQL, including
  compound message references and claim/reconciliation semantics.
- Real PostgreSQL/Qdrant integration confirms lease fencing, durable continuation,
  compaction, and result search/read after operational cleanup.

Release gate: no known lost-wakeup path, duplicate dispatch on ordinary resume,
premature result deletion, or finalization bypass. Document remaining limitations:
in-process work may become uncertain on process loss, cancellation depends on
backend capabilities, and automatic continuation needs a live supervisor.
