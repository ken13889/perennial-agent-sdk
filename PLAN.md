# Feature plan: resilience, admission queues, storage tiering, operability

The audit fixes that this file previously described are implemented and verified. This
plan contains ten feature tasks, numbered 0 to 9. Task 0 is implemented in the current
checkout; the recorded offline test gate passed with 555 tests. Tasks 1 to 9 remain
planned and independently shippable: complete each in order and pass the full gate
before starting the next. Later tasks reuse mechanisms from earlier ones (Task 0's
owner scopes are where every later conversation-scoped method lives; Task 1's durable
deferral is used by Tasks 3 and 4; Task 6's archive is used by Task 7; Task 8
instruments everything).

Line numbers are from the checkout this plan was written against. Read the referenced
code before editing; where the plan says "verify", the detail was not confirmed by
reading and you must check it rather than assume.

## Ground rules (apply to every task)

- Follow AGENTS.md: dev mode, no legacy fallbacks, no compatibility shims, no database
  migrations. Schema changes are allowed: edit `schema.py`, bump `SCHEMA_VERSION`, and
  the database is recreated. Never write upgrade code.
- Keep the existing safety rules: never log or put into events any provider response
  body, exception string, prompt, or tool output. Use `safe_error_metadata` and
  allowlisted fields. Secrets (Redis URL, API keys) are `SecretStr`.
- Match the existing comment style: comments state an invariant and the failure it
  prevents, never what the next line does.
- Every new optional dependency is a `pyproject.toml` extra, imported lazily, and the
  SDK must import and pass its offline tests without it.
- After Task 0, every public method that takes a `conversation_id` is added to the
  scope classes, never to `AgentSDK` itself. Wherever a later task writes
  `agent.some_method(conversation_id, ...)`, read it as a scope method.
- New public names go in `continuum_agent/__init__.py`. A deliberate public-API change
  regenerates the contract snapshot with
  `UPDATE_CONTRACTS=1 python -m pytest tests/test_contracts.py`; review the diff so it
  contains only what the task added.
- Gate after every task:
  ```sh
  python -m pytest -q -m 'not integration' --cov=continuum_agent --cov-fail-under=85
  python -m ruff check src tests examples
  python -m mypy src/continuum_agent
  python -m compileall -q src examples
  ```
  Then the live stack when Docker is available:
  `docker compose -f compose.test.yaml up --build --abort-on-container-exit --exit-code-from tests`
  followed by `down --volumes --remove-orphans`.
- Update the docs each task names, and the README's "What is implemented" list.
  `docs/status.md` must only claim what tests verify.

## Decisions already made (do not reopen)

- **No Kafka.** A run waiting for model capacity is already durable in SQL, so a broker
  would add a second source of truth and cannot report a per-item queue position.
  Admission uses the owner's Redis-backed `essential-rate-limiter`
  (`C:\git projects\rate_limiter`), which already provides per-key queues, priority
  lanes, exact position and ETA, adaptive limits, and cross-worker coordination.
- **No second PostgreSQL for cold data.** Two databases cannot commit atomically, and
  cold rows in PostgreSQL cost disk and index size, not RAM. Cold history moves to
  compressed immutable segment files behind a small storage protocol, with a manifest
  table in the one database.
- **No rehydration of cold data into hot tables.** Archived history is immutable, so it
  is served read-through with a bounded in-memory cache. Moving rows back would add
  write churn, a second timer, and a race with the archiver for no user-visible gain.
- **No run-level spend budget in the SDK.** Hosts enforce credit in the pre-generation
  hook; Task 1 makes a refusing hook a durable, self-retrying wait.
- **No history-index backfill** when history search is enabled on an old conversation.

---

## Task 0 — Owner binding on every conversation (implemented)

**Why:** The SDK treats a conversation ID as sufficient to read or drive a
conversation. If the host application has an authorization bug, one user can read
another user's history, hot or archived. Binding each conversation to an immutable
owner and checking it inside the SDK makes such a bug fail closed.

**Design:**

1. Schema (bump `SCHEMA_VERSION`): `conversations.owner_id String(128) NOT NULL`, set at
   creation and never updated, plus an index on `(owner_id, created_at)`. Validate
   owner IDs as 1-128 characters with no control characters. The owner ID is an opaque
   value from the host's authentication layer; the SDK never derives it from model
   output, tool arguments, or request bodies.
2. Replace the unscoped public API with two scopes. `AgentSDK` keeps only lifecycle
   (`__aenter__`, `close`), process-level properties, and the two factories:
   - `agent.as_owner(owner_id) -> OwnerScope` — for anything acting on behalf of a
     user. Every method that takes a `conversation_id` checks ownership first.
   - `agent.as_system() -> SystemScope` — for trusted infrastructure with no user: an
     external scheduler resuming what `list_runnable` returned, operators, the
     `manage` CLI. No ownership check. The explicit name makes every unchecked access
     greppable in host code.
   Both expose the conversation-scoped methods that exist on `AgentSDK` today
   (`sdk.py:560-3051`: `create_conversation`, `run`, `enqueue`, `resume`, `suspend`,
   `cancel`, `status`, `events`, `read_events`, `get_run_result`, `resolve_tool`,
   `submit_tool_result`, `resolve_authorization`, `submit_signal`, `pending_signals`,
   `pending_work`, the job methods, both `reconfigure_*` methods). Remove those methods
   from `AgentSDK`'s public surface entirely; do not keep forwarding aliases. Share one
   implementation between the scopes — the only difference is the authorization step.
