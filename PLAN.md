# Feature plan: parallel tool rounds, per-owner queue fairness, image and file input

Three independent features. Implement them in the order given, finishing each one
(code, tests, docs, full gate) before starting the next. Task 1 touches only this
repository; Task 2 also changes the rate limiter repository; Task 3 is the largest and
changes the schema.

Line numbers are from the checkout this plan was written against. Read the referenced
code before editing. Where the plan says "verify", the detail was not confirmed by
reading and you must check it rather than assume.

## Ground rules (apply to every task)

- Follow AGENTS.md: dev mode, no legacy fallbacks, no compatibility shims, no database
  migrations. Schema changes are allowed: edit `schema.py`, bump `SCHEMA_VERSION`, and
  the database is recreated. Never write upgrade code. Remove config fields and code
  paths a task makes obsolete instead of keeping them.
- Keep the existing safety rules: never log or put into events any provider response
  body, exception string, prompt, tool output, or attachment bytes. Use
  `safe_error_metadata` and allowlisted fields. Secrets are `SecretStr`.
- Comments state an invariant and the failure it prevents, never what the next line does.
- Every public method that takes a `conversation_id` lives on the scopes
  (`scopes.py`), never on `AgentSDK`. `OwnerScope` methods authorize first.
- New public names go in `continuum_agent/__init__.py`. Regenerate the contract
  snapshot with `UPDATE_CONTRACTS=1 python -m pytest tests/test_contracts.py` and check
  that the diff contains only what the task added or deliberately removed.
- Every behavior in this plan needs a test that fails without the change. A test must
  prove the behavior it names (for example, that two calls really overlapped in time),
  not merely that nothing raised.
- Gate after every task:
  ```sh
  python -m pytest -q -m 'not integration' --cov=continuum_agent --cov-fail-under=85
  python -m ruff check src tests examples
  python -m mypy src/continuum_agent
  python -m compileall -q src examples
  docker compose -f compose.test.yaml up --build --abort-on-container-exit --exit-code-from tests
  docker compose -f compose.test.yaml down --volumes --remove-orphans
  ```
- Update the docs each task names and the README. `docs/status.md` must only claim
  what tests verify.
- In the final report, state for each item what changed and which test covers it, and
  state plainly which gates were actually run.

---

## Task 1 — Parallel execution of the tool calls in one model response

### Current behavior

- `_execute_pending` (`sdk.py:1904-2034`) runs the calls of one response strictly one
  after another. Five independent two-second reads take ten seconds.
- Every external call passes through `ExecutionSupervisor.dispatch`, which refuses the
  call when capacity is exhausted (`execution.py:218-231`). Two limits apply
  (`config.py:146-147`), counted by `store.running_job_counts` (`store.py:1835`):
  - `max_running_jobs = 16` — running executions across **all conversations in the
    database**;
  - `max_running_jobs_per_conversation = 4`.
  A refused call is answered to the model as a tool error ("Capacity: ...").

### Required behavior

1. **The limit of 16 is per model response, never across responses or conversations.**
   - The number of calls one response may contain stays bounded by
     `AgentConfig.max_tool_calls_per_response` (16). That is the parallelism bound for
     a round: at most 16 calls of one response run at once.
   - Remove the database-wide cap: delete `AsyncToolConfig.max_running_jobs`, its
     environment variable, its validator and its branch in `admission_error`. No
     process-wide or database-wide limit on running tool executions may remain or be
     introduced. Hosts that need to protect a backend limit it in their executor.
   - Raise the `max_running_jobs_per_conversation` default to 16 and validate that it
     is at least `max_tool_calls_per_response`, so a full round can always run. It
     still bounds long-lived background jobs per conversation.
   - Keep `max_queued_jobs` and the retained-storage refusal unchanged.

2. **A tool declares that it is safe to run concurrently; the default is not.**
   - `ToolSpec.parallel_safe: bool = False` and `SkillSpec.parallel_safe: bool = False`
     (append after the existing fields so positional registrations keep their meaning).
   - `AgentSDK(..., parallel_safe_callbacks: frozenset[str] = frozenset())` for the two
     callback tools `run_command` and `execute_skill`; reject any other name.
   - The built-in history tools `search_history` and `read_history` are parallel safe.
     The job-management tools are not.
   - "Parallel safe" means only that concurrent calls do not interfere with each
     other. It does not mean idempotent, and nothing in this task may re-dispatch a
     call because of it.

