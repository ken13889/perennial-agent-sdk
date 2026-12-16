# Current status

Owner scopes have structural authorization tests, owner-filtered listings, and tests
for stored owner propagation to hooks and tools on system-driven runs.

This page is the pointer for what has actually been verified in the current checkout.
Historical review and audit documents remain scoped to their own revisions; they are
not refreshed by changing dates.

## Current implementation

Schema 32 supports in-place upgrades from revisions 22 through 31 and validates the
resulting structure. Upgrades preserve existing work and may require the separate blob
sealing and archived-history migration passes; see [SDK upgrades](sdk-upgrades.md).
File uploads use owner-scoped encrypted storage and retryable pending-upload cleanup.
Large application results use bounded reference envelopes and scoped read/RE2 search;
optional summaries and background result delivery use the generation lifecycle.

Current regression coverage includes schema upgrades, file cleanup and upload parsing,
tool results, synthetic delivery and the execution/orchestration suites. Historical
validation reports below remain scoped to their original revisions.

Validation on 2026-11-15: **875 non-integration tests passed with 87.20% coverage**,
plus **74 live PostgreSQL/Qdrant/MinIO integration tests**. Lint, types,
API/event contracts and a freshly installed wheel smoke test passed. The additional
full-library review closes 13 findings with 20 new unit regressions and 22 focused
PostgreSQL regressions, including parallel cancellation, staging, reconfiguration
and file-reservation races. See the [full-library review and evidence](audits/2026-11-15-full-library-review.md).
The [preceding audit closure](audits/2026-11-15-sdk-audit-fixes.md) remains historical.

That validation excluded the optional Redis admission integration modules and did not
migrate existing project databases or produce a release. The harness's Linux
sandbox/Git/MCP release gate remains separate.

## Verified in this checkout

- Unit and integration-marked suites: run `python -m pytest -q -m 'not integration'`
  and the Compose integration stack. The current suite is the authority; counters in
  archived reports are evidence for their own commit only.
- Lint: `python -m ruff check src tests examples`.
- Types: `python -m mypy src/perennial_agent`.
- Installed-package validation: the `wheel` CI job builds the wheel, installs it into a
  clean directory outside the checkout, checks the import origin, and exercises public
  imports, prompt resources, schema initialization, and closure. The Compose test image
  installs the wheel without copying `src`, so its suite is also an installed-package
  check. Source-tree tests do not substitute for either.
- Release evidence: `RELEASE_MANIFEST.json` is produced by
  `python scripts/build_release.py`, which builds the wheel and records its SHA-256,
  size, the source commit, and a content-addressed digest of the source tree. Verify
  the artifact digest before distributing it; a mismatch means the manifest does not
  describe the wheel you have. `--allow-dirty` records an uncommitted tree explicitly
  instead of implying a release commit. The manifest ships with the container test
  image so release validation does not depend on a host checkout.

## Distributed orchestration (this checkout)

The orchestration layer is documented in [orchestration](orchestration.md) with a per-capability
status table. It is covered by `tests/test_pending_tools.py`, `test_tool_hooks.py`,
`test_run_control.py`, `test_signals.py`, `test_events_contract.py`, `test_responses.py`,
`test_responses_http.py` (real `uvicorn` socket and the official `openai` client),
`test_orch_persistence.py`, `test_orch_ops.py`, `test_background_pending.py` and
`test_examples.py` (the six examples, including a real two-process crash), and by
`tests/integration/test_orchestration_live.py` against real PostgreSQL (row locks, real
races). Streaming for the Responses endpoint is deferred; see [responses-api](responses-api.md).

## Documents

- [2026-11-08 structure audit](audits/2026-11-08-structure.md)
- [Architecture](architecture.md)
- [Operations](operations.md)
- [Public API](api.md)
- [Orchestration](orchestration.md), [lifecycle](lifecycle.md), [tools/hooks/usage](tools.md),
  [events/signals](events.md), [Responses endpoint](responses-api.md)

The historical `STRUCTURE_AUDIT.md` and `FINAL_REVIEW.md` describe earlier revisions.
Their findings were addressed or superseded by the current code and tests, and they
must not be read as an open-defect list.

Generation-gate tests verify restart-persistent backoff, manual and automatic retry,
summary deferral, hook-error retry, and Responses pause visibility.

Provider streaming tests verify fragment assembly, provider usage, incomplete-stream
rejection, connection closure on first-token/idle deadlines, and phase-aware retries.

Admission tests verify FIFO handoff, transition-only queue events, live status,
observer throttling, busy/unavailable deferral, 429 feedback/requeueing, and lease
settlement on success, error and cancellation. Owner fairness is covered offline by
`tests/test_admission_fair.py` (a new owner is admitted second, the switch restores
FIFO, tenants are stable per owner, embedding requests carry none) and against real
Redis by `tests/integration/test_admission_fair_redis.py`. In the limiter repository,
`tests/test_fair_queue.py` additionally proves refused jobs do not advance an owner's
tag and a limits reset discards stale tags; those tests enqueue deterministically and
were run ten times consecutively. The optional adapter has a
real-Redis integration test for callbacks, token feedback, shared backoff and
cumulative counts.

Parallel tool rounds are covered by `tests/test_parallel_tools.py`: overlap and
sequential default, batch order, in-order commits, a full round with capacity waits,
two conversations with no global cap, over-limit rejection, pending and recovery
siblings, deferred authorization, cancellation, crash journaling, history tools and
unknown callback rejection. Ordering is asserted from an explicit event log and asyncio
barriers, never from elapsed time, and a round that blocks all its calls uses a
foreground-yield threshold it cannot reach, so no result depends on machine speed. The
file was run 30 times consecutively with zero failures.