3. Enforcement is one function used by every `OwnerScope` method before any other
   work: load the conversation's `owner_id` and compare it with
   `hmac.compare_digest`. A missing conversation and a conversation owned by someone
   else must be indistinguishable to the caller: raise the same error type with the
   same message for both (verify what a missing conversation raises today and reuse
   it; introduce `ConversationNotFound` if nothing suitable exists). Do not cache
   ownership: an ID deleted and recreated by another owner (Task 7) must not be
   reachable through a stale positive.
4. Creation. `OwnerScope.create_conversation` and any method that creates a
   conversation implicitly (verify whether `run` / `enqueue` do) stamp the scope's
   owner. If the ID already exists under another owner, the result is the same
   not-found error, never an "already exists" that would confirm the ID is taken.
   `SystemScope.create_conversation` requires an explicit `owner_id=` argument.
5. Secondary identifiers. Methods that also take a `run_id`, `job_id`,
   `execution_key` or `authorization_request_id` must resolve it **within** the
   authorized conversation. Audit each store query behind those methods and confirm it
   filters by `conversation_id`; fix any that looks the identifier up globally.
6. Cross-conversation listings: `list_runnable` and `reconcile_pending_tools`
   and `prune_orchestration_records` exist only on `SystemScope`.
   `list_pending_tools` / `list_pending_authorizations` on `OwnerScope` return only
   that owner's conversations (join on `owner_id`). Add
   `OwnerScope.list_conversations(limit, after)` returning the owner's conversations
   newest first, so a host can build a conversation list without its own index.
7. Internal work is unaffected: the scheduler, supervisor, embedding workers and
   compaction call internal methods directly and never go through a scope.
8. Propagate the owner to host callbacks so they can act per user without their own
   lookup: add `owner_id` to `ToolContext`, the tool-hook and lifecycle-hook contexts,
   and `GenerationRequest` (the Task 1 credit check needs to know whom to charge). It
   is trusted data, read from the conversation row.
9. Responses endpoint: the conversation is created and driven through
   `sdk.as_owner(principal.id)` (`responses.py:311-312`, `:374`, `:433`), so the
   existing per-response `principal_id` check (`responses.py:528`) is backed by the
   conversation-level check. Background drivers inside the endpoint use the owner
   scope as well, not the system scope.
10. Never put `owner_id` in metric labels (unbounded cardinality). It may appear in
    structured log fields and in durable events' existing `actor_id` where relevant.

**Tests:**

- A structural test that enumerates `AgentSDK`'s public attributes and fails if any
  accepts a `conversation_id` parameter, and one that enumerates `OwnerScope`'s public
  methods and, for each, calls it as owner B against owner A's conversation and
  asserts the not-found error. Drive this from introspection plus a small table of
  minimal valid arguments, so a method added later without a check fails the suite.
- Missing versus foreign conversation produce the same error type and message.
- Creating an ID that exists under another owner fails without revealing it exists.
- A `job_id`, `run_id` or `execution_key` belonging to owner A's conversation cannot be
  used through owner B's own conversation ID.
- `list_conversations`, `list_pending_tools` and `list_pending_authorizations` never
  return another owner's rows.
- `ToolContext.owner_id` and `GenerationRequest.owner_id` carry the stored owner, also
  on a run resumed by the internal scheduler and by `SystemScope.resume`.
- Responses: principal B cannot continue, read or cancel principal A's response
  (existing tests), and the underlying conversation is owned by the principal.
- Update the existing suite to obtain a scope in its fixtures; do not weaken any
  existing assertion while doing so.

**Docs:** README (replace the "IDs are not authentication credentials" paragraph with
the scope model and its limit: the SDK trusts the `owner_id` the host passes, so the
host must take it from its authenticated session), `docs/api.md`,
`docs/orchestration.md` (external scheduler uses `as_system()`), `docs/tools.md`,
`docs/responses-api.md`, and every example under `examples/`.

**Not in scope:** tenants, roles, sharing a conversation between owners, per-owner
queue fairness, and encryption per owner.

---

## Task 1 — Durable deferral when the pre-generation hook refuses

**Why:** A host checks credit in `GenerationHooks.before_generation` and raises when
there is none. Today that becomes `GenerationHookError`
(`generation.py:301-302`), which reaches the generic handler at `sdk.py:790-796` and
marks the run `failed`. The run must instead wait and retry with backoff until the
hook allows the generation, without holding a worker and across process restarts.

**Design:**

1. Add a public exception `GenerationDeferred(reason: str, retry_after_seconds: float | None = None)`
   in `errors.py`. `reason` is a short machine label (validate: 1-64 characters of
   `[a-z0-9_.-]`); it appears in events, so it must never carry free text.