3. **Batching preserves the order the model asked for.** Split the ordered pending
   calls into consecutive batches: a maximal run of consecutive parallel-safe calls is
   one concurrent batch; every other call is a batch of one. Batches execute in order.
   So `read, read, write, read` runs as `[read ‖ read]`, then `write`, then `read`.

4. **A batch runs in three phases.**
   - **Prepare (sequential, in call order).** For each call: the exposure check,
     argument validation, and `_authorize`, exactly as today. A call that is refused,
     invalid or denied gets its reply now only if every call before it in the round
     already has one; otherwise its outcome is held for the commit phase. If
     `_authorize` returns a wait (deferred authorization), the batch is cut short just
     before that call: the calls before it proceed, and the wait is returned after
     they are committed. Then journal each remaining call with `mark_tool_running`
     and its `tool.dispatched` event **before** anything is dispatched, so a crash
     mid-batch leaves every in-flight call recorded.
   - **Dispatch (concurrent).** One asyncio task per call. No threads. Bound the
     batch with a semaphore sized to the free per-conversation capacity
     (`max_running_jobs_per_conversation` minus executions already running for this
     conversation, at least 1), so calls beyond it wait inside the round instead of
     being refused with a capacity error. Do not cancel sibling calls when one fails:
     cancelling work that may already have had an effect only creates more uncertain
     outcomes. Use plain tasks and wait for all of them; `asyncio.TaskGroup` is wrong
     here because it cancels siblings.
   - **Commit (sequential, in call order).** Walk the batch in call order and apply
     today's per-call completion logic (`_finish`, `anchor_job_archive`,
     `_report_tool`). Replies are appended to the transcript in call order. Stop at the
     first call that cannot be committed:
     - it returned a pending record → `_continue_waiting`, return its wait;
     - it raised `RecoveryRequired` → report it as today and re-raise after the calls
       before it are committed.
     Calls after the stopping point that already finished are **not** lost and **not**
     re-dispatched: an external call's result is already durable in its job row, and
     the existing resume path (`sdk.py:1946-1967`, `_resolve_from_job`) commits it
     when the run continues. Verify this for a foreground result and add the test
     below. A history tool has no job row; on resume it is simply read again, which is
     safe because it has no effect.

5. **Control boundaries.** The suspend/cancel check (`_control_boundary`,
   `sdk.py:1935-1939`) runs before each batch, not between the calls of a batch. If
   the run's own task is cancelled while a batch is in flight, cancel every dispatch
   task, wait for them with the existing bounded cleanup, and let the existing
   cancellation handling (`sdk.py:866-876`) settle them as uncertain.

6. **Each call keeps its own lifecycle.** The 30-second foreground handoff, hooks,
   usage reporting, idempotency keys and per-call timeouts apply per call exactly as
   in the sequential path. Share one implementation of the per-call logic between the
   batch of one and the batch of many; do not fork it.

7. **Observability.** Add `"batch_size"` to the `tool.dispatched` event data. Add a
   telemetry histogram for batch size and keep the per-call dispatch span.

### Tests (`tests/test_parallel_tools.py`)

Use handlers that record start and end times on the event loop clock and wait on
events the test controls, so overlap is proven rather than inferred from duration.

- Two parallel-safe calls overlap in time; the same two calls without the flag do not.
- `safe, safe, unsafe, safe` runs as three batches in order; the unsafe call starts
  only after both earlier calls ended, and the last starts only after the unsafe one.
- Replies are committed in call order when the second call finishes first.
- 16 parallel-safe calls in one response all run; with 3 background jobs already
  running for the conversation, at most 13 overlap and none is refused.
- Two conversations each running a full round of 16 at the same time: all 32 run, and
  no "Capacity" refusal appears (the database-wide cap is gone).
- A response with 17 calls is still rejected by the existing over-limit handling.
- One call raises `RecoveryRequired` while its siblings succeed: the siblings before
  it are committed, the run stops for recovery, no sibling is cancelled, and after
  `resolve_tool` + `resume` the siblings after it are committed from their job rows
  with their executor invoked exactly once in total.
- One call returns `ToolPending`: the others complete, the run returns `waiting_tool`,
  and after `submit_tool_result` + `resume` every reply is present, in call order,
  with each executor invoked once.
