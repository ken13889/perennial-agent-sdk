# Implementation audit and remediation plan

Audit date: 2026-11-07 (Asia/Riyadh).
Audited revision: `8e1ca64` (`first`), with a clean tracked working tree at the start
of the audit. Locations below refer to that revision; line numbers will move.
Scope: supervised execution, SDK integration, SQL lifecycle, delivery, cancellation,
retention, public contracts, examples, and verification against `PLAN.md`.

## Assessment

The implementation has useful foundations: an opt-in effective tool surface,
conversation-scoped lookups, permanent transcript storage, a separate supervisor,
job records, completion/work records, and tests for normal foreground/background
behavior. The compaction boundary now distinguishes SDK messages from user requests.

It does **not** yet satisfy the plan's resilience guarantees. Confirmed problems
include lost user input, unread result loss, false cancellation confirmation,
ineffective deadlines, premature retrieval acknowledgement, and incomplete recovery.
Do not enable this feature for production workflows with important side effects
until the release-blocking lifecycle issues below are fixed and regression-tested.

This file is a fix plan, not an implementation change. The audit did not modify
production source or existing tests.

## Verification performed and limits

- `py -3.12 -m pytest -q`: **201 passed, 4 skipped**, in 14.44 seconds. The skipped
  tests require real PostgreSQL/Qdrant service URLs.
- `py -3.12 -m ruff check src tests examples`: **46 findings**: 16 unused imports,
  15 import ordering findings, 5 timeout alias findings, and 10 other findings.
- `py -3.12 -m mypy src/continuum_agent`: **39 errors in 8 files**. One concerns
  missing optional `transformers` dependencies; the rest require code/type review.
  These totals cover the current codebase, not exclusively the newly added code.
- The coverage command could not run because this Python environment lacks
  `pytest-cov`. No coverage percentage is claimed.
- Additional isolated probes used temporary SQLite files, scripted models,
  controlled events, fake adapters, and an owned short-lived subprocess. They did
  not use production services, modify the workspace implementation, or read `.env`.
- PostgreSQL concurrency interleavings below are static findings, not claims of
  a reproduced failure against a live PostgreSQL instance. SQLite's serialized
  write transactions can conceal these races.
- Some probes intentionally call store/private APIs to inject states or isolate
  failure boundaries; these are identified in their findings.

The default `python` command points to Inkscape's interpreter without pytest.
Use the explicit Python 3.12 launcher above or a project virtual environment.

## Priorities and index

P0: confirmed risk of irreversible result loss or false assurance that external
work stopped. P1: correctness, recovery, isolation, or availability defect that
blocks the intended resilient release. P2: contract, operational, efficiency,
validation, or maintainability issue to fix before declaring the plan complete.

| ID | Priority | Finding | Evidence |
| --- | --- | --- | --- |
| F01 | P0 | Full results can be discarded and jobs purged without a permanent copy | Reproduced |
| F02 | P0 | Adapter cancellation is confirmed without calling the backend | Reproduced |
| F03 | P1 | A new host request is silently replaced by an automatic resume's result | Reproduced |
| F04 | P1 | Execution deadline subtracts incompatible clock values | Reproduced |
| F05 | P1 | Job heartbeats and remote cancellation observation are absent | Static; expired-live-owner probe reproduced |
| F06 | P1 | Job state writes lack actual attempt fencing and PostgreSQL CAS safety | Static |
| F07 | P1 | Wakeup revisions/claims can be lost or changed by stale schedulers | Static |
| F08 | P1 | Retrieval acknowledgement is early, shared between runs, and non-atomic | Reproduced; crash analysis |
| F09 | P1 | Automatic previews acknowledge the entire unread result | Reproduced |
| F10 | P1 | Range coverage uses endpoints instead of a contiguous union | Reproduced |
| F11 | P1 | Dispatch/handoff is non-atomic and never-dispatched recovery is incomplete | Queued recovery reproduced; crash analysis |
| F12 | P1 | Unread terminal work can finalize; uncertain work can redeliver in a loop | Both reproduced |
| F13 | P1 | Backend states and side-effect certainty are incorrectly normalized | Reproduced; static |
| F14 | P1 | Shutdown is not bounded and settlement failures strand local tasks | Shutdown reproduced; failure-path analysis |
| F15 | P1 | Reference subprocess adapter can block on its own output pipe | Reproduced |
| F16 | P1 | Runtime accepts tools absent from the effective exposed registry | Validation probe; static dispatch trace |
| F17 | P1 | Scheduler serializes conversations and does not revalidate eligible resumes | Static |
| F18 | P2 | Capacity checks are non-atomic and do not bound admission consistently | Static |
| F19 | P1 | Foreground-only capability does not prevent automatic backgrounding | Reproduced |
| F20 | P2 | Existing execution callbacks never receive the execution controller | Static |
| F21 | P2 | Cursor rounding skips jobs; malformed cursors can abort runs | Reproduced |
| F22 | P2 | Notice delivery links claim omitted jobs were notified | Static |
| F23 | P2 | Retention/reconciliation sweeps lack fair, advancing pagination | Static |
| F24 | P2 | Transactional outbox has no publisher and observability is incomplete | Static |
| F25 | P2 | Host result APIs cannot retrieve complete results or archived pointers | Static; purge probe |
| F26 | P2 | Cleanup parameters, dependency checks, and cancellation settlement diverge | Static |
| F27 | P2 | Progress is write-heavy and leaks per-job bookkeeping | Static |
| F28 | P2 | Registration/configuration contracts are incomplete or under-validated | Static |
| F29 | P2 | Tests and documentation assert guarantees the implementation does not provide | Checks above; static |