2. `GenerationLifecycle.complete`: a pre-hook raising `GenerationDeferred` propagates
   unchanged. Any other pre-hook exception or timeout still becomes
   `GenerationHookError`. Usage-record and failure-hook delivery stay as they are
   (`phase="before_generation"`, `model_invoked=False`).
3. In `sdk.py`, both generation call sites (the agent call at ~1207 and the summary
   call inside compaction — find it through `_compact_context`) handle
   `GenerationDeferred` **and** `GenerationHookError` the same way. A hook failure never
   invoked the model, so retrying is always safe:
   - discard the prepared model request (`store.discard_model_request`), exactly as the
     overflow path does, so no job result is acknowledged for a prompt never sent;
   - do not count the attempt toward `max_steps` or the stalled-response streak;
   - pause the run with reason `awaiting_generation_gate`, recording the waiting reason
     the same way `_pause_for_background` does (`sdk.py:2547-2564`);
   - schedule a durable wakeup `retry_in` seconds ahead through the existing
     `conversation_work` machinery (`_bump_work` / `defer_work` in `store.py`).
4. Backoff: `retry_after_seconds` when the hook supplied it, otherwise exponential from
   `AgentConfig.gate_retry_base_seconds` (default 5) doubling to
   `gate_retry_max_seconds` (default 300), with ±10 % jitter. Retries are unbounded;
   the cap keeps a permanently refusing hook at one cheap hook call per five minutes.
   The attempt counter must survive a restart: add `gate_attempts` to
   `run_async_state` and reset it to 0 after any generation that reaches the model.
5. Add `awaiting_generation_gate` to `RESUMABLE_WAIT_REASONS` (`sdk.py:125`). Wakeups
   are currently consumed only when `async_tools.enabled` (`sdk.py:2406`); make the
   wakeup loop consume gate wakeups regardless of that setting, while job
   reconciliation stays conditional.
6. An explicit `agent.resume(conversation_id)` must retry immediately (the host calls
   it when the user refills). Verify the non-automatic path does not reject this
   reason, and that it does not leave a stale scheduled wakeup that double-runs: the
   automatic path revalidates under the lease at `sdk.py:749-761`, which should already
   make the late wakeup a no-op — add a test.
7. Emit `model.generation.deferred` with
   `{generation_id, cause: "deferred" | "hook_error", reason, attempt, retry_in_seconds}`.
   For `hook_error`, `reason` is the exception type name only.
8. Responses API: `responses.py:476-479` hides every reason in
   `RESUMABLE_WAIT_REASONS`. Change the exclusion to `awaiting_background_jobs` only,
   so a client sees `incomplete_details.reason == "awaiting_generation_gate"`.

**Tests:** hook defers twice then allows → run completes, two deferred events, model
called once; `retry_after_seconds` honored; backoff doubles and caps (patch the clock or
assert the scheduled delay, do not sleep); counter survives a simulated restart (new SDK
instance on the same database); explicit `resume` retries at once and the stale wakeup
is harmless; a hook raising `ValueError` is retried, not `failed`; deferral during
compaction; works with `async_tools.enabled=False`; update any existing test asserting
`failed` for a hook error.

**Docs:** `docs/api.md` (generation hooks, pause reasons), `docs/lifecycle.md`,
`docs/responses-api.md`, README hook paragraph with a credit-check example.

---

## Task 2 — Streaming generation with stall detection; safe connect-phase retries

**Why:** `OpenAICompatible.complete` sends `"stream": False` (`providers.py:195`) and
waits up to `timeout_seconds` for the whole body, so a dead endpoint is detected only
after the full timeout, and every transport failure is ambiguous.

**Design (provider-internal; the `ChatModel.complete` signature and `Completion` do not change):**

1. Config on `EndpointConfig`: `stream: bool = True`,
   `first_token_timeout_seconds: float = 60`, `stream_idle_timeout_seconds: float = 30`.
   `timeout_seconds` remains the total budget. `stream` is a capability switch for
   servers that cannot stream tool calls, not a legacy path; `EmbeddingConfig` ignores it.
2. With `stream=True`, send `"stream": true` and
   `"stream_options": {"include_usage": true}`, parse the SSE response, and assemble
   one `Completion`: concatenate `delta.content`; concatenate `delta.reasoning_content`
   or `delta.reasoning`; merge `delta.tool_calls` by `index` (first fragment carries
   `id`, `type`, `function.name`; `function.arguments` fragments concatenate); take the
   last non-null `finish_reason`; take `usage` from whichever chunk carries it.
   `Completion.raw` is a synthesized object shaped like a non-streaming response
   (`id`, `model`, `choices[0].message`, `usage`) so `build_usage_record`
   (`generation.py:160-170`) keeps working. Run the same validation the non-streaming
   path runs at `providers.py:204-231`; share the code, do not duplicate it.
3. A stream that ends without `[DONE]` or without a `finish_reason` is a transport
   failure, never a short answer. Partial output is discarded.