- A deferred authorization on the third of four safe calls: the first two run and
  commit, the run returns `waiting_authorization`, the third and fourth are untouched.
- Cancelling the run during a batch cancels all in-flight handlers and leaves the run
  `interrupted` with those executions uncertain.
- A simulated crash after journaling and before any result (new SDK instance on the
  same database): every journaled call is found as uncertain/in-flight and none is
  dispatched again without host resolution.
- `search_history` and `read_history` issued together run concurrently.
- `parallel_safe_callbacks={"unknown"}` is rejected at construction.

### Docs

`docs/tools.md` (declaring a tool parallel safe, what the flag promises and does not),
`docs/api.md` (config changes, removed `max_running_jobs`), `docs/operations.md`
(capacity section), README feature list and the supervised-execution paragraph.

---

## Task 2 — Per-owner fairness in the admission queues

### Current behavior

Each endpoint queue is strictly first-in-first-out within its lane. In the limiter's
acquire script a job's position is its score in a sorted set, and the score is a
global sequence number (`redis_backend.py` `next_queue_seq` and the `ZADD ... seq`
calls near lines 451-496 and 1405-1450; the fixed-limit and adaptive scripts each have
their own copy). An owner who starts fifty agents fills the queue, and every other
owner waits behind all fifty.

### Design (decided): start-time fair queuing by owner, in the limiter

Round-robin between owners, first-in-first-out within one owner, implemented by
changing what the score means. No second queue, no extra Redis round trip.

### 2a — Rate limiter repository (`C:\git projects\rate_limiter`)

That repository has its own AGENTS.md (including keeping `.claude/skills/` in sync)
and its own gate (`pytest`, `ruff`, `mypy --strict`). Follow them. Bump the version to
`0.3.0`.

1. `acquire`, `slot`, `run`, `estimate` and `stats` accept `tenant: str | None = None`.
   A job without a tenant belongs to one shared tenant (the empty string).
2. Per model and per lane, keep a **virtual time** `V` (the tag of the most recently
   admitted job from that lane) and a hash of each tenant's last assigned tag. When a
   job is first enqueued:
   `tag = max(V, last_tag[tenant]) + 1`, then `last_tag[tenant] = tag`.
   The job's score in the lane's sorted set is derived from `tag`, with ties between
   tenants broken by the existing global sequence number so equal tags stay
   first-in-first-out. Design the encoding so it stays exact in a double (for example
   `tag * 2^20 + (seq mod 2^20)` is **not** acceptable if `seq` can wrap inside a
   live queue; state and test the bound you rely on).
3. When a job is admitted from a lane, set that lane's `V` to the job's tag.
4. Properties that must hold, each with a test:
   - With every job in one tenant (including the default), order is exactly
     first-in-first-out, identical to today.
   - Tenant A enqueues ten jobs, then tenant B enqueues one: B's job is admitted
     second, not eleventh.
   - Three tenants with many queued jobs each are admitted in rotation.
   - A tenant that was idle does not accumulate credit: after a long quiet period its
     first job is tagged from the current `V`, not from an old value.
   - `retry_to_front` still goes ahead of everything in its lane, and the priority
     lane is still served before the standard lane.
   - A re-enqueue of an already queued job (the heartbeat/poll path) keeps its tag.
   - Queue position and ETA returned to a waiter reflect the fair order, not arrival
     order.
5. Bound the per-tenant hash: remove a tenant's entry when its tag is not greater than
   `V` (it would be replaced by `max(V, ...)` anyway). Do this in the same script
   that advances `V`, in bounded batches, and in `cleanup_model`.
6. Apply the change identically to both scripts (fixed-limit and adaptive). Extend the
   queue-scale benchmark to confirm enqueue and admit stay `O(log n)`.
7. Fairness is by request count. Weighting by tokens or by plan is out of scope.

### 2b — SDK integration

1. `AdmissionRequest` gains `tenant: str | None`. `GenerationLifecycle.complete`
   passes a tenant derived from the conversation's owner
   (`generation.py:336-338`; the owner is already on `GenerationRequest.owner_id`).
2. Never send the raw owner ID to Redis. The tenant is
   `sha256(namespace + "\0" + owner_id)` truncated to 32 hex characters, computed in
   one helper in `admission.py`.
3. `RedisAdmissionGate.acquire` forwards `tenant`. Raise the `admission` extra to
   `essential-rate-limiter>=0.3,<0.4`.