## Findings and suggested fixes

### F01 — P0: preserve the authoritative result before trimming or cleanup

Locations: `src/continuum_agent/execution.py:315` (`_settle_success`), `:331`
(`_check_result_size`); `src/continuum_agent/store.py:755`, `:1081`, `:1129`, `:1273`.

`complete_job()` first stores the full result, then `trim_job_result()` replaces it.
For a background result the transcript has not yet received that full result.
The comment that the transcript keeps the original is therefore false. The
`transcript_message_id` field is not populated by the supervisor/delivery path.
Cleanup checks neither a durable full-result representation nor run dependencies;
purge deletes jobs, delivery rows, and outbox rows without adding a job-ID recovery
anchor to the permanent execution journal.

Observed probe: a 4,019-character output was reduced to 1,024 characters; its unique
tail was absent from all transcript messages. Explicit host acknowledgement allowed
archival and physical purge. The transcript pointer was null. F09 additionally
permits this loss through automatic acknowledgement without a host override.

Suggested fix: decide the bounded result/artifact contract before the terminal
commit. Persist a complete durable representation or an authorized durable artifact
manifest, with digest and conversation-local transcript pointer. If size exceeds
the contract, report an explicit output-storage failure and retain honest side-effect
certainty; do not silently replace the only copy. Archive/purge must transactionally
verify the pointer, retrieved revision, dependencies, pending deliveries, and callback
obligations. Preserve job ID, terminal generation/revision, and history pointer in
the permanent execution journal before deleting operational rows.

Acceptance: an oversized background result's tail remains retrievable after cleanup,
restart, and purge, or the operation explicitly fails its documented result contract.
Cleanup refuses a fully acknowledged job that has no authoritative retained copy.
Late lookup/callback cannot recreate or redispatch a purged execution.

### F02 — P0: invoke and verify backend cancellation

Locations: `src/continuum_agent/execution.py:301`, `:340`, `:440`;
`src/continuum_agent/store.py:846`.

`cancel_job()` sets the local controller token. `_invoke_adapter()` checks that
token and raises `JobCancelled`; `_supervise()` then confirms cancellation. It
never calls `adapter.cancel(operation)`. The operation handle is not retained in
`_Running` or persisted to `remote_operation_id`.

Observed fake-adapter probe: stored state `cancelled`, confirmation timestamp set,
backend `cancel()` calls **0**, backend still alive, persisted operation ID null.
This is a false claim that external work stopped, not merely delayed cancellation.

Suggested fix: retain/persist the remote handle and adapter identity before polling.
On cancellation invoke a declared cancel capability, then poll/verify its outcome.
Only confirm `cancelled` when backend termination is established. If unsupported
or unconfirmed, keep the request pending or classify the outcome uncertain.
Separate a cooperative local-handler acknowledgement from remote termination.

Acceptance: SDK-level cancellation of a registered adapter calls its backend and
confirms the observed state. An adapter without termination support never produces
a confirmed cancellation solely because a token was set. Test through
`sdk.cancel_job()`, not by manually calling `adapter.cancel()` inside a handler.

### F03 — P1: do not discard new user messages during automatic resumes

Location: `src/continuum_agent/sdk.py:229` (`_with_runner`).

When a scheduler future exists, any non-automatic call returns that future's result.
This includes `run(conversation_id, new_message, request_id=...)`, not just an
equivalent `resume()`. The new message/request ID never reaches `start_run()`.

Observed probe: start a background job, let the scheduler enter a gated model
request, then call `run()` with a second task. It returns the first run's ID/result;
the second user message is absent from permanent history.

Suggested fix: distinguish a new request from a join/resume operation. For new
messages preserve the documented busy/pending response, or durably enqueue the
request and process it after the active run. Waiting for a scheduler run must not
be treated as successful execution of a different request ID.

Acceptance: the second task is either persisted and eventually processed, or
explicitly rejected with a retryable busy/pending error. Never report the previous
task's result as completion of the new request. Cover request-ID replay as well.

### F04 — P1: use one clock domain for execution deadlines

Locations: `src/continuum_agent/store.py:582` (`deadline_at`);
`src/continuum_agent/execution.py:256` (`_supervise`).

Registration uses database epoch seconds. Supervision subtracts `time.monotonic()`
from that epoch deadline. The result is typically an enormous remaining timeout.
The deadline also starts at registration rather than actual dispatch as planned.

Observed probe: configured execution deadline 0.12 seconds; a 0.32-second handler
completed successfully instead of timing out.

