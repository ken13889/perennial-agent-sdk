# Operations

See [durable recovery and host-managed scheduling](durable-recovery.md) for
`execution_scheduling`, host-driven work discovery, adapter recovery policies and
passive observation.

## Deployment and configuration

Use PostgreSQL for multiple application processes or many simultaneous agents.
All processes sharing one Qdrant collection must share one authoritative SQL
database and the same embedding/chunk/retention profile. The shared job queue
supports exactly one collection per SQL database; startup enforces this. A
collection change requires an explicit migration, not just a renamed setting. Do not point independent
SQL databases with overlapping conversation IDs at the same collection.

Run `python -m perennial_agent.manage initialize` as a deployment step. PostgreSQL
schema initialization uses an advisory transaction lock. Normal startup defaults to
`auto_migrate=False` and checks the exact current schema. `manage migrate` initializes
an empty database at revision 24 or upgrades revision 22 or 23 in place, with workers
stopped, then every conversation is adopted. Refused and failed upgrades leave the
database unchanged. See [schema setup](sdk-upgrades.md#schema-setup-and-deployment).

For local SQLite use `DatabaseConfig(url="sqlite:////absolute/path/agent.db",
auto_migrate=True)`. Do not use SQLite on a shared/network filesystem, or a shared
in-memory connection. SQLite writes serialize even though its public API is async.

PostgreSQL connections carry `connect_timeout_seconds` (default 10) and
`statement_timeout_seconds` (default 30, also used as `lock_timeout`) from
`DATABASE_CONNECT_TIMEOUT_SECONDS` / `DATABASE_STATEMENT_TIMEOUT_SECONDS`. A bounded
Python wait cannot terminate a database thread, so these engine-level deadlines are
what actually bound a hung statement. Options already in the URL are kept and the
deadlines are appended: a host can place the SDK tables in its own schema with
`postgresql+psycopg://.../db?options=-csearch_path%3Dmy_schema` (create the schema
first). SQLite keeps its 30 s busy timeout and WAL.

Environment settings are explicitly loaded with `SDKConfig.from_env()`. Advanced
options use validated config constructors:

```python
from perennial_agent import AgentConfig, SDKConfig
config = SDKConfig.from_env()
config = SDKConfig(
    database=config.database,
    model=config.model,
    embedding=config.embedding,
    memory=config.memory,
    agent=AgentConfig(
        context_window=65536,
        max_output_tokens=4096,
        summary_output_tokens=4096,
        compaction_ratio=0.75,
        max_steps=200,
        lease_ttl=90,
        tool_timeout_seconds=600,
        skills_directory="/skills",
    ),
)
```

Use validated construction rather than Pydantic's unchecked `model_copy(update=...)`
for untrusted configuration input. The examples' values must match the actual
inference-server context capacity, tokenizer, and embedding dimensions.

Tune `database.workers` with your connection budget: each process has its own pool.
Embedding concurrency is `memory.embedding_workers` per SDK/process; optional
worker containers claim from the same SQL queue. Set in-app workers to zero when
dedicating separate workers. Native BM25 does not need a model service or a second
sparse-embedding model.

## Failure behavior

Model 408/425/429/5xx responses retry with bounded exponential backoff; `Retry-After`
is honoured in either delta-seconds or HTTP-date form, capped at 30 s. Authentication
and invalid protocol responses do not retry.

After-send transport failures (read timeout, dropped connection) are **not** retried for chat
generation by default. The server may have finished the completion before the connection
failed, so a retry can bill a second full generation for work already done, and only the
surviving attempt appears in usage records. The call fails with a `ProviderError` whose
message says the request may have been processed; `resume()` after checking the endpoint.
An HTTP-status rejection is different — the server answered without a completion — so it
stays retryable. To opt a generation endpoint back in, set
`EndpointConfig(retry_ambiguous_transport=True)`. Embeddings are idempotent and cheap, so
`EmbeddingConfig` retries transport failures by default. Connect errors and connect
timeouts always retry because the request has not been sent.
 Model context-overflow
errors can trigger a foreground compaction when a safe boundary is available.
There is no infinite silent discard/retry loop. Inspect the stored run and resume
after correcting an operational issue.

External callback exceptions, timeouts, and cancellation can mean the remote
operation already executed. The SDK records uncertainty. Resolve the outcome from
your execution backend, or declare the executor durably idempotent before allowing
retries. Timeout/cancellation of a Python coroutine does **not** prove remote
termination. A nonzero exit status with a known result is a normal `ToolResult`
error, not an ambiguous exception.

Embedding failures do not stop BM25 retrieval. Jobs have bounded attempts and
visible failed/dead-letter state; after repairing the endpoint call
`await sdk.store.retry_failed_embeddings(conversation_id)`. Workers reclaim
expired jobs after a crash. They do not blindly mark a stale generation finished.

Qdrant failure during foreground indexing prevents summary commitment. The run
is resumable and the full active transcript remains. Retry after service repair.
If Qdrant data has been restored or removed independently, call
`await sdk.memory.reconcile(conversation_id)` before normal use. This rebuilds
**retained** chunks from the SQL manifest, deletes orphan points, and requeues
missing dense work. It does not reindex every evicted historic chunk.

A hard-killed runner can be resumed once its lease expires (default 90 seconds).
Do not shorten the TTL below realistic event-loop/DB stall tolerances. Keep
observers and callbacks nonblocking; blocking synchronous application code can
prevent lease renewal. Fencing protects durable state, but cannot undo an
external action already sent to another service.

## Event followers

`scope.events(..., follow=True)` wakes immediately on same-process commits on every
backend. PostgreSQL also publishes `pg_notify` in the event transaction. One
synchronous listener thread per database/process broadcasts hints to all event loops
and SDK instances; notifications become visible only with the committed row.

The cursor query remains authoritative. Watchers use a 5-second safety poll with a
live PostgreSQL listener and 250 ms while it is down or on SQLite. Disconnects switch
waiters to the shorter poll; reconnect uses capped backoff and wakes all followers
to cover notifications lost during the outage. Listener startup and bounded shutdown
follow the SDK lifecycle. Cursor replay remains ordered and independent of hints.

## Supervised job operations

With `ASYNC_TOOLS_ENABLED=true`, operational job records are bounded separately
from the transcript. The defaults are deliberately conservative:

| Setting | Default | Meaning |
| --- | --- | --- |
| `max_running_jobs_per_conversation` | 16 | live executions per conversation; a call beyond the free slots waits inside its round rather than being refused. There is no process-wide or database-wide running cap. |
| `max_queued_jobs` | 128 | queued execution rows across the database; refused past this |
| `max_retained_jobs_per_conversation` | 10 000 | admission is refused past this; the count is physical (active **and** archived rows until purge), never silently truncated |
| `retrieved_retention_seconds` | 7 d | when a fully read result becomes archivable |
| `archived_retention_seconds` | 30 d | when an archived record may be purged |
| `cleanup_batch_size` | 100 | bounded work per sweep |
| `max_concurrent_resumes` | 4 | wakeups run per-conversation so one slow model call cannot stall the rest |
| `heartbeat_seconds` | 5 | live job lease renewal and cross-process cancellation polling |
| `cancel_confirm_seconds` | 5 | how long `adapter.cancel()` may take to confirm termination before the outcome is recorded `uncertain`; must be at least the adapter's own terminate grace |
| `unread_grace_turns` | 2 | reminders allowed before a run pauses with unread results |

Operational settings are readable from the environment (`ASYNC_*`) so the CLI and a
running service agree on retention, budgets, and publish cadence. Anything not listed
is constructor-only.

Reconciliation and retention use `reconcile_interval_seconds` (default 30 s); outbox publication has its own `outbox_publish_seconds` (default 5 s):

* **reconcile** marks jobs whose owner disappeared as `uncertain`. A job that never
  dispatched can be claimed again; a job that had started is never replayed, because
  its side effect may already have happened. A sweep only touches the exact claim
  generation it examined, so it cannot overwrite a job that was legitimately renewed.
* **retention** archives eligible terminal jobs and purges expired archives. Candidates
  are selected with an advancing cursor, so a permanently unread prefix cannot starve
  other conversations. Neither step touches `messages`, summaries, or Qdrant history,
  so a purged job is still readable through `read_history`.
* **outbox** publishes committed job events to observers at least once. Purge refuses a
  row that still owes an unpublished event; a failure backs off with jitter-free
  exponential delay instead of dropping the event.

A live execution is guarded by its own heartbeat/control task, independent of model
turns: it renews the lease for the current generation only, observes cancellation
requests written by another process, and stops writing as soon as ownership is lost.
Authority is derived from the last confirmed renewal on the monotonic clock. If a
renewal is rejected, raises, or exceeds its bounded round-trip budget until that window
passes, the owner stops local work (cooperative cancellation plus task cancellation)
and asks a terminable backend for a bounded, best-effort cancellation. That is not a
claim that external effects were forcibly stopped; unanswered outcomes remain
`uncertain` and fenced.

Shutdown is bounded at every stage. A handler that suppresses cancellation is reported
as `uncertain` rather than blocking the process, because cancelling an `await` cannot
stop a Python thread. Execution deadlines use the same bound: the remaining budget is
computed by the database against its own clock, then enforced with the monotonic clock.
Observer callbacks are bounded too; a callback that suppresses cancellation cannot hold
a committed event's caller indefinitely. Native database work owns its concurrency
slot until the thread actually finishes, so repeated caller cancellation neither frees
a slot early nor loses the completion reference. PostgreSQL connections carry connect,
statement, and lock deadlines; SQLite keeps its busy timeout and WAL.

Diagnostics use the same code paths as the agent tools:

```bash
python -m perennial_agent.manage jobs status
python -m perennial_agent.manage jobs status --conversation kiosk-shop-1
python -m perennial_agent.manage jobs reconcile --dry-run
python -m perennial_agent.manage jobs cleanup --dry-run
python -m perennial_agent.manage jobs cleanup --conversation kiosk-shop-1
```

`status` reports per conversation: state counts, `active`, `uncertain`,
`unretrieved`, `retained_jobs`, `active_jobs`, `archived_jobs`,
`retained_result_bytes`, `cleanup_backlog`, `oldest_running_age_seconds`,
`pending_wakeup_age_seconds`, and `oldest_cancel_age_seconds`. `retained_jobs` is the
physical inventory: `active_jobs + archived_jobs`, both counted until purge. A growing
`pending_wakeup_age_seconds` means wakeups
are not being consumed: check that a live client is running, and that the scheduler
log has no `scheduler_iteration_failed` entries.

`--dry-run` never mutates. `reconcile` without it does mutate, because resolving an
abandoned job is the whole point of the command.

`jobs cleanup --dry-run` accounts for **every** terminal, unarchived job: each one
appears either in `archived` (what the real sweep would take) or in `skipped` with the
reason it cannot be archived yet — `not_retrieved`, `stale_retrieval`,
`no_permanent_copy`, `retention_window`, or a non-terminal state. A job that silently
disappears from both lists is a reporting bug, not a clean bill of health: the field
that decides eligibility (`retrieved_at`) is NULL for a result nobody has read, and a
NULL comparison is not a match.

## Context-overflow operations

A rejection that means "the context did not fit" is a deployment signal, not a bug in the
conversation. The runtime answers it by learning a smaller effective window and retiring
a retry budget, so the useful things to watch are:

| Signal | Meaning | Action |
| --- | --- | --- |
| `context_overflow` events | the endpoint rejected a request | check `estimated_input` against `limit_tokens`; a large gap means the tokenizer under-counts for this endpoint |
| `context_compaction_unavailable` | compaction could not happen (no boundary, or the summarizer failed) | inspect the paired `summarization_attempt_failed` event |
| `context_checkpoint_failed` | the learned target could not be persisted | the database is unhealthy; recovery still works in-process |
| `paused` with `context_configuration_required` | no projection fits | read `component_tokens` and `limiting_component` in the payload |
| `context_checkpoints` rows | the effective window per profile and kind | expired overflow observations in `usage.recovery.learned_at` are ignored, even if successful requests recently updated the row |

Recovery is bounded by construction: `context_recovery_attempts` (default 4) per request
kind, a floor of `context_recovery_floor_tokens`/`context_recovery_min_input_tokens`, and
a single summary refinement per request. A run cannot loop on rejections, and a rejected
request consumes nothing: no job result is acknowledged for a prompt the model never saw.

Two configuration mistakes are worth naming because they look like recovery failures:

* setting `context_window` far above the endpoint's real capacity — legal, and now
  recovered, but every conversation pays a rejection to learn it;
* setting `max_output_tokens` close to the window — legal arithmetically, but it leaves
  no room for a summary request, so compaction is reported as unavailable rather than
  silently producing a summary that cannot be sent.

### What a job record can and cannot guarantee

An in-process execution is not restartable merely because its row is durable. After
process loss the outcome becomes `uncertain` unless a backend adapter can reconnect;
it is never silently retried. Cancellation is cooperative unless the adapter owns a
terminable process tree. `uncertain` is not cleanup-eligible and requires the host to
supply an authoritative outcome: `resolve_tool` for a foreground execution (it also
commits the pending tool reply) or `resolve_async_job` for a background-visible one.

Resolution is accepted only for an `uncertain` record or a claim whose lease has
expired. While the current owner's lease is still valid the call is refused, because a
host answer racing the owner's own terminal write produces two different outcomes for
one execution. An expired claim is fenced before the answer lands, so a late settlement
from that owner is rejected instead of overwriting it.

Outbox publication, archival and purge run as one ordered, serialized cycle: purge
refuses a job whose completion event is still owed, so publication must come first.
Foreground deployments run the same cycle even though they never resume a run in the
background, and an admission refusal caused purely by retained records triggers one
cycle before the refusal is reported.

That admission-triggered cycle is opportunistic: if a sweep is already in progress the
tool call does not queue behind it, because the in-flight cycle will free capacity and
admission is re-read immediately afterwards. Repeated publication failures are logged as
`outbox_publish_failed` with metadata only, and a backlog larger than one cycle's page
budget is reported as `outbox_backlog_remaining` rather than silently deferred.

## Distributed-orchestration operations

* **Discovery:** `python -m perennial_agent.manage orchestration status` prints runnable
  conversations, open external waits and deferred authorizations (read-only).
* **Waiting runs hold nothing.** A `waiting_tool` / `waiting_authorization` run owns no lease, task
  or poll. Alert on *age* of `list_pending_tools()` / `list_pending_authorizations()` instead.
* **Deadlines** of pending tools are enforced by the maintenance cycle of any running SDK, or by
  calling `reconcile_pending_tools()` from your own worker; an expired wait becomes `uncertain`.
* **Recovery:** `needs_recovery` is resolved with `resolve_tool()` then `resume()`; a pending wait
  never needs it unless its deadline passed.
* **Retention:** events, signals, continuations and authorizations are never deleted automatically.
  `python -m perennial_agent.manage orchestration prune --older-than-seconds N [--dry-run]` removes
  only closed bookkeeping (see [events](events.md#retention)). The permanent transcript and event
  log are untouched.
* **Schema:** revision 24 is current. Empty databases are initialized; revisions 22 and 23 are
  upgraded in place in one transaction; other schemas are refused without modification.

### Retention, backup and upgrade policy for persistent use

Recommended starting policy (tune to your producers' retry horizon and audit needs):

| Record | Policy |
| --- | --- |
| Messages, summaries, `events` | Kept. Archive or delete only through your own retention job; export events with `read_events` and keep your cursor. |
| Unpublished outbox rows | Durable intent. Publish with `flush_events` (bounded, scoped) or the scheduler; never delete an owed row. `drained` is a point-in-time observation. |
| Applied / cancelled continuations, resolved authorizations, consumed signals | `prune_orchestration_records(older_than_seconds=...)` daily; keep the age **above** the longest time a producer may redeliver the same signal or result (default suggestion: 7 days). |
| Open waits, deferrals, uncertain executions, unseen signals | Never pruned. Alert on their age instead. |

Backups: everything orchestration depends on lives in the SQL database, so one consistent
PostgreSQL backup (`pg_dump` or a physical snapshot) covers runs, waits, authorizations, signals,
events and responses. After restoring an older backup: external executors may have finished work
the restored database does not know about. `submit_tool_result` is idempotent, so re-deliver the
results; consumers must deduplicate events by `event_id` because sequences after the restore
point are re-issued.

After restoring an older SQL backup, stop workers and rotate the global event-feed
epoch with `manage rotate-event-epoch`; downstream consumers must reconcile/rebootstrap
and still deduplicate stable event IDs. Keep the SDK revision and public API pinned;
see the maintenance and restore sequence in [sdk-upgrades.md](sdk-upgrades.md).

## Data retention and confidentiality

The 1,000-chunk cap bounds the current search index **per conversation**, not the
full archive. Messages, summaries, raw local-model reasoning, tool results, and
events are retained indefinitely by this SDK. The global event feed also retains
content after conversation deletion and currently has no pruning. Plan disk capacity
and implement explicit application-level deletion/retention policies where required.

Uploaded files are stored under `SDKConfig.attachments.directory`
(default `./attachments`) for the `local` backend, or in the configured S3 bucket. The
backend is selected only by `PERENNIAL_ATTACHMENTS_BACKEND`; there is no constructor
argument. Files are not encrypted at rest, so protect that directory/bucket with the same
controls as the database and archive, and include it in every backup. Restoring SQL
without the blob store makes those runs pause with `attachment_unavailable` until the
files are restored. Original reasoning may contain sensitive data and unverified
statements.

Default SDK logs include identifiers, phases, counts, timings, and numeric token
usage only. They do not include prompts, reasoning, commands, or tool output.
`JsonEventFormatter` can format the `perennial_agent` logger. Do not enable HTTP
wire/SQL parameter logging with real secrets. The permanent database intentionally
contains original content and must be protected accordingly.

Conversation filtering is defense in depth, not authentication. Authenticate and
authorize users in the host app, allocate conversation IDs in the appropriate
namespace, protect executor endpoints, and never expose raw admin/Store methods
to the model. Historical content is labeled as data; this labeling alone is not a
complete prompt-injection defense for an unrestricted executor.

The administration page (`manage serve`, [vendors](vendors.md#administration-page-and-http-api))
gives full control over vendors and keys to whoever holds its token. Keep it on the host or
behind a TLS proxy, and back up the master key separately from the database.

The supplied Compose file is a local development deployment. It is not TLS,
RBAC, a production secrets manager, a cluster, or a sandbox. Add your deployment's
network/authentication controls. `run_command` and `execute_skill` remain entirely
your responsibility, as requested.

## Conversations without history search

`ASYNC_TOOLS_ENABLED` is not the only per-conversation economy. A conversation can
disable retrieval over its own history, which removes the chunking, BM25 and
embedding work from its compaction path:

```python
await sdk.as_owner(owner_id).run(conversation_id, task, history_search=False)
```

`MEMORY_HISTORY_SEARCH=false` makes that the default for new conversations. The
setting is recorded on the conversation row and cannot be changed by passing a
different value to a later `run()` — use `reconfigure_history_search()` — because the
persisted system prompt and the exposed tool list must stay consistent.

Operationally, the difference is visible without reading logs:

| Signal | Search on | Search off |
| --- | --- | --- |
| `memory_stats(conversation)["chunks"]` | > 0 after a compaction | `0` always |
| `history_lexical_ready` event | emitted after compaction | never |
| `history_indexing_skipped` event | never | emitted once per compaction |
| model tool list | includes `search_history`/`read_history` | excludes them |

A conversation with search disabled still compacts and still produces summaries; it
simply has no retrieval index, so earlier detail survives only in the summary. Choose
it for short-lived or single-pass workloads, not for long builds that need to recall
exact commands from hundreds of messages ago.

## Backups and upgrades

Back up PostgreSQL regularly and keep encrypted copies appropriate to the content.
Recovering the full transcript requires SQL and its cold-history archive; preserve
uploaded attachment blobs too. Qdrant is a bounded derived index. Qdrant snapshots accelerate restoration but are not a
substitute for SQL backups. Reconcile any independently restored data before use.

Changing embedding model or revision is a new vector identity, even at the same
dimension. Use a deliberate new collection/profile and rebuild plan. Startup
rejects silent mixing rather than averaging incompatible embeddings. The shipped
release does not contain an automatic cross-model migration command.

Python dependency ranges are bounded but this is not a complete transitive lock.
`requirements-tested.txt` records the principal versions exercised in delivery.
Generate a deployment lock/image digest under your own dependency-update process,
then run the test suite. Docker base images use explicit major/minor tags, not
immutable digests. No claim of offline-reproducible image builds is made.


## Schema upgrades and recovery

`manage migrate` creates the current schema on an empty database, checks it on
subsequent runs, and upgrades a supported older revision in place in one transaction.
A refusal or a failed upgrade names the found revision and changes nothing. After an
upgrade, adopt each conversation with its original registration
([schema setup](sdk-upgrades.md#schema-setup-and-deployment)). Concurrent PostgreSQL
initializers serialize.

Execution profiles are immutable registrations: a different profile under the same
partition name fails at startup, before a recovery attempt. Restore the original
registration or explicitly reassign idle conversations to a new partition revision.
An active run, queued turn or nonterminal job blocks reassignment. Operator-only SDK
instances run no scheduler and cannot create/execute turns or supply profile changes.

Recovery refuses a job whose current registry no longer matches its immutable identity
digest and leaves it unstarted. A never-started mismatch stays `queued` with
`error_type="ExecutionIdentityMismatch"`; restoring the original registry permits
recovery without inventing an outcome. Foreground mismatch raises
`ExecutionIdentityError` and leaves the pending tool journal intact; the run enters
`needs_recovery`. A mismatch on an already-started attempt remains `uncertain`.

Full result archives are created under the conversation run lease. Operational purge
requires the complete archive and published outbox event, and retains the journal
lookup pointer. `jobs reconcile` reports queued rows as `recoverable`, not as dispatched;
a live SDK with the matching registry performs the actual recovery. Status includes
queued/running-only conversations, and scope is applied before reconciliation limits.

Database work uses a dedicated executor bounded by `database.workers`, separate from
blocking tool callbacks. Native completion owns capacity release, including when
shutdown or its caller is cancelled. PostgreSQL statement deadlines must be at least
one millisecond, so they cannot round down to the server's disabled value.

Execution and ownership deadlines carry process-monotonic snapshots taken alongside
the database clock; queue, commit, and dispatch latency do not grant a fresh budget.
A late remote handle from the same unresolved claim may be retained for host
reconciliation, but cannot replace an existing handle, cross claim generations, or
restart polling after supervision ends.


### Chat stream failure behavior

Chat SSE assembly retains no partial response after a stall or premature EOF. The
first chunk (and the response headers) is bounded by `timeout_seconds`; after the
first chunk only `stream_idle_timeout_seconds=30` bounds the gaps between events, so
a long generation is not cut off mid-stream. Set
`EndpointConfig(max_generation_seconds=...)` for an optional total cap; the default is
no cap. A server must emit a finish reason and `[DONE]`. Set
`EndpointConfig(stream=False)` for a server without streaming tool-call support, in
which case `timeout_seconds` bounds the whole attempt; embeddings continue to use JSON.

Connect-phase failures are safe to retry and always use the configured backoff.
A failure after sending is ambiguous and obeys `retry_ambiguous_transport`; enabling
it can invoke a generation twice. HTTP status retries and Retry-After handling are
unchanged.


### Admission operations

Redis becomes a required service when admission is enabled. Coordination failures
pause generation with `admission_unavailable`; a limits mismatch between workers or
an unknown queue key pauses with `admission_misconfigured`, which is an operator
error rather than a Redis outage. A long queue pauses with `provider_busy`. All three
retry durably without holding a worker. A 429 releases its
slot with Retry-After feedback, requeues at the front up to the configured number
of requeues, then defers durably. Other retryable HTTP statuses retain their local
provider retry policy. See [admission](admission.md) for dashboard signals and setup.

The Redis adapter is covered by its own gate, not the Compose image: the adapter
requires `essential-rate-limiter`, which is not published on PyPI, so the image cannot
install it. The Compose test command excludes
`tests/integration/test_admission_redis.py` and `test_admission_fair_redis.py`
explicitly (see the `CMD` in the `Dockerfile`) instead of letting them skip. Run that
gate where the extra is installable:

```bash
# a real Redis, and the adapter package from your index or a local checkout
docker run -d --rm --name perennial-redis -p 6379:6379 redis:7-alpine \
  redis-server --save '' --appendonly no
python -m pip install 'perennial-agent-sdk[admission]'   # or -e /path/to/rate_limiter

TEST_REDIS_URL=redis://127.0.0.1:6379/0 REQUIRE_INTEGRATION=1 \
  python -m pytest tests/integration/test_admission_redis.py \
                   tests/integration/test_admission_fair_redis.py
```

`tests/integration/guards.py` makes a missing dependency or service a **failure** when
`REQUIRE_INTEGRATION=1`, so a misconfigured gate cannot report success while running
nothing.


### Endpoint outages

Configure `SDKConfig.model_fallbacks` in priority order. Each endpoint has its own
client, admission queue and learned context profile. Set `context_window` on a
smaller fallback so prompt rendering and output reservation fit its capacity.
Only failures known not to have generated output trigger failover. Check
`model.endpoint.failover` and usage endpoint fields to identify the serving provider.
A refused connection or retryable HTTP status counts as a broken endpoint and trips
its circuit; queue pressure (`provider_busy`) and rate limiting
(`provider_rate_limited`) are saturation, not breakage — they move to the next
endpoint but never open the circuit. Circuits skip repeatedly unavailable endpoints
for the configured cooldown, then accept all requests again; one qualifying failure
immediately re-opens the circuit. The router is always present: a
single configured endpoint is a router of one, so an outage pauses the run with
`no_endpoint_available` and it resumes after the endpoint returns, exactly as it
would with fallbacks. When every tried endpoint was merely saturated, the run defers
with `provider_busy` (or `provider_rate_limited`) and the queue ETA drives the retry,
so a full queue is not reported as an outage.


## Archive storage

The archive is on by default. Set its location with
`SDKConfig(archive=ArchiveConfig(directory="/private/agent-archive"))` or `ARCHIVE_DIRECTORY`;
turn it off with `enabled=False` or `ARCHIVE_ENABLED=false`. It takes what the second-last
summary of a conversation covers: run detail and the text of its beats. Defaults: 30 days cold age,
500 messages and 8 MiB compressed per segment, a 64 MiB decoded cache, a
3600-second interval, and a 60-second budget per sweep (the sweep keeps archiving
eligible segments until that budget is spent). Each summarized stretch ages independently.
Never-summarized history stays hot. Events belonging to unfinished runs and unpublished
outbox records stay hot. `status()["archive"]` reports watermarks and segment counts.

`cache_max_bytes` bounds the cache by the size of the **decoded JSON text** of each
segment, not by the resident memory those rows occupy. Parsed Python objects — dicts,
lists, and per-row wrappers for `tool_calls` and `raw` — are commonly three to five
times larger than the text they came from, so plan resident memory at that multiple.
For example, a 64 MiB cache may hold segments totalling 64 MiB of JSON text but
occupy roughly 200–320 MiB while they are resident. Lower `cache_max_bytes` if the
archive worker's memory ceiling is tighter than that.

Back up the SQL database and archive directory together. Segments are unencrypted:
the directory needs the same access controls and at-rest encryption as the database.
The filesystem backend writes service-account-only files atomically and rejects paths
outside its root. Hosts may inject a synchronous `ArchiveStore` implementing
`put(key, bytes)`, `get(key)` and idempotent `delete(key)`; all calls run off the event
loop and outside SQL transactions. Retain access to existing segments even after
turning off new archiving. PostgreSQL autovacuum makes freed pages reusable; it does
not normally shrink database files.


## Conversation deletion

Cancel unfinished runs and jobs, then call the owner's `delete_conversation` or use
trusted `SystemScope`. Deletion is durable and idempotent across interrupted steps.
A conversation that another conversation names as `parent_id` cannot be deleted;
`ConversationHasBranches` reports the count, and the branches must be removed first.
A deleting row remains until Qdrant, SQL children and unshared blobs are removed;
maintenance retries failures. Inspect service error-type logs if storage is unavailable.
Uploaded files are owner-level: deletion removes the conversation's links, then file rows
no link references, then blobs no file row references. A file never linked to any
conversation is untouched. Shared archive blobs stay until the final manifest is removed.
Durable garbage-collection intents close the crash window between removing SQL references
and deleting files. Deleting an already removed ID raises the ordinary not-found error.

The same maintenance cycle collects an upload left `pending` by a crash once it is older
than `AttachmentConfig.pending_grace_seconds` (default 6 h). Its blob is removed only when
no other file row, ready or pending, uses that key. A `ready` file that was uploaded but
never used in a conversation is not expired automatically; remove such files through your
own retention job.


## Find and resolve stuck runs

Run operator commands with the same database, Qdrant collection, chunk profile,
admission namespace and archive directory as the service:

```sh
python -m perennial_agent.manage runs --older-than 60
python -m perennial_agent.manage runs --state paused --reason awaiting_generation_gate --owner authenticated-owner --json
python -m perennial_agent.manage queues --json
python -m perennial_agent.manage archive --conversation conv-1 --dry-run
python -m perennial_agent.manage archive --conversation conv-1
python -m perennial_agent.manage delete-conversation conv-1 --yes --json
```

`runs` defaults to `needs_recovery`, `failed`, `interrupted`, `waiting_tool`,
`waiting_authorization` and `paused`. It shows conversation/run/owner IDs, state,
reason, seconds since the last state update, tool count and uncertain execution keys.
Filter with `--state`, `--reason`, `--older-than`, `--owner` and `--limit` (1?1000).
The query uses the run state/update index and never selects transcript content or tool
arguments. Each command returns a plain table by default or stable JSON with `--json`.
These commands use trusted `SystemScope`; reserve them for authenticated operators.

For `needs_recovery` or an uncertain execution, first verify the external effect using
the execution key, then call `scope.resolve_tool(...)` with the verified result. Never
redispatch an uncertain side effect. For `waiting_tool`, submit the executor's result
with `scope.submit_tool_result(...)`; for `waiting_authorization`, apply the host's
decision using `scope.resolve_authorization(...)`. Resume an interrupted/failed run
only after resolving the cause. A generation-gate pause retries automatically; a host
may call `resume` after credit or provider capacity changes. Inspect `queues` to
distinguish provider saturation from endpoint failure. See [observability](observability.md).

`archive` runs one bounded sweep using the configured age and segment limits, even
when automatic archiving is disabled. `--dry-run` reports eligible ranges without
writing blobs or deleting rows. Without `--conversation`, it examines every
conversation with an eligible row until `sweep_budget_seconds` is spent. Delete
refuses without `--yes`, a live runner or any
unfinished run/job; cancel work first. Retry a partially completed deletion with the
same command after restoring storage connectivity.

Environment configuration for the operator matches the service: `ADMISSION_REDIS_URL`
(secret), `ADMISSION_NAMESPACE`, `ADMISSION_BUSY_THRESHOLD_SECONDS`,
`ADMISSION_RATE_LIMIT_REQUEUES`; optional `MODEL_RPM`, `MODEL_TPM`, `MODEL_RPD`,
`MODEL_QUEUE_KEY` and corresponding `EMBEDDING_*` values. `MODEL_FALLBACKS_JSON` is an
array of `EndpointConfig` objects for all configured fallback queues. Keep secrets in
the environment rather than command arguments. Archive settings include
`ARCHIVE_ENABLED`, `ARCHIVE_DIRECTORY` and `ARCHIVE_COLD_AFTER_DAYS`.

## Stored tool output

`ToolResultConfig` is available as `SDKConfig.tool_results`. Every field can be loaded
with `TOOL_RESULTS_<FIELD>` using an uppercase field name. Integer/float values are
validated; boolean settings accept `true`/`false`, and `TOOL_RESULTS_SUMMARY_ENDPOINT`
is an EndpointConfig JSON object. Defaults:

| Field | Default |
| --- | --- |
| inline_max_chars | 12000 |
| page_max_chars | 8000 |
| max_bytes | 104857600 |
| max_total_bytes_per_owner | null (no quota) |
| pending_grace_seconds | 21600 |
| regex_max_line_chars | 8192 |
| regex_overlap_chars | 512 |
| regex_scan_seconds | 10 |
| regex_max_mem_bytes | 8388608 |
| summarize | false |
| summary_context_turns | 3 |
| summary_max_output_tokens | 1500 |
| summary_max_chars | 6000 |
| summary_max_input_chars | 400000 |
| summary_max_requests | 8 |
| summary_timeout_seconds | 60 |
| summary_endpoint | null (main router) |

Results use the attachment backend selected solely by `PERENNIAL_ATTACHMENTS_BACKEND`
(local or s3). Keys start with `results/<owner hash>/<content hash>`. Preserve that
prefix alongside files when backing up SQL. A bounded stale-result sweep collects up
to 100 pending or unanchored records older than the grace period during normal
maintenance. Conversation deletion removes its result rows and collects unreferenced
blobs; branches share their ancestor's records through lineage.

`google-re2==1.1.20251105` is tested and mandatory. Alpine-based Python images are
unsupported (no musllinux wheels); the supplied Python images use Debian/glibc.
The old asynchronous byte limits and model cleanup configuration are removed. Job
retention and trusted operator/host cleanup remain available.

`MODEL_SYNTHETIC_TOOL_CALLS` configures the primary endpoint form: auto, always or never.

### Result integrity and failure handling

Only a canonical envelope backed by a ready row for the producing conversation and
execution is treated as SDK metadata. Application text resembling an envelope remains
ordinary output. Result creation timestamps use the database clock, matching stale sweeps.
An upload whose pending reservation was collected fails explicitly and must be retried;
it cannot recreate a ready row or bypass quota validation. Truncated or undecodable stored text
returns a retrieval error instead of a non-advancing cursor.

Summary reduction accounts only for the input chunks whose digests reach the final
request. Storage/summary event errors are logged as metadata failures and do not discard
an already-ready result. A failed synthetic-delivery event cannot discard a successful
provider response. Cleanup failures preserve the original write/commit exception.

Committed terminal job results, including quota prefixes without a blob row, are
recognized as already persisted when their foreground replies are committed.

Result coordination fences are checked in the SQL transactions that reserve, publish
and summarize output. A worker that loses ownership cannot change a successor's ready
reference; cancellation cleanup can still collect its own private pending upload.