4. Embedding requests carry no tenant (a batch can span owners) and share the default
   tenant on the embedding queue.
5. `AdmissionConfig.fair_by_owner: bool = True`. When false the SDK passes no tenant
   and every queue is first-in-first-out. This is a behavior switch, not a legacy path.
6. The in-memory fake gate used by the offline tests implements the same ordering rule
   so SDK-level fairness tests do not need Redis.

### Tests

- Offline, with the fake gate: owner A has ten runs waiting, owner B submits one, and
  B's generation is admitted second. With `fair_by_owner=False` it is admitted last.
- The tenant passed to the gate is the same for two conversations of one owner,
  different for two owners, and never contains the owner ID.
- Embedding acquisitions carry no tenant.
- Integration (`TEST_REDIS_URL`): the ten-versus-one case against real Redis through
  `RedisAdmissionGate`.

### Docs

`docs/admission.md` (fair ordering, what "position" means under it, the switch),
README admission section, limiter README and skills.

### Out of scope

Weighted shares, per-owner concurrency caps, and fairness of the internal wakeup
scheduler (`max_concurrent_resumes`).

---

## Task 3 — Image and file input

### Current behavior

Messages are text only: `messages.content` is a text column, `Message.content` is a
string (`types.py:37-49`), `run()` and `enqueue()` take `user_message: str`, the
Responses endpoint accepts only `input_text` (`responses.py:251-290`), and every
request sends `{"role": ..., "content": <string>}` (`Message.wire`, `types.py:51-68`).

### Scope

A user turn can carry attachments: images, text documents, and PDF documents. The
model sees them while that turn is in the active context. Out of scope: images or
files returned by tools, model-generated images, audio and video, fetching remote
URLs, and converting documents (OCR, PDF-to-text).

### Design (decided)

**1. Public API**

- `Attachment(data: bytes, media_type: str, name: str | None = None)` — a frozen
  dataclass in `types.py`.
- `run(...)` and `enqueue(...)` on the scopes gain
  `attachments: Sequence[Attachment] = ()`.
- The SDK never fetches a URL. A host that has a URL downloads it itself and passes
  the bytes. State this in the docstring; it is the server-side request forgery
  boundary.

**2. Validation (before anything is stored)**

`SDKConfig.attachments: AttachmentConfig` with `enabled: bool = False`,
`directory: str = "./attachments"`, `max_bytes_per_file` (default 20 MiB),
`max_files_per_message` (default 8), `max_bytes_per_message` (default 40 MiB),
`max_text_chars` (default 200 000), `image_tokens` (default 1600),
`cache_max_bytes` (default 64 MiB).

- With `enabled=False`, passing any attachment raises `ConfigurationError`.
- Accepted kinds, decided from the declared media type **and** confirmed by content:
  - `image`: `image/png`, `image/jpeg`, `image/gif`, `image/webp`; the leading bytes
    must match the format's signature.
  - `text`: `text/*`, `application/json`, `application/xml`, `application/yaml`; the
    bytes must decode as UTF-8 and stay within `max_text_chars`.
  - `document`: `application/pdf`; the bytes must start with `%PDF-`.
  Anything else is rejected with `ValueError` naming the media type only.
- `name` is display metadata: strip path components and control characters, cap at
  200 characters. It is never used to build a storage path.

**3. Storage**

- Blobs go to a blob store, not the database. Reuse the `ArchiveStore` protocol and
  `FilesystemArchiveStore` (rename the protocol to `BlobStore` and keep one
  implementation; update the archive code to the new name). The attachment store is
  a separate instance rooted at `AttachmentConfig.directory`, injectable through
  `AgentSDK(attachment_store=...)`.
- Schema (bump `SCHEMA_VERSION`):
  - `attachments(conversation_id, id, kind, media_type, name, byte_size, sha256, key,
    created_at)`, primary key `(conversation_id, id)`. `id` is `att_` plus the first
    24 hex characters of the content SHA-256, so the same file sent twice in one
    conversation is stored once.
  - `messages.attachments` — a JSON list of attachment IDs, in order, default `[]`.
- Blob key: `{sha256(conversation_id + ":" + archive_namespace)[:32]}/{sha256}`.
  Derive it only from stored values, never from caller input.