4. Timeouts: no first chunk within `first_token_timeout_seconds`, or a gap longer than
   `stream_idle_timeout_seconds` between chunks, aborts the request and closes the
   connection. Error statuses arrive before the stream starts; keep the existing
   status handling and `Retry-After` logic.
5. Classify transport failures by phase, for streaming and non-streaming alike:
   - **Connect phase** (`httpx.ConnectError`, `httpx.ConnectTimeout`): the request was
     never sent. Always retry with the existing backoff, regardless of
     `retry_ambiguous_transport`.
   - **After the request was sent** (read timeout, first-token timeout, idle stall,
     dropped stream): ambiguous; governed by `retry_ambiguous_transport` exactly as today.
6. Out of scope: exposing token deltas to hosts and SSE on the Responses endpoint.
   Structure the parser as an async generator of deltas consumed by an accumulator so
   that can be added later without rewriting it.

**Tests** (`tests/test_providers.py`, httpx mock transport with a streamed body):
content, reasoning and multi-fragment parallel tool calls assemble correctly; usage
taken from the final chunk; missing `[DONE]` and missing `finish_reason` raise; idle
stall and first-token timeout abort within the configured bound; `ConnectError` retries
with `retry_ambiguous_transport=False` while a mid-stream drop does not; HTTP 429 with
`Retry-After` unchanged; `stream=False` still works; a malformed tool-call fragment
raises `ProtocolError`.

**Docs:** `docs/api.md`, `docs/operations.md` failure behavior, README retry paragraph.

---

## Task 3 — Per-endpoint admission queues with adaptive rate limiting

**Why:** Many agents share few endpoints. Requests must queue per endpoint, the rate
must adapt to what each provider actually tolerates, and operators need queue length,
wait time and position to decide between more hardware, fewer agents, or more providers.

### 3a — Small change in the rate limiter (`C:\git projects\rate_limiter`)

That repository has its own AGENTS.md (including a rule to keep `.claude/skills/` in
sync with features) and its own gate (`pytest`, `ruff`, `mypy --strict`); follow them.

- The acquire Lua script already returns, on every wait poll,
  `{ "wait", sleep_ms, caller_eta_ms, position, priority_depth, standard_depth }`
  (`redis_backend.py:741` and `:1926`), but `RedisBackend.acquire` (`:4979-5073`) reads
  only `sleep_ms`. Add an optional `on_wait: Callable[[QueueEstimate], None] | None`
  parameter to `RedisBackend.acquire`, `DistributedRateLimiter.acquire` and `slot`,
  called on each wait poll with the decoded values. A callback exception must not break
  acquisition: catch it, log the type, continue.
- Add a monotonic `admitted_total` counter per model, incremented inside the admitting
  Lua path and returned in `ModelSnapshot`, so a dashboard can derive throughput from
  two snapshots.
- Bump the version to `0.2.0`, add tests beside `tests/test_redis_limiter.py`, update
  the README and the matching skills.

No extra Redis round trips are introduced: position comes from polls the waiter
already makes.

### 3b — SDK integration

1. New module `admission.py` with no third-party imports:
   - `AdmissionGate` protocol: `acquire(request, on_wait) -> AdmissionLease`,
     `stats(queue_key) -> QueueStats`, `aclose()`.
   - `AdmissionLease.complete(outcome)` where the outcome is success (with total and
     output tokens), rate-limited (with optional retry-after), error, or released.
   - `AdmissionBusy(eta_seconds, queue_position)` and `AdmissionUnavailable`.
   - `AdmissionRequest(queue_key, estimated_tokens, priority, job_id)`.
2. New module `admission_redis.py`: `RedisAdmissionGate` adapting
   `DistributedRateLimiter`, imported lazily. Map `ModelBusyError` → `AdmissionBusy`;
   Redis/coordination errors → `AdmissionUnavailable`; lease completion →
   `CompletionFeedback` (`RATE_LIMITED` with `rate_limit_retry_after_seconds` for 429).
   Extra: `admission = ["essential-rate-limiter>=0.2,<0.3"]`; add a mypy
   `ignore_missing_imports` override for it. For local development install it with
   `pip install -e "C:\git projects\rate_limiter"`.