File tests (`tests/test_attachments.py`) cover the owner-scoped registry, any-type
acceptance (zip, `.docx`, PNG-named zip), one-blob/two-rows naming, cross-owner blob
isolation, the attachment handler (note rendering, once-only and retry across runs,
exception/timeout isolation, `None` as an answer, images never handled), lazy byte
loading (an unviewable file causes zero reads and a missing blob for one does not pause),
token accounting that never sees base64, history notices, owner scoping, deletion of
unreferenced files, the per-owner quota (refused before the blob is written), local/S3
backend selection with fail-closed configuration, concurrent `put_file` of one key, a
refcounted lock table that is empty after many distinct uploads, the pending→ready
upload protocol (a slow blob write stalls neither an unrelated run nor another upload;
both writers block past the lock timeout and still succeed; a pending row is invisible
to listing, retrieval and `FileRef`, and cleanup racing it keeps the blob; a crashed
pending row is collected and its blob removed only when unreferenced), and the
per-key cleanup guard (proved by a barrier, not by timing). `tests/test_multipart.py`
covers the upload parser:
UTF-8 and `filename*`, exactly one bounded file part, bounded fields and headers,
incremental 413, and cleanup on cancellation. `tests/test_files_api.py` exercises the
Files API with the official client: round trip, cross-owner, oversize, non-ASCII names,
streamed content and cursor stability.

The parallel-round suite also proves a handler-raised `CancelledError` is that call's
outcome and does not cancel its siblings.

`scripts/live_model_check.py` exercises the real configured endpoint. On 2026-11-12 it
completed text, image (`image_url` data URL), PDF (`file` part), placeholder and a
two-call parallel tool round (both calls overlapped in one response) against an
OpenAI-compatible `chat/completions` endpoint, and text, image and a two-call parallel
tool round against the same provider's `/responses` endpoint with
`reasoning={"effort": "low"}`, with no base64 in any hook snapshot. The chat endpoint
rejects function tools unless `extra_body={"reasoning_effort": "none"}` is set; the
Responses endpoint accepts tools with reasoning enabled. Results depend on the
provider, so this is evidence for that endpoint, not a guarantee for others.

The Responses-API adapter itself is covered offline by `tests/test_responses_model.py`:
chat-transcript to input-item translation (text, image, PDF, tool calls and tool
outputs), tool-schema mapping, non-streaming/`store: false` request shape, output-item
parsing into calls/text/reasoning/usage, incomplete to `length`, malformed output to
`ProtocolError`, and overflow classification.

Failover tests cover connection refusal, exclusion of ambiguous/protocol/overflow
failures, circuit opening and recovery, all-down deferral, summary failover,
endpoint-specific output windows and profiles, admission fallback, and concurrent
request-local routing.

Event delivery tests verify immediate same-process wakeup with a long safety poll,
the query/wait race, concurrent ordered delivery without duplicates, SQLite safety
polling, shared listener lifetime, and redacted thread reconnect behavior. PostgreSQL
integration tests cover external-process notification and recovery after terminating
the listener connection.


Archive tests cover cold/hot/straddling reads, event cursors, corrupt and missing
segments, crash-before-commit retry, independently aged stretches, bounded caching,
owner isolation, operational reference blocking, filesystem traversal and permissions,
and PostgreSQL watermarks. Runs with summarized archived prefixes continue without
loading cold segments.


Conversation-operation tests (`tests/test_conversation_operations.py`) verify
shared-history branching writes no message/chunk/summary/manifest rows, inherited reads
across hot and cold parent history, divergence, branch-of-branch normalization, depth
limits, branching while the parent has a run in progress, refusal to delete a parent
with branches, owner enforcement (no cross-owner override), summary reference through
the lineage, inherited attachment notes, search scopes that never cross the branch point,
branch-only row cleanup, no cold read during branch validation, refusal while the parent
is being deleted, and inherited messages becoming searchable after branch compaction.
`tests/test_responses.py` covers in-place continuation versus branching through
`previous_response_id`, three regenerations from one response, replay not branching,
concurrent continuations, cold-archived branching, `conversation` append semantics, and
that a refused continuation leaves no empty conversation;
`tests/test_conversations_api.py` covers the Conversations API, a 250-message walk in
both directions, pages spanning hot/cold/inherited history, exact-last-page `has_more`,
and concurrent appends. Live tests verify Qdrant deletion by conversation filter
preserves branched and unrelated points; PostgreSQL integration additionally proves
that a blocked blob write holds neither the only pooled connection nor a lock that a
concurrent upload of the same bytes needs, with both writers blocked past
`lock_timeout`.


Telemetry tests with an in-memory OpenTelemetry SDK verify the run/generation/tool
span tree, provider-only token metrics, observable queue snapshots, bounded labels and
prompt/tool/error sentinel redaction. The optional API-absent path and failing
instrumentation are tested as no-ops; Docker runs the SDK without the `otel` extra.


Operator tests verify state/reason/age/owner/limit filters, indexed single-query
inventory, uncertain execution keys, content-free JSON/table output, archive dry runs,
and required deletion confirmation. Live PostgreSQL tests exercise the JSON aggregate
query and the CLI through the configured SDK lifecycle.