- Write order: validate → `put` blob → verify by reading back and comparing the
  SHA-256 → one transaction that inserts the attachment rows and the user message
  (inside `start_run`, so a retried request with the same `request_id` creates
  nothing twice). A crash before the transaction leaves an unreferenced blob at a
  deterministic key that the retry overwrites.
- Request idempotency: the run's `input_hash` (`store.py`, `start_run`) must cover the
  text and the ordered attachment digests, so the same `request_id` with different
  attachments is rejected like different text is today.
- Deletion, forking and cold storage:
  - Deletion removes attachment rows with the conversation (the generic
    table walk in `conversations.py` already covers any table with a
    `conversation_id`; verify) and removes blobs through the existing deletion-intent
    table. Generalize `archive_gc` with a `store` column (`"archive"`,
    `"attachments"`) rather than adding a second mechanism.
  - A fork copies the attachment rows referenced by the copied messages and points at
    the same blobs; a blob is deleted only when no attachment row in any conversation
    references its key.
  - Archived message segments carry the `attachments` ID list like any other column.
    Attachment rows and blobs stay where they are when messages go cold.

**4. What the model receives**

- `EndpointConfig.input_modalities: frozenset[str] = frozenset({"text"})`; allowed
  values `"text"`, `"image"`, `"document"`. Hosts enable `"image"` for a vision model
  and `"document"` only for an endpoint that accepts PDF file parts.
- A user message with attachments is sent with a list-valued `content`:
  - the text part first: `{"type": "text", "text": ...}`;
  - `image` → `{"type": "image_url", "image_url": {"url": "data:<media_type>;base64,<data>"}}`
    when the endpoint has `"image"`;
  - `text` → a text part, clearly delimited and labeled with the attachment's name
    and ID, always (every endpoint accepts text);
  - `document` → `{"type": "file", "file": {"filename": ..., "file_data":
    "data:application/pdf;base64,<data>"}}` when the endpoint has `"document"`.
- An attachment the selected endpoint cannot accept is replaced by a text
  placeholder, never dropped and never an error:
  `[attachment att_…: image/png "screenshot.png", 120 KB — not viewable by this model]`.
  The endpoint is chosen before rendering (failover already re-renders per endpoint),
  so a fallback without vision degrades to placeholders instead of failing the run.
- Messages without attachments are sent exactly as today, with string content.
- Loading: before rendering, load the blobs referenced by the active messages through
  a reader with a byte-bounded cache (`cache_max_bytes`), verifying the SHA-256 on
  load. `render_context` stays a pure function: it receives the loaded attachments as
  an argument. A missing or corrupt blob raises `ArchiveUnavailable`-style
  `AttachmentUnavailable`; the run pauses with reason `attachment_unavailable`
  rather than silently sending the turn without its file.

**5. Token accounting**

Base64 image data must never reach a token counter: the conservative counter measures
bytes and would count one image as millions of tokens, and a tokenizer chat template
may not accept image parts at all.

- Build a **counting view** of the rendered messages in which each image or document
  part is replaced by its text placeholder, and count that view.
- Add `image_tokens` per image part actually sent, and for a document part
  `ceil(byte_size / 4)` capped at a configurable `document_tokens_max` (default
  50 000). These are estimates; the existing overflow recovery corrects them from
  real rejections.