3. Config: `SDKConfig.admission: AdmissionConfig` with `redis_url: SecretStr | None`
   (None disables the feature entirely; behavior is then exactly as today),
   `namespace`, `busy_threshold_seconds` (default 120), and `rate_limit_requeues`
   (default 3). Per endpoint, on `EndpointConfig`: optional `rpm`, `tpm`, `rpd` (all
   None → the limiter's adaptive mode) and `queue_key: str | None`. The default queue
   key is the normalized base URL plus the model name; an explicit `queue_key` lets
   several models share one queue or several API keys split one URL. `AgentSDK` also
   accepts an injected `admission_gate=` for tests and custom backends.
4. Chat path, in `GenerationLifecycle.complete`, after the pre-hook and around the
   model call:
   - acquire with `estimated_tokens = estimated_input_tokens + max_output_tokens`
     and `job_id = generation_id`;
   - `AdmissionBusy` → raise `GenerationDeferred("provider_busy", retry_after_seconds=eta)`
     (capped at `gate_retry_max_seconds`). Task 1 then pauses the run durably and frees
     the worker instead of holding a coroutine in a long queue;
   - `AdmissionUnavailable` → `GenerationDeferred("admission_unavailable")`. Admission
     fails closed: running ungated while Redis is down would stampede the provider.
     Document that Redis becomes a required service once admission is enabled;
   - on success complete the lease with reported tokens; on any other exception
     complete it as an error; on cancellation release it.
5. HTTP 429 with a gate present: the limiter owns backoff. Give `OpenAICompatible` a
   constructor flag `defer_rate_limits` (set by the SDK when a gate exists) that makes
   `_post` raise a new `ProviderRateLimited(retry_after_seconds)` on the first 429
   instead of sleeping while holding a slot. The lifecycle completes the lease as
   rate-limited, re-acquires at the front of the queue, and after `rate_limit_requeues`
   attempts raises `GenerationDeferred("provider_rate_limited")`. Other retryable
   statuses keep their local retry inside the held slot.
6. Embeddings: gate the embedding worker's `embed` calls (`memory.py`) on the embedding
   endpoint's queue key, standard priority, no events.
7. Queue visibility, designed so cost does not grow with waiters:
   - Durable events only on transitions: `model.queue.entered`
     `{generation_id, queue_key, position, eta_seconds}` on the first wait callback and
     `model.queue.admitted` `{generation_id, queue_key, waited_seconds}`. A request
     admitted without waiting emits neither.
   - Live position is never written to SQL. Each waiter's latest
     `{queue_key, position, eta_seconds, waiting_since}` is kept in an in-process
     registry updated by `on_wait`, returned in `agent.status(conversation_id)` under
     `queue`, and pushed to an optional `on_queue_update` observer only when the
     position changes and at most once per second per waiter.
   - `agent.queue_stats()` returns, per configured queue key, depth by lane, running
     count, ETA for a new arrival, `admitted_total`, and the adaptive fields from the
     limiter snapshot (target/effective rpm, cooldown, backoff). It reads Redis
     snapshots, so any process can serve a dashboard with it.
   - `queue_key` values contain a URL: strip credentials and query strings before they
     reach events or logs (reuse the normalization at `generation.py:269-273`).
8. The dashboard itself is not part of the SDK. Task 8 exports these numbers as
   metrics; Task 9 adds a CLI view.

**Tests:** offline tests use a fake in-memory `AdmissionGate`: FIFO order; entered and
admitted events only when a wait happened; status shows live position; observer is
throttled; busy → run pauses with `awaiting_generation_gate` and resumes later;
unavailable → deferred, not failed; 429 requeues then defers; lease always completed or
released on success, error and cancellation (assert no leaked lease); admission disabled
→ zero behavior change. Adapter tests use `pytest.importorskip("essential_rate_limiter")`
and a real Redis only when `TEST_REDIS_URL` is set (integration marker).

**Docs:** new `docs/admission.md` (model, events, sizing guidance: growing depth with a
flat effective rpm means the provider is the limit; depth near zero with idle agents
means spare capacity), `docs/operations.md`, README.

---

## Task 4 — Endpoint failover

**Why:** One chat endpoint means a provider outage stops every run.

**Design:**

1. `SDKConfig.model_fallbacks: tuple[EndpointConfig, ...] = ()`. Each endpoint keeps its
   own client, queue key (Task 3) and learned context profile. Verify that
   `ContextBudgetPolicy` profiles are keyed by endpoint and model so capacity learned
   on one endpoint is never applied to another; add an optional
   `EndpointConfig.context_window` override (None → `AgentConfig.context_window`) so a
   smaller fallback model is rendered within its own window.
2. A `FailoverChatModel` (or equivalent inside the lifecycle) tries endpoints in order.
   Move to the next endpoint only when the current one **certainly did not generate**:
   connect-phase failure after its retries, retryable HTTP status after its retries,
   `AdmissionBusy`, or rate-limit requeues exhausted. Never fail over on an ambiguous
   transport failure, a context overflow, a protocol error, or a 4xx rejection.
3. Circuit breaker per endpoint, in process: after `failover_trip_failures` (default 3)
   consecutive qualifying failures the endpoint is skipped for
   `failover_cooldown_seconds` (default 30), then probed by the next request.
4. The prompt must be re-rendered for the endpoint actually used when windows differ;
   the simplest correct structure is to choose the endpoint before rendering and
   restart the render loop on failover. Record the endpoint that served each generation
   in the usage record (`response_model` exists; add the normalized endpoint) and in
   `model.generation.completed`; emit `model.endpoint.failover`
   `{from, to, cause}` with normalized URLs.
5. When every endpoint is unavailable, raise
   `GenerationDeferred("no_endpoint_available")` so the run waits (Task 1) instead of failing.

**Tests:** primary refuses connections → fallback serves, events recorded; ambiguous
timeout does not fail over; breaker opens, skips, then recovers; all down → deferred
and later completes; summary generations fail over too; different context windows
render within each endpoint's limit.

**Docs:** `docs/operations.md`, `docs/api.md`, README.

---

## Task 5 — Push-based event delivery

**Why:** `EventBus.watch` polls SQL every 250 ms per follower (`events.py:55-67`).

**Design:**

1. An in-process `EventSignals` hub: `wake(conversation_id)` and an awaitable
   `wait(conversation_id, timeout)`. `EventBus.notify` wakes the hub, so same-process
   followers react immediately on every database, including SQLite.
2. PostgreSQL: `Store._event` (`store.py:470`) issues
   `pg_notify('continuum_events', conversation_id)` in the same transaction as the
   insert, so the notification is delivered exactly when the row becomes visible.
   One listener **per process**, not per follower, runs `LISTEN` on a dedicated
   autocommit psycopg connection and wakes the hub.
3. Run the listener in a dedicated thread using psycopg's synchronous
   `connection.notifies(timeout=...)` and `loop.call_soon_threadsafe`. Do not use
   psycopg's async connection: it does not work on the Windows default event loop,
   which this project's development machine uses.
4. Notifications are hints; the cursor query remains the source of truth. `watch`
   waits on the hub with a safety poll (5 s on PostgreSQL with a live listener; the
   current 0.25 s otherwise). On listener disconnect: reconnect with capped backoff,
   fall back to the 0.25 s poll while down, and wake every waiter after reconnecting
   because notifications sent meanwhile were lost.
5. Start and stop the listener with the SDK lifecycle; shutdown must be bounded like
   the other stages at `sdk.py:354-372`.
6. Remove the follower-load caveat this replaces from `docs/operations.md`.

**Tests:** same-process emit wakes a follower without waiting for the poll (assert
latency well under the poll interval using a long poll setting); events are never
skipped or duplicated under concurrent emits; SQLite path unchanged; integration test
on PostgreSQL with two SDK instances proving cross-process wake and recovery after the
listener connection is killed.

---

## Task 6 — Cold tier for old history

**Why:** The transcript is permanent and only grows. History before the summary
boundary is never needed for a prompt; it is read only by `read_history`, search-hit
expansion, and a user scrolling back. It should leave the hot database after a
configurable age while staying readable, slower, on demand.

**Design:**

1. `ArchiveStore` protocol: `put(key, data)`, `get(key)`, `delete(key)`. Built-in
   `FilesystemArchiveStore(root)` writing atomically (temporary file, fsync,
   `os.replace`). Hosts can inject an object-store implementation through
   `AgentSDK(archive_store=...)`. All blob I/O runs outside database transactions and
   off the event loop.
2. `SDKConfig.archive: ArchiveConfig` — `enabled=False`, `directory`,
   `cold_after_days=30`, `segment_max_messages=500`, `segment_max_bytes=8 MiB`,
   `cache_segments=32`, `sweep_interval_seconds=3600`, `sweep_batch=20`.
3. Schema (bump `SCHEMA_VERSION`):
   - `conversations.archived_until` and `conversations.events_archived_until`
     (BIGINT, default 0): IDs `1..N` live only in segments. Archiving is always a
     contiguous prefix, which makes the read path a single comparison.
   - `archive_segments(conversation_id, stream, first_id, last_id, key, sha256,
     byte_size, row_count, created_at)`, primary key
     `(conversation_id, stream, first_id)`, `stream` in `{"messages", "events"}`.
   - Remove the foreign keys that point at `messages` from `tool_executions`,
     `history_chunks`, `async_jobs` and `async_job_deliveries`
     (`schema.py:154, 170, 257, 287`): those rows may now outlive the hot message row.
     Keep their `conversation_id` foreign keys.
4. Segment format: gzip-compressed JSON Lines (stdlib only). First line is a header
   `{format: 1, conversation_id, stream, first_id, last_id}`; each following line is
   one full row. A messages segment also carries the `tool_executions` rows whose
   `assistant_message_id` is in range, tagged by type, because they are deleted with
   their messages. Key: `{sha256(conversation_id)[:32]}/{stream}/{first_id}.jsonl.gz` —
   deterministic by start, so a crashed attempt is simply overwritten by the retry and
   no orphan can accumulate.
5. Each summarized stretch ages on its own timer. A messages segment is eligible when
   all of these hold:
   - it starts at `archived_until + 1` and ends at or before `summary_until`;
   - its **newest** message is older than `cold_after_days`;
   - no message in it is still referenced by live operational state: a non-terminal
     `tool_executions` row, an unpurged `async_jobs.transcript_message_id`, an
     `async_job_deliveries.message_id`, or a waiting `tool_continuations` row. Stop the
     prefix just before the lowest such message. Audit every direct `messages` query in
     `store.py` (lines ~672, ~818, ~852, ~1793, ~1885) and confirm each can only touch
     messages this rule keeps hot.
6. Crash-safe sequence, performed under the conversation lease (if a runner holds it,
   skip the conversation this sweep): serialize → `put` → `get` and verify the SHA-256
   → one SQL transaction that re-checks eligibility, inserts the manifest row, deletes
   the hot rows and advances the watermark. A crash before the transaction leaves the
   hot rows untouched.
7. Read-through: `Store.read_messages` (`store.py:454`) and `list_events`
   (`store.py:515`) consult the watermark; a range reaching below it loads the needed
   segments through an `ArchiveReader` with an LRU of decoded segments, verifies the
   SHA-256 on load, and merges with hot rows in ID order. A missing or corrupt segment
   raises a new `ArchiveUnavailable` error; never return a silently shortened history.
   Callers above the store (`read_history`, search expansion, the Responses `_output`,
   event replay) need no change — verify by test.
8. Events stream: same mechanism, prefix by age, bounded so that no event at or after
   the oldest unfinished run's first event, and none referenced by an unpublished
   `async_job_outbox.event_id`, is archived.
9. The sweep runs from the existing scheduler maintenance cycle (`sdk.py:2422-2433`),
   bounded by `sweep_batch` per cycle. Add `archived_until` and segment counts to
   `agent.status()` and emit `history.archived` `{stream, first_id, last_id, bytes}`.
10. Isolation. The archive adds no new way to address data: a segment is reachable
    only through the manifest rows of the conversation ID the caller passed, exactly as
    hot rows are reachable only through that ID, and that ID has already passed the
    Task 0 ownership check before any read reaches the store.
    - A blob key is always read from a manifest row selected by `conversation_id`. It
      is never built from, or accepted as, caller or model input, and no public method
      takes a key or path.
    - The manifest row is the authority that binds a blob to a conversation, and its
      SHA-256 is verified on every load. The header's `conversation_id` is
      informational only (a fork legitimately reads a blob written by its source), so
      it must not be used as an access check.
    - Cache entries are keyed by `(conversation_id, stream, first_id)`, never by blob
      key alone, so a cached segment cannot be served to a different conversation.
    - Keys contain only a hash of the conversation ID, so an ID containing path
      separators or `..` cannot escape the archive root. `FilesystemArchiveStore` also
      rejects any key that resolves outside its root, and creates files readable by
      the service account only.
    - Segments are stored unencrypted. Document that the archive location needs the
      same access control and at-rest encryption as the database.
11. Not in scope, by decision: rehydration into hot tables; archiving conversations
    that were never summarized (they are bounded by one context window each);
    archiving `summaries`, `summary_attempts` or `history_chunks`.

**Tests:** archive then read every range shape (all cold, all hot, straddling) and get
identical `Message` objects to before archiving; `read_history` and event replay with a
cursor work across the boundary; a referenced message blocks the prefix; a crash
injected after `put` and before the transaction leaves a fully readable conversation
and the retry succeeds; corrupted and missing segments raise `ArchiveUnavailable`; a
run on a conversation with an archived prefix resumes without loading any segment,
writes its new messages to the database, compacts and completes normally; the stretch
that this new compaction summarizes is not eligible until its own newest message is
older than `cold_after_days`, and then archives as a second segment contiguous with the
first; with two conversations archived, every read API called with one conversation's
ID returns only that conversation's rows, including when both segments are cached and
when the IDs differ only by path-like characters; owner B reading owner A's archived
conversation through `OwnerScope` gets the not-found error and no segment is loaded; a
key resolving outside the archive root is rejected; the LRU is bounded; both SQLite and (integration) PostgreSQL.

**Docs:** `docs/architecture.md` (storage tiers, why not two databases),
`docs/operations.md` (configuration, backup must include the archive directory,
PostgreSQL reclaims the freed space through autovacuum for reuse rather than shrinking
files), README.

---

## Task 7 — Conversation deletion and forking

Both methods exist on `OwnerScope` and `SystemScope` (Task 0). On `OwnerScope`, a fork
requires the caller to own the source, and the fork gets the same owner. Forking to a
different owner is possible only through `SystemScope` with an explicit `owner_id=`.

**Deletion — `await agent.delete_conversation(conversation_id)`:**

1. Refuse with the existing busy/pending errors when a runner is live or a run is
   unfinished; the host cancels first. Take the conversation lease.
2. Record durable intent first: set `conversations.status = "deleting"`. Every entry
   point that starts or resumes work refuses a `deleting` conversation, and
   `list_runnable` excludes it.
3. Then, each step idempotent: delete the conversation's Qdrant points by filter;
   delete its archive segments (only blobs no other conversation's manifest references
   — see forking); delete all SQL rows for the conversation in one transaction in
   dependency order, including `responses`, `signals`, `events`, jobs, outbox, leases
   scoped to it, and finally the conversation row. Derive the table list from
   `schema.metadata` so a table added later cannot be forgotten; add a test that fails
   when any table with a `conversation_id` column is left with rows.
4. A crash mid-way leaves `deleting`; calling `delete_conversation` again finishes it,
   and the maintenance sweep retries such conversations.
5. Returns counts of what was removed. No durable event is emitted, because the event
   log is deleted too; log one structured line with counts only.

**Forking — `await agent.fork_conversation(source_id, new_id, *, through_message_id=None)`:**

1. `through_message_id` defaults to the latest message and must be a clean boundary:
   every assistant tool call at or before it has its reply at or before it, and it is
   not inside an unfinished run. Otherwise raise `ValueError` naming the nearest valid
   boundary.
2. In one transaction create the new conversation with the source's system prompt,
   `history_search` setting and identity context; copy messages `1..N` preserving IDs
   with `run_id` cleared; copy the summary chain valid at `N` (latest summary with
   `through_id <= N`) and set `summary_until` / `summary_id`; copy context checkpoints;
   set `next_message_id = N + 1`. Do not copy runs, events, jobs, signals or responses.
3. Archived prefix: copy the manifest rows pointing at the same blobs. Segments are
   immutable, so sharing is safe; deletion (above) removes a blob only when no manifest
   row in any conversation still references its key, checked in the same transaction
   that removes the manifest rows.
4. Search index: copy the source's active `history_chunks` for messages `<= N` with
   new IDs and both ready flags false, and enqueue them through the same path
   compaction uses (`memory.py:114-122`, `store.stage_chunks` / `chunks_to_sync`), so
   the fork's index is rebuilt by the normal workers. Verify how that sync is triggered
   and trigger it for the fork.
5. Emit `conversation.forked` on the new conversation with `{source_id, through_message_id}`.

**Tests:** delete removes every row, every Qdrant point (integration) and unshared
segments; a crash between steps is finished by a second call; deleting while a run is
active is refused; a fork continues independently and never changes the source; a
boundary inside a tool round is rejected; a fork of a conversation with an archived
prefix reads its full history; deleting the source keeps the fork readable, and
deleting both removes the shared blobs.

**Docs:** `docs/api.md`, `docs/operations.md` (data deletion), README.

---

## Task 8 — OpenTelemetry tracing and metrics

**Design:** extra `otel = ["opentelemetry-api>=1.27,<2"]`; API only, the host installs
and configures the SDK and exporters. One module `telemetry.py` exposes thin helpers
that are no-ops when the package is absent; no other module imports OpenTelemetry.

- **Spans:** run (`agent.run`), generation attempt, admission wait, tool execution,
  compaction, archive sweep. Attributes are IDs, counts, durations, the normalized
  endpoint, model, finish reason, pause reason, and error type only — never content,
  arguments, or exception messages. Propagate `correlation_id` as an attribute.
- **Metrics:** generations (by endpoint, kind, outcome); token counters from
  provider-reported usage only; generation and time-to-first-token histograms; queue
  wait histogram and queue depth, running count and effective rpm gauges per queue key
  (observable gauges reading the Task 3 snapshot, not a polling task per queue);
  deferrals by reason; failovers; runs by terminal or paused reason; compactions;
  lease losses; archive bytes and segments; event-listener reconnects.
- Keep label cardinality bounded: never label by conversation, run, or request ID.

**Tests:** with the package absent everything is a no-op (the default CI environment
proves this); with the API installed and an in-memory reader, a run produces the
expected span tree and metric points, and no attribute contains prompt or tool text
(assert against a sentinel string placed in the prompt and a tool result).

**Docs:** new `docs/observability.md` with the metric and span catalog and a sample
dashboard layout for capacity decisions.

---

## Task 9 — Operator commands

`python -m continuum_agent.manage` (commands are dispatched in `manage.py:199`) gains:

- `runs [--state S] [--reason R] [--older-than SECONDS] [--limit N] [--json]` — runs
  that need attention: `needs_recovery`, `failed`, `interrupted`, `waiting_tool`,
  `waiting_authorization`, and `paused` with its reason, showing conversation, run,
  state, reason, age and, for uncertain tools, the execution key the host must resolve.
  Back it with one indexed store query; add the index it needs.
- `queues [--json]` — the `agent.queue_stats()` table from Task 3.
- `archive [--conversation ID] [--dry-run]` — run one archive sweep or report what is eligible.
- `delete-conversation ID --yes` — Task 7's deletion; refuses without `--yes`.

The CLI is operator tooling and uses `SystemScope`; `runs` shows each conversation's
`owner_id` and accepts `--owner` as a filter.

Output is a plain table by default and stable JSON with `--json`. No command prints
message content, tool arguments, or secrets. `manage.py` is excluded from coverage, so
put the logic in tested SDK/store methods and keep the CLI a thin formatter.

**Docs:** `docs/operations.md` runbook: how to find and resolve stuck runs.

---

## Final verification

1. Full offline gate and the Docker integration stack pass (commands in Ground rules);
   coverage stays at or above 85 %.
2. `examples/` still run; add one example each for the credit-gate hook (Task 1) and
   admission with queue-position display (Task 3).
3. The contract snapshot diff contains only the names these tasks introduce.
4. A fresh database initializes at the new `SCHEMA_VERSION`; an old one is rejected
   with the existing reset instruction.
5. With `admission`, `archive`, fallbacks and the `otel` extra all disabled or absent,
   behavior is identical to the pre-plan SDK apart from Tasks 0, 1, 2 and 5.
6. Grep the repository for `as_system(`: every use outside tests is in the `manage`
   CLI, an orchestration example, or documented operator code.