Suggested fix: persist database timestamps for distributed ownership. At dispatch,
derive remaining duration using the same authoritative time basis, then establish
a local monotonic deadline. Store queue/admission bounds separately. Define host
clock-skew behavior and enforce tool-specific timeout limits too. Python documents
that the monotonic clock's reference point is undefined; only differences between
its readings are meaningful: [Python time documentation](https://docs.python.org/3.12/library/time.html#time.monotonic).

Acceptance: controlled-clock tests cover queue delay, execution start, handoff,
deadline expiry, and restart; long handlers cannot evade a short deadline.

### F05 — P1: run ownership maintenance and observe durable cancellation

Locations: `src/continuum_agent/store.py:652` (`job_heartbeat`);
`src/continuum_agent/execution.py:256`, `:463`; `src/continuum_agent/sdk.py:901`.

`job_heartbeat()` exists but has no execution caller. A job lease expires after its
initial TTL. The owning supervisor skips reconciliation for IDs in `_running`,
while another SDK instance marks the same live job uncertain. Durable cancellation
requests made by another instance are never polled into the owner's local token.

The probe forced an owned lease to expire: local reconciliation left it running;
a second supervisor marked it uncertain while the handler remained alive. Normally
the same condition occurs after the initial lease TTL without a heartbeat.

Suggested fix: give each live execution a supervised heartbeat/control task,
independent of model turns and scheduler maintenance. Renew only a current,
unexpired generation. Observe cancellation requests and ownership loss there.
On lost ownership stop local bookkeeping writes and apply the backend's safe
termination/reconciliation policy. Reconciliation must condition its update on the
same expired lease/generation it examined.

Acceptance: two SDK instances share a long job without stealing live ownership;
cancel from instance B reaches instance A; lost-owner behavior is deterministic.

### F06 — P1: implement actual fenced, conditional job transitions

Locations: `src/continuum_agent/store.py:627`, `:662`, `:693`, `:771`, `:796`, `:818`,
`:846`, `:867`, `:1356`; `src/continuum_agent/schema.py:167`.

The `generation` column is initialized but not advanced or passed to terminal,
heartbeat, and progress operations. Several methods SELECT a state, then UPDATE
by ID/owner without locking the selected row or repeating the state/lease predicate.
Under PostgreSQL two claimers can both read `queued` and both claim/start it.
Completion/cancellation can overwrite an intervening state. Progress can be written
after cancellation/lease expiry. `mark_job_uncertain(owner=None)` can overwrite a
job that renewed ownership after an earlier expiry scan.

Suggested fix: return an immutable claim token `(job_id, owner, generation)`.
Use a locked row or conditional `UPDATE ... RETURNING` with expected state,
generation, and lease predicates. Increment generations on claim/replacement and
resolution invalidation. Reject expired ownership and stale terminal/progress writes.
Do not call a terminal record from a different claimant a successful local settlement.

Acceptance: real PostgreSQL barrier tests produce one dispatch and one terminal
winner; stale claims, old progress, expired completion, and late cancellation cannot
overwrite the authoritative outcome. SQLite-only tests are insufficient here.

### F07 — P1: make pending-work revisions atomic and scheduler claims fenced

Locations: `src/continuum_agent/store.py:559`, `:1162`, `:1180`, `:1188`, `:1196`.

`_bump_work()` reads a revision then stores a literal increment. Concurrent
PostgreSQL completions can read the same revision, lose an increment, or race on
the first row insert. `claim_work()` accepts but does not validate the supplied
revision, and returns only a boolean. `ack_work()`/`defer_work()` do not require
the claim generation, so an expired scheduler can clear a successor's claim or
install a delay after a newer completion cleared it. `rearm_work()` does not
advance a fully handled revision.

Suggested fix: use an atomic upsert/increment with `RETURNING`; include the target
run and revision in a returned work-claim token. Acknowledge/defer only while the
token remains current, without clearing newer intent. Define rearming as ensuring
there is unhandled work, not just changing `retry_at`. Use deterministic lock order
and bounded transient-conflict retries.

Acceptance: concurrent completions never lose a revision; a stale scheduler cannot
acknowledge/defer a successor; completion-before-pause and pause-before-completion
both result in eventual eligible continuation after restart.

### F08 — P1: make retrieval acknowledgement request-scoped and transactional

Locations: `src/continuum_agent/sdk.py:117`, `:413`, `:475`, `:881`;
`src/continuum_agent/store.py:286`, `:1028`.

`_deferred_acks` is one in-memory list shared by every conversation on an SDK.
`_execute_pending()` flushes it with `model_message_id=None` before the next model
request. Even the response-based flush runs in separate transactions after
`record_completion()`. There is no durable model-request/range association and no
validation that the supplied response ID belongs to the conversation or exists.
One conversation can flush another conversation's pending acknowledgements.

Observed probe: a fast result was marked retrieved although the next provider call
failed before any successful response consumed it. A direct store probe accepted
nonexistent response ID 999 as retrieval evidence. On process loss the pending
in-memory list is lost; after a partial flush its state cannot be reconstructed.

Suggested fix: persist delivery ranges with each tool reply atomically; bind ranges
to the exact rendered model request after compaction/truncation. Commit the model
response, acknowledgements, and discharged dependencies together under the run
lease. Key all pending state by conversation/run/request, and recover it from SQL.
Keep explicit host acknowledgement as a separate, auditable consumer contract.

Acceptance: provider failure or crash before response commit cannot mark data read;
concurrent conversations cannot acknowledge each other's data. Inject crashes
between every former store call and verify recovery without lost acknowledgement.

### F09 — P1: acknowledge only the rendered automatic result ranges

Locations: `src/continuum_agent/sdk.py:743` (`_deliver_background_results`);
`src/continuum_agent/types.py:35` (`Message.wire`).

The batch truncates each body to `per_job`, but both delivery metadata and deferred
acknowledgements cover the full `len(job['result'])`. Subsequent `Message.wire()`
truncation can hide additional data without reducing the acknowledgement. The
batch uses a character cap rather than the actual remaining prompt token budget.

Observed probe: a 4,020-character result with a 256-character preview was marked
fully retrieved and its run completed; the unique tail never entered the transcript.
This enables F01 without an explicit host acknowledgement.

Suggested fix: construct batches from explicit chunk objects carrying revision and
range identity. Render within actual available tokens, then bind only surviving
ranges to the request. Include the next offset for omitted tails. Materialize the
authoritative full copy separately from its model preview. Do not silently expand
coverage from a displayed prefix to the complete result.

Acceptance: tail-only facts cannot be treated as retrieved or cleanup-eligible
until their pages/manifest contract were delivered. Cover multiple jobs, Unicode,
escaping overhead, message truncation, compaction, and small remaining budgets.

### F10 — P1: compute true contiguous coverage for the current result revision

Location: `src/continuum_agent/store.py:1028` (`acknowledge_retrieval`).

Using minimum start and maximum end does not prove complete coverage. The query
also does not filter by result revision or exclude non-result delivery kinds.

Observed probe: for `0123456789`, acknowledging `[0,1)` and `[9,10)` marks the
whole result retrieved even though eight middle characters remain unread.

Suggested fix: validate bounded ranges against immutable revision length, select
only acknowledged payload ranges for that revision, sort and merge intervals,
and require contiguous coverage from zero to the full length. Represent empty
results and manifest acknowledgement explicitly; notices must never count.

Acceptance: holes, overlaps, out-of-range offsets, old revisions, notices, duplicate
reads, and multi-byte text cannot manufacture full retrieval.

### F11 — P1: close registration, dispatch, handoff, and recovery gaps

Locations: `src/continuum_agent/execution.py:137`, `:463`;
`src/continuum_agent/sdk.py:434`, `:496`, `:592`, `:610`;
`src/continuum_agent/store.py:733`, `:1356`, `:1376`.

Explicit background execution is claimed/launched before the original envelope
and required-job dependency are committed. Foreground promotion changes the tool
journal to `background` separately from `finish_tool()`. Recovery only takes the
existing-job branch for journal states `running`/`uncertain`, not `background`.
Never-dispatched rows remain `queued`, but `expired_jobs()` excludes queued rows.
The apparent recovered-claim branch in `reconcile_expired()` does not construct
a target or launch any worker even if reached.

Observed queued-record probe: reconciliation leaves the record queued, reports no
recovery, and creates no local task. No periodic dispatch pump handles that record.

Suggested fix: add atomic store operations for registration/admission, envelope
commit plus required dependency plus dispatch readiness, and foreground result versus
handoff commitment. Dispatch only eligible committed work through a bounded pump.
Recover queued work by ID and registered backend/version; never infer safe replay
of a started side effect. Reconcile every journal state with its execution row,
including the `background` state, before invoking callbacks again.

Acceptance: inject a crash before/after each registration, claim, dispatch,
promotion, dependency, and tool-reply commit. Never-started work eventually runs;
already-started work reconnects or becomes uncertain; ordinary resume does not
silently change a committed response channel or strand a handle.

### F12 — P1: gate finalization on outstanding retrieval and stop uncertain loops

Locations: `src/continuum_agent/sdk.py:320`, `:729`, `:743`, `:979`;
`src/continuum_agent/store.py:957`.

The final-answer branch pauses only for nonterminal outstanding jobs. After a
draft marker is consumed, terminal-but-unread manual/notification outcomes can
still allow `_complete_run()`. Conversely uncertain jobs are repeatedly selected
for automatic delivery: they cannot become retrieved terminal results, and
`append_delivery_message()` always appends another message even for an existing
delivery key. This spends model turns without making progress.

Observed manual-mode probe: the run completed with its required job in state
`completed` and `retrieved_at=None`, without a get/wait result reaching the model.
Observed OSError/uncertain probe: five background-result messages were written
and repeated model requests ran until `step_limit`, instead of one attention notice
and a stable recovery pause.

Suggested fix: distinguish required unfinished work, unread terminal outcomes,
and uncertain/recovery-blocked work. Persist a deduplicated notice for uncertainty
and pause with a non-auto-resumable recovery reason. For terminal unread work,
allow the model a bounded opportunity to get/wait, then pause explicitly if it
still does not retrieve; never accept a final answer that bypasses the dependency.
Perform draft/final status and dependency checks in one recoverable transaction.

Acceptance: manual/notification mode cannot finalize without required retrieval;
an uncertain result causes no duplicate delivery loop or automatic retry. Recovery
from a persisted draft must neither finalize prematurely nor burn the step budget.

### F13 — P1: preserve backend outcome state and certainty

Locations: `src/continuum_agent/execution.py:256`, `:301`, `:346`;
`src/continuum_agent/store.py:771`, `:846`, `:867`.

The adapter path collapses `cancelled` and `uncertain` statuses into error
`ToolResult`s, then `_settle_success()` converts them to `failed`. A returned
uncertain backend outcome is therefore recorded with `side_effects_certain=True`.
Exception settlement also infers certainty from exception classes: most exceptions
are treated as certain failures even if raised after an external effect.
`fail_job()` does not persist result content, `is_error=True`, or the computed new
result revision; cancellation similarly lacks a useful terminal payload. The
foreground reply and later recovered/background result can disagree.

Observed adapter probe: backend state `uncertain` became stored `failed` with
`side_effects_certain=True`.

Suggested fix: use a typed execution outcome carrying state, result, certainty,
and error classification. Preserve adapter statuses directly. Exceptions with
unknown external effects default to uncertainty unless an explicit backend/domain
contract establishes certainty. Persist terminal state, payload, digest, error
flag, revision, and outbox consistently in one operation.

Acceptance: every terminal/uncertain adapter status survives round-trip and restart
without reinterpretation; a post-side-effect exception is not permission to retry.

### F14 — P1: bound shutdown and guarantee supervision cleanup

Locations: `src/continuum_agent/execution.py:256`, `:315`, `:537`;
`src/continuum_agent/sdk.py:159`.

After its grace period `close()` cancels tasks then awaits an unbounded gather.
A handler that suppresses cancellation blocks forever. Adapter closers and SDK run
task cleanup are also unbounded. `_supervise()` has no outer `finally`: cancellation
re-raises before setting `done`/removing the local entry, and a terminal SQL write
or observer event failure can escape with the same effect. Foreground waiters then
hand off or wait on an event that never arrives, while local reconciliation skips
the stranded entry. The one-second wait after a terminal handoff race is another
unreliable assumption about local event completion.

Observed probe: shutdown grace 0.02 seconds; a cancellation-suppressing handler
still blocked close after 0.15 seconds. The probe released its handler afterward.

Suggested fix: separate backend execution, settlement, observer publication, and
local waiter completion. Use `finally` to release local references and unblock
waiters with an explicit known/uncertain result. Give each shutdown stage a finite
budget and do not gather uncooperative tasks indefinitely. Track abandoned work
honestly; a Python thread cannot be forcibly stopped by cancelling its await.
Observer failure after a durable outcome must not strand settlement.

Acceptance: ignored cancellation, backend timeout, SQL settlement failure, event
callback failure, and close during handoff all terminate the SDK call within the
configured bound and leave an authoritative recoverable state.

### F15 — P1: drain subprocess output while the process is running

Locations: `examples/subprocess_adapter.py:70`, `:88`, `:128`, `:162`.

The adapter pipes stdout but reads it only after `returncode` is available.
A child printing enough output fills the reader/OS buffer and blocks before exit;
status then remains running forever. `_collect()` also accumulates all output in
memory before applying its final character limit. Descendants retaining the pipe
can keep collection/close waiting even after the parent exits.

Observed probe: a finite Python command writing 2 MB remained `running` after
0.3 seconds with a 262,144-byte reader buffer. The audit killed and drained its
owned subprocess. Python documents this pipe deadlock class explicitly:
[asyncio subprocess documentation](https://docs.python.org/3.12/library/asyncio-subprocess.html#asyncio.subprocess.Process.wait).

Suggested fix: start bounded output-drain tasks immediately, retaining a ring buffer
or spooling to a quota-controlled artifact. Reap the process and drainers together
with deadlines; verify process-tree termination rather than only the parent status.
Do not replace this with unlimited `communicate()` buffering for arbitrary output.

Acceptance: large stdout/stderr, child processes retaining handles, cancellation
during output, and output beyond quota all finish or fail clearly with bounded
memory and no owned orphan processes. Test via the SDK adapter registration path.

### F16 — P1: enforce the effective registry at execution time

Locations: `src/continuum_agent/sdk.py:123`, `:434`, `:481`, `:646`;
`src/continuum_agent/tools.py:295`, `:298`.

Schema exposure is not a runtime allowlist. Parsing always includes all job models;
`_execute_pending()` recognizes job-tool names without checking whether the feature
or `expose_job_tools` is enabled. Custom tool models also remain accepted when
custom schemas are absent in disabled mode. Cancel/cleanup have individual checks,
but hidden get/list/wait and generally disabled-feature job dispatch do not.

Observed validation probe: disabled SDK exposes no cleanup tool, yet accepts
`cleanup_background_jobs({})`. The execution switch then routes that name to the
job implementation instead of rejecting an unavailable tool.

Suggested fix: build one effective registry containing schema, validator, handler,
and authorization/capability checks. Validate membership before marking a tool
running or performing any operation. Revalidate recovered calls against an explicit
registry-version policy rather than trusting model output or history.

Acceptance: scripted calls to every hidden/disabled tool return a normal
non-execution error and cannot read results, archive jobs, cancel, or invoke hidden
custom handlers. Keep host APIs separately authorized by the application.

### F17 — P1: isolate scheduler work and recheck resume eligibility under lease

Locations: `src/continuum_agent/sdk.py:229`, `:266`, `:901`, `:930`;
`src/continuum_agent/store.py:1216`, `:1235`.

The scheduler awaits each entire model-driven resume inline. A slow model/wait in
one conversation prevents all other wakeups, reconciliation, and retention until
it returns. Eligibility is checked before acquiring the run lease; `_owned_run()`
does not revalidate the expected run ID, current run status/reason, or eligibility
for an automatic resume. It uses the current active run instead. `waiting_reason`
can remain stale when a draft is followed by an injected data message, while a
later `step_limit` changes only the ordinary run reason.

Suggested fix: claim work quickly, launch bounded per-conversation resume tasks,
and run maintenance independently. Inside the acquired lease, verify the exact
expected run, paused status, and current permitted reason/budgets. Keep ordinary
run status and async waiting metadata consistent transactionally. Retire pending
work already consumed by a foreground run so it does not get retried forever.

Acceptance: a blocked model in conversation A does not delay B or ownership
maintenance. A new/manual/budget/recovery state occurring between claim and lease
acquisition cannot be overridden by an automatic resume of stale work.

### F18 — P2: make capacity admission a transactional reservation

Locations: `src/continuum_agent/execution.py:103`, `:137`;
`src/continuum_agent/store.py:908`, `:1265`.

Capacity is checked through separate SELECT transactions before registration and
claim. Concurrent conversations/processes can all pass the same global running or
queued limit. Recovery can bypass admission. Archived rows are excluded from the
retained count although their result blobs remain physically stored, so the
unarchived-row limit is not a physical retained-storage bound.

Suggested fix: reserve capacity atomically with admission/claim, using a tested
database semaphore/counter or serialized admission lock. Release reservations on
every terminal and recovery path. Define separate active, queued, archived, and
physical-byte quotas; run eligible cleanup before refusing where appropriate.

Acceptance: concurrent multi-store admission cannot exceed configured capacity;
crash/reconciliation cannot leak reservations; archived storage cannot grow
unbounded between maintenance passes without a defined backpressure response.

### F19 — P1: respect foreground-only execution capability

Locations: `src/continuum_agent/sdk.py:496`, `:524`;
`src/continuum_agent/execution.py:137`, `:247`.

Capability checks reject explicit background requests for unsupported tools/skills,
but every enabled external foreground call still enters the supervisor and
automatically hands off. An unregistered skill executed through the fallback
callback behaves the same way. The returned target does not carry a capability
that could prevent promotion.

Observed probe: `ToolSpec(background_supported=False)` became background-visible
with reason `foreground_wait_exceeded`.

Suggested fix: carry the resolved capability through dispatch. Background-capable
foreground work uses the internal handoff threshold; foreground-only work follows
its bounded documented synchronous/legacy path. Do not treat refusal of an explicit
mode as sufficient enforcement of the underlying lifetime capability.

Acceptance: foreground-only handlers never outlive their promised caller lifetime
through automatic promotion; registered async-capable handlers still hand off
after the configured threshold, with foreground as the mode default.

### F20 — P2: pass the execution controller into existing callback contexts

Locations: `src/continuum_agent/sdk.py:49` (`_callback_handler`), `:524`;
`src/continuum_agent/types.py:81`.

The adapter wrapper ignores `_controller` and calls the callback with the original
`ToolContext`, whose `execution` remains `None`. Therefore supervised
`run_command`/fallback `execute_skill` callbacks cannot report progress or observe
cancellation through the documented additive context API. Direct ToolSpec handlers
get a controller, creating inconsistent behavior between registration styles.

Suggested fix: construct a new immutable ToolContext carrying the actual controller
at dispatch, preserving the original IDs/idempotency key. Document whether a skill
handler receives its nested skill arguments or the complete invocation envelope,
and make both callback styles consistent with that contract.

Acceptance: existing callback signatures continue working and can access controller
job identity, progress, deadline, and cancellation when supervision is enabled.

### F21 — P2: preserve cursor precision and reject malformed cursors safely

Locations: `src/continuum_agent/execution.py:602`, `:608`;
`src/continuum_agent/sdk.py:646`; `src/continuum_agent/store.py:922`.

Cursor encoding rounds timestamps to six decimal places, while SQL compares the
decoded float against the original stored value. Rounding up can skip jobs with
the same timestamp; rounding down can repeat jobs. The shared list/result cursor
decoder returns `None` for invalid strings, while get dereferences it. NaN/Infinity
are accepted as floats and fail during integer conversion.

Observed two-row probe with timestamp `1700000000.1234567`: page one contained
one row; encoded cursor rounded to `.123457`; page two was empty although another
row remained. `bogus`, `NaN|`, and `Infinity|` produced TypeError, ValueError, and
OverflowError in the result-offset path respectively.

Suggested fix: use separate versioned opaque cursor formats for list ordering and
result offsets. Preserve timestamps losslessly or use an integer ordering key.
Validate finite values, bounds, identifier, result revision, and scope before use.
Return a normal invalid-arguments tool result rather than failing the run.

Acceptance: equal timestamps and high-precision timestamps traverse exactly once;
malformed/stale/cross-result cursors cannot skip data or abort the conversation.

### F22 — P2: link notices only to jobs actually rendered

Location: `src/continuum_agent/sdk.py:843` (`_deliver_notices`).

The text shows at most eight jobs, but raw metadata and delivery rows include every
pending job. Subsequent boundaries suppress notices for those omitted jobs because
the database says they were already notified. They may never be named to the model.

Suggested fix: build text, raw metadata, and delivery links from the same selected
subset. Leave omitted jobs pending, and paginate subsequent notices within actual
context budget. Model-visible truncation must also be reflected in notice coverage.

Acceptance: with more than eight ready jobs every job eventually receives an
accurate notice; no omitted job is recorded as notified merely by a remainder count.

### F23 — P2: make maintenance sweeps fair and advancing

Locations: `src/continuum_agent/store.py:1106`, `:1146`, `:1256`, `:1376`;
`src/continuum_agent/execution.py:463`, `:500`.

Retention selects the first limited set of conversations with any unarchived
terminal jobs, including unread/recent jobs that cannot be archived. Repeated
sweeps can inspect those same conversations and starve eligible records elsewhere.
Per-conversation cleanup can repeatedly encounter a blocked prefix. Pending work
uses an oldest-updated limited batch without an advancing sweep cursor, and
indefinitely deferred/stale rows can dominate at the default polling interval.

Suggested fix: select eligible maintenance candidates in SQL where possible, with
stable keyset cursors/round-robin progress and an independent batch/time budget.
Advance past blocked records while retaining diagnostics. Distinguish queued
recovery, expired-running recovery, retention, and wakeups instead of one sweep.

Acceptance: a permanently unread/blocked prefix larger than the batch size does not
prevent later eligible work from being processed within a bounded number of sweeps.

### F24 — P2: finish the outbox publication and durable event contract

Locations: `src/continuum_agent/store.py:684`; `src/continuum_agent/schema.py:229`;
`src/continuum_agent/execution.py:315`, `:500`; `src/continuum_agent/sdk.py:901`.

Outbox rows are inserted but no publisher claims them, retries publication, or sets
`published_at`. Durable events for observers are emitted separately after commit;
a crash between these steps loses the observer event. Pending-work rows do provide
a separate wakeup path, so this does not mean every completion wakeup is lost,
but the claimed outbox delivery guarantee is unfinished. Purge deletes unpublished
rows. Failed/cancelled settlement and retrieval/cleanup events are inconsistent.
Purge events use conversations archived in the current sweep rather than the
actual conversations of the purged rows, producing wrong counts or no event.

Suggested fix: implement a fenced, retryable outbox publisher with idempotent event
identity, or explicitly remove the unused abstraction and replace it with an
equally durable event mechanism. Preserve pending publication during retention.
Return purge results grouped by actual conversation and emit correct scoped events.

Acceptance: crash after outcome commit but before publication still yields one
logical observer event after restart; publication failure cannot repeat execution;
purge cannot erase owed events or attribute another conversation's purge to a user.

### F25 — P2: provide usable host result retrieval and expired-job lookup

Locations: `src/continuum_agent/sdk.py:1044`, `:1050`, `:1085`;
`src/continuum_agent/store.py:894`, `:1273`.

Host `get_job()` returns only `job_summary` with an optional prefix and no result
cursor; `wait_for_job()` returns status only. A host cannot retrieve a large full
result through the intended public API before explicitly acknowledging it.
After physical purge a lookup simply returns None: the promised execution-journal
history pointer is not exposed, and no job-ID anchor was stored there.
Host acknowledgement also mixes byte length with character-range APIs.

Suggested fix: provide bounded host result pages with revision/offset/cursor and
the same durable artifact contract as model reads. Keep host acknowledgement
explicit and character/revision-correct. Resolve purged IDs to a documented expired
operational record with a conversation-scoped permanent history pointer.

Acceptance: host-only consumers retrieve a complete Unicode result, acknowledge
it, and retrieve its historical representation after restart/purge without private
store access or direct SQL.

### F26 — P2: align cleanup semantics with the documented lifecycle

Locations: `src/continuum_agent/sdk.py:646`, `:1071`;
`src/continuum_agent/store.py:1081`, `:1129`;
`src/continuum_agent/manage.py:29`.

Additional cleanup defects beyond F01/F08/F10:

- Model `older_than_seconds=0` is replaced by the default retention using `or`.
- Repeated explicit cleanup returns `already_archived` as a skip; document this
  idempotent outcome rather than implying new work was done.
- A cancellation request followed by genuine successful completion remains
  `cancel_unresolved` indefinitely because completion does not settle the request.
- Dependencies, active waiters, and pending publication are not consulted.
- CLI cleanup dry-run does not apply the real retention cutoff, so its reported
  candidates differ from an actual cleanup run.
- `jobs reconcile --conversation ID` does not filter expired records by that ID.
  An operator intending one conversation can mutate uncertain state in others.
- Unscoped `jobs status` enumerates terminal-job conversations only, omitting
  conversations that have exclusively queued/running work.

Suggested fix: centralize an eligibility/candidate-query service used by tools,
host APIs, retention, and CLI dry-run. Distinguish omitted values from zero.
Settle cancellation requests with an explicit completion-won outcome. Apply CLI
scope before mutation and use identical filters for dry-run and execution.

Acceptance: zero-age cleanup works; completed cancellation races can be cleaned;
dry-run predicts actual eligible candidates; scoped reconciliation never touches
another conversation; status discovers running-only conversations.

### F27 — P2: bound progress write amplification and local bookkeeping

Locations: `src/continuum_agent/execution.py:94`, `:357`;
`src/continuum_agent/store.py:662`; `src/continuum_agent/types.py:146`.

Every progress update performs a database write; only observer events are partially
throttled. `message=None` explicitly bypasses that event throttling, which is common
for numeric-only progress. `_progress_buckets` entries are never removed on normal
completion. The progress timestamp promised by the plan is absent, and max-progress
bytes is checked with string character length instead of encoded bytes.

Suggested fix: coalesce/throttle writes and events per job, flush the final update,
and remove per-job buffers in guaranteed cleanup. Store timestamp/revision and
validate encoded payload bytes. Keep control-token polling independent of progress
so a quiet handler can still observe cancellation.

Acceptance: a chatty handler has a bounded DB/event rate, Unicode cannot exceed
the byte quota, and many completed jobs do not grow supervisor memory indefinitely.

### F28 — P2: tighten and reconcile registration/configuration contracts

Locations: `src/continuum_agent/tools.py:209`, `:249`, `:267`;
`src/continuum_agent/config.py:79`; `src/continuum_agent/types.py:247`.

The planned raw JSON Schema contract is not implemented: ToolSpec accepts only an
SDK `Arguments` subclass. ToolSpec requires a callable handler even for adapter-only
registration, while SkillSpec allows adapter-only use. Handler version is effectively
hard-coded and adapter name/version is not used as durable backend identity.
Tool-name validation accepts Unicode/overlong identifiers that may be rejected by
model providers. Pydantic aliases can collide with reserved `execution_mode` even
when the field-name check passes. Positive-only float validation allows infinity
for some config/registration fields. The protocol says cancel/reconnect are optional
but does not define concrete capability methods/types for them.

Suggested fix: decide and document the supported schema surface, implementing raw
schemas with a declared validator dependency if retained in the plan. Validate
exactly one usable handler/adapter contract, public provider-compatible names,
aliases/reserved keys, and finite time limits. Add explicit adapter capability and
version identity, typed reconnection/cancellation results, and registry matching
during recovery. Add environment mappings for supported operational controls or
document which settings are constructor-only.

Acceptance: invalid registration fails before opening a run or allocating external
resources; adapter-only tools work consistently; registry/version mismatch during
recovery cannot dispatch a different handler under the original execution identity.

### F29 — P2: make tests, quality gates, and documentation prove the guarantees

Locations: `tests/test_async_jobs.py`, `tests/integration/test_live_services.py:150`,
`.github/workflows/tests.yml`,
`docs/api.md`, `docs/architecture.md`, `docs/operations.md`, `README.md`.

The passing suite omits the failure cases demonstrated above. The subprocess test
calls `adapter.cancel()` inside a handler instead of testing SDK cancellation, so
it misses F02. The automatic batch test checks count/deduplication but does not prove
that unread tails remain unread or survive cleanup. The supervised PostgreSQL test
exercises persistence sequentially, not concurrent claiming/terminal races.
Additional local-lab checks are outside pytest's configured `testpaths` and are not
automatically collected by the normal suite.

Documentation currently asserts generation fencing, backend termination, correct
range acknowledgement, no automatic uncertain resume, dependency-aware cleanup,
and permanent result preservation where the code does not implement them.
README's headline four-tool statement needs to distinguish default from enabled
behavior. Fixing documentation alone must not replace fixes for required contracts.

Suggested fix: turn each confirmed probe into a focused regression test; add real
PostgreSQL barrier/crash tests, and separate optional live-model checks. Use an
injectable clock rather than relying only on millisecond sleeps. Establish a lint
and typing baseline and gate newly changed modules; do not apply unsafe automatic
fixes blindly. Resolve the 46 lint findings and 39 reported typing errors, accounting
separately for optional dependency configuration. Run coverage with the declared
test extras installed and report actual results. Verify CI enforces the intended
gates rather than treating a green unit run as resilience certification.

Acceptance: the full regression matrix below runs in CI with meaningful assertions,
docs match tested behavior, examples run through public APIs, and migration/install
smoke tests exercise the new exports and effective tool schemas.

## Recommended implementation order

1. **Contain immediate loss and false assurances:** fix F01/F02/F03/F04, add the
   corresponding regressions, and keep supervised mode opt-in during remediation.
2. **Repair durable lifecycle primitives:** F05/F06/F07/F11/F18. Define fenced claim
   tokens and atomic store operations before patching orchestration around them.
3. **Repair retrieval and retention together:** F08/F09/F10/F22/F25/F26. Introduce
   request-scoped delivery coverage, authoritative result storage, dependency
   discharge, and purge-safe anchors as one coherent model.
4. **Repair orchestration and backend ownership:** F12/F13/F14/F15/F16/F17/F19/F20.
   Keep execution state, waiting reason, cancellation status, and model delivery
   distinct; never infer remote termination from local task cancellation.
5. **Finish operational bounds and contracts:** F21/F23/F24/F27/F28. Add fair sweeps,
   correct cursors, outbox publication, bounded progress, and strict registration.
6. **Verify and document:** F29, then run the release gates below. Update PLAN.md's
   implementation status to distinguish verified guarantees from deferred work.

When moving atomicity boundaries, add a new schema migration for databases that
already use v2. Do not silently edit the meaning of an applied v2 migration.
Retain source compatibility where possible and explicitly document public API
changes required to make acknowledgement and cancellation honest.

## Minimum release regression matrix

| Scenario | Required assertion |
| --- | --- |
| Foreground completes before threshold | One original tool reply; no background duplicate; retrieved only after the consuming response commits |
| Foreground crosses threshold | Same execution continues; durable envelope/dependency; exactly one original tool reply |
| Explicit background finishes immediately | Envelope channel remains consistent; actual state accurate |
| Crash at each dispatch/handoff boundary | Never-started work progresses; started work is not blindly rerun |
| Two PostgreSQL claimers/terminal writers | One fenced winner; no duplicated external dispatch |
| Live owner plus second SDK | Heartbeats preserve ownership; remote cancellation reaches owner |
| Completion races pause/lease release | Durable eligible continuation eventually occurs; no lost newer revision |
| New host run during automatic resume | New input is persisted/processed or explicitly rejected; never silently dropped |
| Failure before/during model-response commit | Retrieval remains correct and reconstructable after restart |
| Partial/overlapping/sparse/old-revision ranges | Only contiguous current-revision coverage authorizes cleanup |
| Preview and compaction truncate a result | Hidden data is not acknowledged as read |
| Oversized result followed by archive/purge | Full authoritative result/manifest remains accessible or explicit contract failure is recorded |
| Adapter cancel unavailable/unconfirmed | No false confirmed cancellation |
| Backend returns uncertain/cancelled | Exact state and certainty survive persistence/recovery |
| Handler ignores cancellation or settlement fails | Bounded SDK shutdown and recoverable local/SQL state |
| Large subprocess output/process tree | No pipe deadlock, unbounded buffer, or falsely confirmed tree termination |
| Hidden/unregistered model tool call | Normal validation failure without mutation or payload access |
| More notices/jobs/conversations than batch limits | Fair eventual processing; metadata never claims omitted data was shown |
| Cursor precision and malformed input | No skipped/duplicated rows or conversation-aborting parsing errors |
| Scoped CLI reconciliation and cleanup dry-run | Scope respected; dry-run candidates match actual policy |
| Late callback after purge | Cannot recreate or rerun; permanent history lookup remains available |
| Disabled feature | Legacy schemas/behavior preserved and hidden job tools rejected |

## Fix-agent handoff requirements

For each finding record the implementation change, focused regression, and result.
Do not close a finding solely because a new helper/table/type exists: trace its
actual callers and prove the lifecycle path uses it. Prefer atomic store operations
and typed state transitions over additional best-effort calls in `_drive()`.

After remediation report: resolved IDs; consciously deferred contracts with reasons;
unit/lint/type/coverage results; PostgreSQL/Qdrant integration results; migration
and installed-package checks; and remaining limits of process loss, remote
cancellation, artifact retention, and automatic continuation without a live host.