- Every place that counts a rendered prompt uses the same helper (the agent loop at
  `sdk.py` ~1264, compaction's before/after counts, context diagnostics). Find them
  all by searching for `counter.count(`.

**6. Compaction, history and search**

- Compaction is unchanged in mechanism. Once a turn is before the summary boundary it
  is no longer sent, so its attachments stop costing tokens.
- The summarization request renders the prefix through the same path, so images in
  the prefix are included when the summary endpoint has `"image"`, and are
  placeholders otherwise. Cap the images in one summary request at
  `summary_max_images` (default 8, newest kept as images, older ones as placeholders).
- `transcript_text` (`memory.py:50`), which backs `read_history`, the search index and
  chunking, appends one placeholder line per attachment to the message text. Bytes
  and base64 never enter chunks, Qdrant, or the transcript text.
- The model cannot re-open an old image through `read_history` (tool replies are
  text). The placeholder tells it that an attachment existed, its name and its type.

**7. Hooks, events and telemetry**

- `GenerationRequest.messages` (the hook snapshot) is the counting view: placeholders,
  no bytes. Add `GenerationRequest.attachments`: a list of
  `{id, kind, media_type, byte_size}`.
- The run-start event carries the attachment count and total bytes, nothing else.
  Nothing logs names, bytes or base64. Telemetry: a counter of attachments by kind
  and a histogram of bytes; no per-file attributes.

**8. Responses endpoint**

`responses.py` `_input_text` (~lines 251-290) currently accepts only `input_text`.
Extend the parser:

- `{"type": "input_image", "image_url": "data:<media_type>;base64,<data>"}` and
  `{"type": "input_file", "filename": ..., "file_data": "data:<media_type>;base64,<data>"}`
  are accepted when attachments are enabled.
- A non-`data:` URL (`http:`, `https:`, `file:`, anything else) is refused with a 400
  and an explicit message that the server does not fetch URLs. `file_id` references
  are refused.
- Enforce a request body limit sized for attachments (`ResponsesConfig`), and decode
  base64 strictly (reject invalid padding or characters).
- The request hash used for idempotency covers the attachment digests.
- The stored `responses.input_text` keeps only the text; attachments are stored once,
  through the SDK path above. Background responses must not hold attachment bytes in
  the `responses` row: persist them before the row is created, so a worker that picks
  the response up later (`responses.py` ~406) finds them through the run's input
  message. Verify the background path carefully and test it across two SDK instances.

### Tests (`tests/test_attachments.py`, plus additions noted)

- Validation: each accepted type; wrong signature for a declared image type; oversize
  file, too many files, oversize message; undecodable text; unsupported type;
  attachments passed while disabled.
- Storage: the same file twice is stored once; the blob is verified; a crash injected
  after `put` and before the transaction leaves no rows and the retry succeeds; the
  same `request_id` with different attachments is rejected.
- Rendering: with `"image"` enabled the provider request contains the `image_url`
  part with the correct data URL; without it, a placeholder; a text attachment is
  inlined; a PDF is a `file` part only with `"document"`; a message without
  attachments is byte-identical to today's request.
- Failover: primary with vision refuses connections, fallback without vision serves
  the run with placeholders.
- Token accounting: an image of several megabytes adds `image_tokens`, not its byte
  size; the prompt is not treated as an overflow; the counter never receives base64
  (assert on what a spy counter was given).
- Compaction: after the turn is summarized, the next request contains no image part
  and the attachment is not loaded; the summary request contains the image when
  supported and respects `summary_max_images`.
- History: `read_history` and the indexed chunk text contain the placeholder and no
  base64.
- Missing or corrupted blob: the run pauses with `attachment_unavailable`.
- Hooks and events: the hook snapshot and every event contain no base64 (search the
  serialized payloads for a sentinel byte sequence placed in the image).
- Isolation: owner B cannot cause owner A's attachment to be loaded; an attachment ID
  from another conversation is never resolved.
- Deletion removes rows and blobs; a fork reads the source's attachments; deleting
  the source keeps the fork's blobs; deleting both removes them.
- Cold storage: a conversation with attachments archives and reads back with its
  attachment IDs intact.
- Responses endpoint: `input_image` and `input_file` with data URLs work; remote URLs
  and `file_id` are refused; invalid base64 is refused; a background response
  processed by a second SDK instance sends the image.
- Integration (PostgreSQL): the storage, deletion and fork cases.

### Docs

New `docs/attachments.md` (types, limits, modalities, what the model sees, token
estimates, storage, security notes: no URL fetching, blobs unencrypted at rest and
needing the same protection as the database and archive, backups must include the
attachment directory). Update `docs/api.md`, `docs/responses-api.md`,
`docs/architecture.md` (storage), `docs/operations.md` (configuration, backup), README,
and add one example under `examples/`.

---

## Final verification

1. The full gate passes after each task and once more at the end.
2. The contract snapshot diff contains only: the new `parallel_safe` fields and
   `parallel_safe_callbacks`; the removal of `max_running_jobs`; `tenant` and
   `fair_by_owner`; the attachment types, config and scope arguments; `BlobStore`.
3. With no tool marked parallel safe, admission disabled, and attachments disabled,
   behavior is identical to the SDK before this plan except for the removed
   database-wide execution cap.
4. A fresh database initializes at the new `SCHEMA_VERSION`; an old one is rejected
   with the existing reset instruction.
5. Search the source for a remaining process-wide or database-wide limit on running
   tool executions; there must be none.
