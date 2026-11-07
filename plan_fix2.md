# Second implementation audit and remaining fix plan

Audit date: 2026-11-07 (Asia/Riyadh).
Baseline: Git commit `8e1ca64` (`first`). Reviewed the current uncommitted Git diff,
not just the committed baseline, and the untracked `tests/test_async_hardening.py`.
The tracked diff at audit start contained 22 changed files, 1,838 insertions, and
524 deletions. The earlier `plan_fix.md` remains the historical first audit.

## Decision

**There is still work to do. Do not close the project as resilient/complete yet.**

The fixes improve real behavior: deadline clock arithmetic, backend cancellation
dispatch, local heartbeat tasks, contiguous range coverage, hidden-tool enforcement,
cursor precision, per-conversation resume tasks, notice subset linkage, adapter-only
registration, and continuous subprocess output draining have all been added.
The previous dropped-new-request shortcut has also been removed for new `run()`
requests. These improvements should be retained.

However, several previous findings remain partially fixed, and the diff introduces
additional failure paths. The most important confirmed failures are loss of full
results after purge; acknowledgement of results before successful model consumption;
acknowledgement of text removed during rendering; broken settlement cleanup;
successful reference-adapter cancellation becoming uncertain; and invalid retention
pagination SQL. This report contains **21 remaining findings** with fixes and
acceptance criteria, including carryovers that must not be marked closed prematurely.

Only this report was added during this audit. Production source, existing tests,
user changes, and the previous report were not changed.

## Verification and evidence boundaries

- `py -3.12 -m pytest -q`: **229 passed, 4 skipped**, in 19.67 seconds. This includes
  the new hardening test file. The four skipped tests need real PostgreSQL/Qdrant
  URLs; they were not executed in this audit.
- `py -3.12 -m ruff check src tests examples --output-format concise --statistics`:
  **31 findings**, compared with 46 in the previous audit. Of these, 22 are reported
  automatically fixable. No automatic source fixes were applied.
- `py -3.12 -m mypy src/continuum_agent --no-error-summary`: **39 errors in 8 files**.
  One is the environment's missing optional `transformers` module/stubs. The count
  is for the whole current source tree, not exclusively new code.
- Inspected Git diffs for SDK/store/supervisor/schema/config/registration, operational
  commands, examples, documentation, and changed lab verification behavior.
- Ran additional probes against isolated temporary SQLite databases and scripted
  models, plus an owned reference-adapter subprocess that was terminated/reaped.
  Some probes intentionally stop the scheduler or inject a settlement failure to
  isolate the relevant boundary. No `.env` contents or production services were used.
- The admission probe adds a barrier after two successful capacity checks to force
  a valid concurrent interleaving. The resulting two jobs use the real store and
  supervisor; the production implementation is not patched on disk.
- PostgreSQL-specific interleavings below are static source findings, not assertions
  that this audit reproduced them against a live PostgreSQL server. A passing lab
  report does not replace a controlled concurrent-claim test.

P0 means confirmed risk of permanent result loss. P1 means lifecycle correctness,
recovery, or availability that blocks the requested resilient implementation.
P2 means an operational, contract, validation, or quality gap to finish before
declaring the plan implemented. Source line references refer to the reviewed diff.

## Findings index

| ID | Priority | Remaining issue | Evidence | Earlier finding |
| --- | --- | --- | --- | --- |
| R01 | P0 | Purge still removes the only full result and its lookup identity | Reproduced | F01, F25 |
| R02 | P1 | Retrieval remains early, in-memory, and outside the response transaction | Reproduced; crash analysis | F08 |
| R03 | P1 | Acknowledgement ignores final rendering/compaction truncation | Reproduced | F09 |
| R04 | P1 | Finalization now deliberately treats notification as sufficient | Reproduced; source | F12 |
| R05 | P1 | Settlement failure raises UnboundLocalError and strands waiters | Reproduced | F14 |
| R06 | P1 | Successful reference-adapter cancel becomes uncertain | Reproduced | F02, F13 |
| R07 | P1 | Shutdown still has unbounded stages before/after its grace timer | Reproduced; source | F14 |
| R08 | P1 | New claim generations do not make SQL transitions race-safe | PostgreSQL interleaving analysis | F06 |
| R09 | P1 | Recovery can adopt active registrations or unsupported targets | Source/crash analysis | F11 |
| R10 | P1 | Second retention page uses an aggregate in WHERE and fails | Reproduced | F23 |
| R11 | P1 | Admission is still non-atomic; configured result limits are unenforced | Controlled interleaving; source | F18 |
| R12 | P1 | Exception class still incorrectly establishes side-effect certainty | Reproduced | F13 |
| R13 | P2 | Empty results cannot become retrieved through model job tools | Reproduced | New edge case |
| R14 | P1 | Scheduler claims do not bind the resumed run/revision end to end | Source/interleaving analysis | F07, F17 |
| R15 | P1 | Unregistered skill callbacks still bypass foreground-only capability | Source | F19 |
| R16 | P2 | Outbox publication is unfenced and lacks stable event correlation | Source | F24 |
| R17 | P2 | Operational CLI remains incomplete and batch scope can starve targets | Source | F26 |
| R18 | P2 | Completion-won cancellation permanently blocks cleanup | Source | F26 |
| R19 | P2 | Several registration/configuration contracts remain incomplete | Source | F28 |
| R20 | P2 | Progress still writes every update to SQL | Source | F27 |
| R21 | P2 | Regression coverage and completion claims overstate guarantees | Test/code inspection | F29 |

## R01 — P0: retain a complete durable result before allowing purge

Locations: `src/continuum_agent/store.py:1221`, `:1228`, `:1276`, `:1522`;
`src/continuum_agent/sdk.py:979`, `:1047`, `:1365`.

The diff stops trimming results, which fixes one source of immediate loss. It does
not fix deletion of the authoritative operational copy. `_archive_blocker()` still
does not require a permanent full-result representation, a valid transcript pointer,
or discharged dependencies. Automatic delivery anchors a preview, and notification
delivery anchors only a notice. Neither is proof that the full payload is in history.
The purge path deletes the job, deliveries, and published outbox entries without
recording a job-ID/terminal-generation/history anchor in the execution journal.

Reproduced: a full 4,018-character background result in manual mode had a null
transcript pointer. After explicit host acknowledgement, cleanup and outbox
publication, zero-age purge deleted it. Its unique tail was absent from history,
and `sdk.get_job()` returned None. Publication protection only postpones this loss;
it does not establish a permanent result copy.

Suggested fix: persist the complete bounded result or authorized durable artifact
manifest through an explicit archival transaction before marking purge eligibility.
A preview/notice pointer must be a different field from the authoritative result
pointer. Require current-revision retrieval, complete retention representation,
discharged dependencies, and settled publication/callback obligations before deletion.
Store the permanent lookup/dedup anchor before purging operational rows. Historical
lookup should return an expired operational record with its history pointer.

Acceptance: repeat the probe through host-only, notification, automatic-preview,
and paginated-model paths. After restart and purge, the exact tail remains available
through the documented history/artifact contract. Cleanup must refuse a job with
no complete retained representation, even after explicit host acknowledgement.

## R02 — P1: make consumption acknowledgement durable and request-bound

Locations: `src/continuum_agent/sdk.py:148`, `:533`, `:566`, `:637`, `:1091`, `:1096`;
`src/continuum_agent/store.py:321`, `:1141`; `src/continuum_agent/schema.py:231`.

Scoping `_deferred_acks` by conversation fixes cross-conversation flushing. It is
still an in-memory structure, and `_execute_pending()` still flushes acknowledgements
with `model_message_id=None` before the next successful model response. The later
response flush still commits separately from `record_completion()`. The new
`request_id` column is not a durable request-to-rendered-range protocol: the normal
paths defer None and do not register the outgoing prompt's coverage.

Reproduced: a fast supervised result was marked retrieved although the model call
that should consume it failed. No successful response committed after that result.
Process loss can also discard the in-memory queue, and a crash after a response
but before the separate flush cannot be recovered from an exact request association.

Suggested fix: atomically link tool replies/materializations to their delivery ranges.
Persist a model-request record containing the ranges actually rendered. Commit the
response, its coverage acknowledgement, and dependency discharge together. Model
acknowledgement must not be interchangeable with explicit host acknowledgement.
Replay must reconstruct pending coverage from SQL, including result revision.

Acceptance: provider failure, crash before/after response persistence, same-conversation
retry, process restart, and concurrent conversations do not acknowledge data that
was never in a successful consuming request or lose an acknowledgement that was.

## R03 — P1: derive coverage after rendering and compaction

Locations: `src/continuum_agent/sdk.py:497`, `:979`, `:797`;
`src/continuum_agent/types.py:35` (`Message.wire`).

Automatic delivery now acknowledges the constructed preview length rather than the
full result. That is an improvement, but coverage is calculated before the final
renderer truncates the message or compaction removes it. Foreground/get/wait replies
are also acknowledged based on stored content, not on what survived in the prompt.
The delivery budget is still a character allocation rather than available tokens.

Reproduced: with `max_tool_context_chars=128`, an automatic delivery recorded an
acknowledged end offset of 2,048. The actual model message could contain at most
128 characters before its truncation marker; the unseen tail was not in model input.

Suggested fix: render typed delivery chunks with an explicit mapping from final
prompt spans to result revision/ranges. Apply compaction, truncation, JSON escaping,
and token budgeting first, then persist the request coverage from that final mapping.
Do not use a stored tool-message length as proof that its result was model-visible.

Acceptance: small context limits, escaped/Unicode results, multi-job batches,
provider-overflow retry, and compaction never acknowledge removed characters.
The acknowledgement must not exceed the actual result text in the submitted prompt.

## R04 — P1: preserve the agreed required-result completion gate

Locations: `src/continuum_agent/sdk.py:383`, `:889`, `:903`, `:1047`.

`_unread_terminal()` now explicitly excludes all manual-mode results and excludes
automatic/notification jobs once any transcript pointer exists. A notice or preview
therefore makes required work finalizable without retrieval of its complete result.
This changes the requirement from required-result consumption to availability.
The earlier plan and first audit required these to be separate states.

Reproduced: a manual-mode run completed while its required background job was
terminal with `retrieved_at=None`. Notification mode has the same bypass because
its notice sets `transcript_message_id`. A model can finish after a preview even
when an unread result tail contains the decision-changing fact.

Suggested fix: keep `announced`, `previewed`, `retrieved`, and `required` independent.
Required outcomes remain blocking until the agreed result/manifest contract is
consumed. Give bounded get/wait opportunities and pause with an explicit unread
reason instead of completing. If applications need fire-and-forget work, introduce
an explicit host policy for non-required jobs rather than silently changing delivery
mode semantics for every required invocation.

Acceptance: final-answer attempts in every delivery mode cannot bypass a required
unread outcome. A long result is paginated or paused, not declared consumed because
its first page was mentioned. Document and test any explicit non-required policy.

## R05 — P1: initialize the fallback outcome and separate durable settlement

Locations: `src/continuum_agent/execution.py:323`, `:516`.

`_supervise()` declares `outcome: ToolResult` but does not initialize it. Every
branch awaits `_settle()` before assigning `outcome`. If SQL settlement or the
post-commit `events.emit()` raises, `finally` itself raises `UnboundLocalError`
at `running.outcome = outcome`. The event never becomes done, local bookkeeping
is not cleared, and the heartbeat remains live. This defeats the new finally block.

Reproduced by injecting a settlement failure: exception `UnboundLocalError`,
`running.done.is_set() == False`, heartbeat still live. Also, a rejected or already
settled store outcome is ignored: `_supervise()` can expose its local handler
result even when the authoritative SQL state differs.

Suggested fix: establish an uncertain fallback before entering try. Use a nested
non-failing cleanup finally that always releases waiters and local tasks. Separate
outcome persistence from observer publication. On a rejected settlement, obtain
and return the authoritative committed outcome or report unresolved ownership;
never return a local success in disagreement with SQL.

Acceptance: inject failure before settlement, after its commit, during observer
publication, and after ownership loss. No unbound exception or orphan heartbeat
occurs, and the foreground response agrees with the authoritative outcome.

## R06 — P1: consume the backend's cancellation result

Locations: `src/continuum_agent/execution.py:419`, `:454`, `:484`;
`examples/subprocess_adapter.py:116`, `:205` (cancel/collection lifecycle).

The SDK now calls `adapter.cancel()`, but `_forward_cancel()` discards its returned
AdapterStatus. It then calls status again. The reference subprocess adapter removes
the operation during cancellation collection, so the next status reports unknown
operation/uncertain. The fake adapter tests retain their operations and miss this.
Heartbeat and invocation can also poll/collect the same operation while cancellation
is collecting it, without a serialized terminal-result cache.

Reproduced through SDK registration of the actual reference adapter: cancellation
terminated/reaped the subprocess, yet the stored state was `uncertain`, error type
`uncertain`, and the adapter had no remaining operation to query.

Suggested fix: preserve and interpret cancellation's returned terminal outcome.
Serialize start/status/cancel per operation or retain an immutable terminal cache
so repeated/concurrent observation returns the same answer. Nonterminal cancellation
responses can continue bounded polling; confirmed terminal ones need no destructive
second read. Persist the handle and terminal status consistently.

Acceptance: SDK-level cancellation of the reference subprocess adapter records
confirmed `cancelled`; completion-won races retain the completed result; repeated
status/cancel and heartbeat concurrency cannot turn a known result into unknown.

## R07 — P1: place deadlines around every shutdown stage

Locations: `src/continuum_agent/execution.py:419`, `:776` (`close`);
`src/continuum_agent/sdk.py:198`.

Supervisor close awaits `_forward_cancel()` before starting its grace wait. A hung
backend cancel therefore blocks indefinitely. The final shielded settlement has
no bound either. SDK close still uses unbounded gather for resume/run tasks and
unbounded adapter closers. The new bounded task wait does not bound these other stages.

Reproduced: a fake adapter's cancel awaited a controlled event. With shutdown grace
0.02 seconds, close remained blocked after 0.15 seconds before reaching its timer.
The probe released the event afterward to clean up.

Suggested fix: define a total shutdown budget and allocate finite time to cancellation
forwarding, drain, task cancellation, settlement, observer publication, and adapter
close. Do not rely on `wait_for()` cancellation alone when callbacks can suppress
cancellation. Report abandoned external work honestly and ensure pending settlement
is recoverable without keeping the caller blocked forever.

Acceptance: hung cancel/status/close/model/SQL callbacks and cancellation-suppressing
tasks cannot exceed the documented close bound; no late task uses a closed store
or overwrites a newer authoritative outcome.

## R08 — P1: put fencing predicates in the SQL mutation itself

Locations: `src/continuum_agent/store.py:671`, `:703`, `:735`, `:773`, `:894`, `:1656`.

The generation column and preliminary checks are present, but the SQL still permits
the races they are meant to prevent. In `claim_job()`, two PostgreSQL transactions
can both SELECT queued; the UPDATE also accepts `running`, so the second can take
over the first claim, increment the generation, and start the side effect again.
`claim_next_queued()` does not check update rowcount: a losing claimer can return
the winner's row as a successful claim. Several settlement/progress/reconciliation
updates omit the generation/expiry predicate they checked earlier. Heartbeat renews
even an already expired lease. Optional generation compatibility wrappers bypass
the new fence entirely.

Suggested fix: atomically claim with `UPDATE ... RETURNING` and exact expected state,
or lock the selected row and recheck it. Verify rowcount for every claim. Require
owner, expected generation, allowed current state, and valid lease in the mutation;
include the examined expired lease/generation when reconciling. Make fenced tokens
mandatory on internal worker mutations; expose any legacy bypass separately and
do not use it in production worker paths.

Acceptance: real PostgreSQL barriers force both claimers past their read and prove
one worker dispatches. Repeat for queued cancellation, progress/settlement versus
resolution, expired heartbeat, and delayed reconciliation. Sequential stale-generation
tests do not prove this property.

## R09 — P1: distinguish dispatch-ready work from a live registration

Locations: `src/continuum_agent/execution.py:186`, `:650`, `:696`;
`src/continuum_agent/sdk.py:136`, `:566`, `:637`;
`src/continuum_agent/store.py:855`, `:1687`.

Every queued row is now selected by reconciliation immediately, including a job a
live foreground caller has just registered but not yet claimed. There is no durable
dispatch-readiness state tied to its committed original tool response. Reconciliation
can therefore win the claim and launch it before the intended path commits its
envelope/dependency. Claim failure can hand off even foreground-only work.

Recovery targets contain only custom tools. Built-in run_command/execute_skill and
skill identity/version are not registered for restart. `_resume_claimed()` claims
before checking target existence; with no target it leaves a started running row
that eventually becomes uncertain even though no handler was invoked. Adapter
reconnect is still unused. Journal recovery still omits status `background`, and
envelope/dependency/tool completion remain separate transactions.

Suggested fix: persist dispatch readiness atomically with the response/dependency
contract, or use an explicit live dispatch reservation that a sweeper cannot adopt.
Resolve and authorize the exact tool/skill/backend/version before claiming. Treat
missing registry capability as blocked configuration, not a fictitious started
attempt. Implement declared reconnection or explicitly scope it out. Recover all
journal states through one consistent execution association.

Acceptance: pause between registration/claim/envelope and run a second reconciler.
One authorized execution occurs through the correct response channel. Missing-target
jobs remain safely unstarted, and skill/built-in recovery works or reports a precise
configuration requirement without manufacturing uncertain side effects.

## R10 — P1: move retention aggregate filtering to HAVING

Location: `src/continuum_agent/store.py:1426`
(`conversations_with_eligible_jobs`).

The cursor predicate uses `func.min(retrieved_at)` in `WHERE`. Aggregate predicates
belong in HAVING after grouping, or in a query around a grouped subquery. The first
page works because no cursor predicate exists, so small tests miss the defect.
Once enough eligible conversations require page two, maintenance raises and cannot
advance. Since retention and outbox publication share a try block, retention failure
also skips that iteration's publisher.

Reproduced by calling the method with a cursor: SQLite raises
`OperationalError: misuse of aggregate: min()`. The constructed aggregate WHERE
is invalid for PostgreSQL as well; that dialect was not run in this audit.

Suggested fix: use grouped HAVING or a grouped subquery with outer keyset filtering.
Test more conversations than a batch and continue until wraparound. Isolate
maintenance stages so a retention failure does not stop unrelated publication.

Acceptance: at least three retention pages work on SQLite and PostgreSQL, including
equal timestamps, blocked candidates, new arrivals, and cursor reset at end.

## R11 — P1: reserve capacity transactionally and enforce actual output quotas

Locations: `src/continuum_agent/execution.py:145`, `:186`, `:516`;
`src/continuum_agent/config.py:98`; `src/continuum_agent/store.py:1014`, `:1514`.

Admission still performs counts and byte checks separately from registration/claim.
The added physical-byte count is useful, but it is a preflight check, not a reservation.
Recovery can bypass it. `max_result_bytes` is now never consulted by the execution
path; arbitrary output is stored in full. In-flight jobs can independently exceed
the aggregate quota after being admitted, so the configuration does not bound
database growth during execution.

Controlled probe: force two admission checks to finish before either registers.
Both real dispatches proceed, producing **2 running jobs with global limit 1**.

Suggested fix: use a transactional reservation/claim primitive for global and
conversation slots, queue capacity, and any reserved output budget. Release tokens
on all lifecycle paths. Enforce the per-result contract before the terminal commit,
using an explicit oversized-result failure or durable artifact manifest/spooling
with quota. Preserve truthful side-effect status if output storage fails.

Acceptance: multi-instance concurrent admission/recovery cannot exceed slot limits.
A single oversized result and multiple simultaneous outputs cannot silently bypass
configured storage limits or force deletion of unread data.

## R12 — P1: remove exception-class inference of external certainty

Location: `src/continuum_agent/execution.py:356`.

The exception handler calls ValueError, TypeError, KeyError, and PermissionError
"pre-effect" error classes and records them as certain failures. These exceptions
can occur after a successful external action, such as parsing a committed response.
Moving this assumption into a comment does not make it a valid side-effect contract.

Reproduced with a handler that records a simulated external receipt then raises
ValueError: stored state `failed`, `side_effects_certain=True`, despite the effect
already occurring. A caller interpreting a certain failure as safely retryable can
duplicate the operation.

Suggested fix: validate SDK arguments/permissions before dispatch and classify those
known pre-dispatch failures there. Arbitrary handler exceptions after dispatch
default to uncertain unless a typed backend/domain outcome explicitly establishes
the effect/result. Keep a stable idempotency key for permitted reconciliation/retry.

Acceptance: post-effect ValueError/KeyError/etc. is not represented as a known
non-action; pre-dispatch validation failures remain ordinary safe tool errors.

## R13 — P2: explicitly acknowledge empty successful/terminal results

Locations: `src/continuum_agent/sdk.py:797`, `:979`.

Get/wait acknowledge only truthy result text; automatic delivery defers an ack only
when `end > start`. Therefore a valid empty result is never acknowledged by these
paths. It remains in the active/unretrieved view and cannot be cleaned automatically.

Reproduced: an empty background result completed its run, but `retrieved=False`;
cleanup skipped it as `not_retrieved` after its terminal status had been delivered.

Suggested fix: define a zero-length result acknowledgement for the current terminal
revision, associated with the successful consuming model request just like any
other range. Distinguish empty successful output from unavailable/nonterminal data.

Acceptance: empty completed/failed/cancelled outcomes can be fully retrieved and
cleaned through public model tools without a special host override.

## R14 — P1: bind scheduler claims to the intended run and revision

Locations: `src/continuum_agent/sdk.py:282`, `:323`, `:1176`;
`src/continuum_agent/store.py:1309`, `:1341`, `:1353`, `:1366`.

Automatic resume now rechecks paused status and async waiting reason under lease,
but the claimed expected run ID is not passed into `_with_runner()`/`_owned_run()`.
The code resumes whichever run is currently active. Generation checks on defer/ack
are optional and do not validate claim expiry. `defer_work()` does not compare the
handled revision to a newer arrival, so a completion can clear a retry delay and
then have that delay reinstalled by an older claim. `rearm_work()` still does not
advance a fully handled revision. Stale waiting reasons can survive non-step-limit
pause branches, such as `model_stalled`.

Suggested fix: pass an immutable expected run/revision/generation claim into the
leased resume operation. Check the actual run reason and async waiting metadata
together, and preserve cumulative budgets. Condition defer/ack on the exact active
claim/revision and lease validity; ensure rearm creates unhandled work when needed.
Discharge or retire intent handled by foreground work to avoid permanent retries.

Acceptance: changing the active run or pause reason between claim and lease cannot
resume the wrong task. A newer completion cannot be postponed/cleared by a stale
claim, and a fully handled work row can be safely rearmed after a later pause.

## R15 — P1: apply capability policy to unregistered skill callbacks too

Location: `src/continuum_agent/sdk.py:673` (`_execution_target`).

Direct ToolSpec/SkillSpec foreground-only targets are now protected. The fallback
execute_skill target sets `background_supported=True` whenever an application
callback exists, even when the named skill has no registered capability. Explicit
background rejects that same skill, but foreground execution can still hand off
automatically. This retains the capability bypass for the callback integration path.

Suggested fix: resolve the named skill's executable/lifetime capability consistently
for both explicit background and foreground handoff. An unregistered/foreground-only
skill retains the bounded foreground contract unless the host explicitly registers
a resolver/capability permitting background execution.

Acceptance: a slow fallback skill without async registration never promotes; the
same skill with a valid capability does promote at the internal threshold.

## R16 — P2: complete the outbox publisher's ownership and identity contract

Locations: `src/continuum_agent/store.py:1564`, `:1580`, `:1587`;
`src/continuum_agent/execution.py:516`, `:752`;
`src/continuum_agent/sdk.py:1123`; `src/continuum_agent/config.py:116`.

The publisher is now implemented and purge protects unpublished rows. However,
`claim_outbox(owner)` never uses owner or returns a fenced claim. Concurrent
PostgreSQL publishers can claim the same rows; mark/retry mutations accept only an
ID, so stale publishers can alter current publication state. `_settle()` emits a
terminal EventBus event immediately, then the outbox emits another without the same
stable public event identity. Run attribution is discarded by the publisher's None
run ID. `outbox_publish_seconds` is unused; publication follows reconciliation cadence.

Suggested fix: publish a stable logical event ID and original run attribution,
with an actual owner/generation/expiry token on claim and acknowledgement. Choose
one durable logical event creation path so replay duplicates can be deduplicated
unambiguously. Use the configured publication cadence independently of retention.

Acceptance: two publishers and crash-after-publication replay preserve one logical
event identity; stale retry cannot change a successor's state; publication timing
matches configuration and survives maintenance failure.

## R17 — P2: finish CLI inventory, scope-first selection, and truthful recovery

Location: `src/continuum_agent/manage.py:44`, `:53`, `:85`.

Unscoped status still uses `conversations_with_terminal_jobs()`, so running-only
conversations remain invisible. Scoped reconciliation filters after the global
limited expiry query, so a target behind another conversation's batch can report
nothing despite eligible jobs. Queued rows are reported as `recovered` without
actually being claimed/dispatched or resolving a target. Cleanup dry-run uses a
fixed first 100 terminal rows rather than the same eligible candidate query/batch
as execution, so large prefixes can produce a misleading preview.

Suggested fix: query scope before applying limits; paginate all operational inventory.
Distinguish `recoverable`, `blocked_missing_target`, and actually `recovered`.
Share the same candidate/eligibility implementation for dry-run and real cleanup,
including configured batch size, age, dependencies, and permanent-copy requirements.

Acceptance: running-only work appears in status; a scoped target beyond the first
global batch is processed; recovery reports only work actually scheduled; dry-run
and execution agree on a dataset larger than one batch.

## R18 — P2: settle cancellation requests when completion wins

Locations: `src/continuum_agent/store.py:773`, `:933`, `:1276`.

A running job can receive cancellation and then legitimately finish before the
backend stops. `settle_job(completed/failed)` does not resolve the cancellation
request; `_archive_blocker()` then returns `cancel_unresolved` forever unless the
final state is cancelled. The new preservation of adapter completion outcomes
makes this race more important, not less.

Suggested fix: record a cancellation-request disposition separate from termination
confirmation: completion-won, cancelled, unconfirmed, or superseded/resolved. A
known terminal completion can settle the request without falsely claiming it was
cancelled. Use that disposition for retention eligibility.

Acceptance: request-cancel racing successful completion preserves the true outcome,
does not claim cancellation, and becomes cleanup-eligible after result consumption
and permanent archival obligations are met.

## R19 — P2: reconcile the remaining registration and configuration contracts

Locations: `src/continuum_agent/tools.py:215`, `:257`;
`src/continuum_agent/config.py:79`; `src/continuum_agent/types.py:247`.

Tool-name validation and adapter-only ToolSpec are improved. Remaining gaps include:
Pydantic aliases can still collide with reserved `execution_mode`; SkillSpec timeout
and general float config can accept infinity; raw JSON Schema support promised by
the plan is still absent; durable handler/backend version matching is not enforced;
and optional cancel/reconnect capabilities are not concretely expressed in the
protocol. Async callable objects returning awaitables can also take the thread
path and return an unawaited coroutine rather than a ToolResult.

Suggested fix: define the supported schema surface explicitly, enforce finite
registration/config limits and serialized aliases, version the registry identity,
and type adapter capabilities. Handle returned awaitables consistently or reject
unsupported callable forms at registration. Do not describe unimplemented schema
or reconnection contracts as complete.

Acceptance: invalid aliases/infinite limits/callable forms fail before dispatch or
execute correctly under a documented contract; recovery refuses mismatched handlers
without creating side effects under the original job identity.

## R20 — P2: throttle progress persistence, not just progress events

Locations: `src/continuum_agent/execution.py:557`;
`src/continuum_agent/store.py:735`.

The diff correctly checks UTF-8 bytes and releases local progress buckets. It still
writes to SQL for every progress call. Event throttling happens after that write.
A chatty handler can monopolize database slots and delay ownership maintenance.
Progress revision uses a read/literal increment rather than a race-safe increment,
and its mutation does not repeat all state/expiry checks from its preliminary read.

Suggested fix: coalesce/time-throttle updates per job, atomically increment revisions,
flush final progress, and keep control/lease heartbeats independent of progress.
Reuse the mandatory claim token and valid-lease predicates from R08.

Acceptance: thousands of progress calls produce a configured bounded SQL/event
rate, preserve the latest state, and cannot starve cancellation or lease renewal.

## R21 — P2: correct tests and completion claims before closing findings

Locations: `tests/test_async_hardening.py:354`, `:489`, `:737`, `:800`;
`local-test-lab/checks/async_store.py:47`;
`local-test-lab/harness/verification.py:50`; `PLAN.md:3`;
`.github/workflows/tests.yml`.

Some new tests prove narrower properties than their names/comments claim:

- `test_cleanup_refuses_a_job_with_no_authoritative_copy` only checks unread status,
  then explicitly permits archive after host acknowledgement without creating a
  permanent copy. It misses and effectively approves R01.
- The automatic-resume test declaration is on the same line as a comment at line
  489. It is not collected as an independent test; its indented body executes as
  part of the preceding stalled-model test.
- The generation test mutates a stored generation before calling settlement. It
  proves a sequential preliminary check, not the concurrent SQL interleaving in R08.
- The lab's `second claim refused` check is sequential, and the existing concurrent
  integration test for `claim_jobs()` concerns embedding jobs, not supervised
  `claim_job()` dispatch. Neither demonstrates exactly one supervised claimant
  when both have already read queued.
- Lab delivery verification now skips messages whose jobs no longer exist. Without
  a permanent anchor/full-result check this can hide missing accounting after purge,
  including the confirmed result-loss case.

PLAN.md's claim that the listed resilience defects are fixed/test-pinned is therefore
premature. Green normal-path runs do not cover settlement failure, final rendering,
multi-page retention, real reference-adapter SDK cancellation, or purge preservation.
Lint still fails with 31 findings and typing with 39 errors; some are pre-existing
or optional-dependency issues, so establish an explicit baseline rather than treating
the count alone as a regression score.

Suggested fix: turn each reproduced second-audit scenario into a focused independent
test with a precise invariant. Add real PostgreSQL barriers for supervised claims
and terminal/reconciliation races. Make the test suite verify permanent result
content/digest after purge, not simply absence of live rows. Keep documented guarantees
marked pending until the corresponding acceptance test passes. Restore independent
test collection and run agreed lint/type/package/migration gates in CI.

Acceptance: every R01–R20 acceptance criterion has a named regression; real-service
tests execute and pass where required; unresolved/deferred contracts are accurately
documented; normal unit success is not used to close untested concurrency guarantees.

## Recommended fix order

1. **Protect data and consuming-request integrity:** R01–R04. Define permanent
   result representation and durable rendered coverage together before changing
   retention again. Keep the feature opt-in while these are unresolved.
2. **Repair settlement and backend ownership:** R05–R09, R12, R15. Give every worker
   mutation a real claim token; preserve authoritative terminal/cancellation status;
   bound shutdown; distinguish committed dispatch-ready work from live registration.
3. **Fix maintenance and admission:** R10–R11, R13–R18. Correct the SQL query,
   reserve capacity, handle empty outcomes, and finish run/work/outbox/cleanup states.
4. **Finish contracts and proof:** R19–R21. Tighten supported APIs, progress bounds,
   independent regressions, PostgreSQL concurrency verification, and release docs.

Use a new migration after v3 for additional tables/columns/anchors rather than
silently changing an already applied v3 schema. Preserve uncommitted user work
and leave the historical audit reports intact for traceability.

## Closure checklist

- Exact full results or documented durable manifests survive operational purge and
  remain discoverable by job ID/history reference.
- Only ranges in a successfully committed consuming request are model-retrieved;
  required unread results cannot be finalized away.
- Settlement failure and ownership loss cannot strand waiters or expose an
  unauthoritative local success.
- Reference-adapter cancellation works through SDK APIs, including repeated and
  concurrent observations, and all shutdown stages honor a finite budget.
- Supervised PostgreSQL claim/terminal/reconciliation tests prove one fenced winner
  under deliberately overlapping transactions.
- Registration/dispatch/recovery/capacity transactions and all maintenance pages
  pass crash, batch-boundary, and multi-instance tests.
- CLI/dry-run reports and outbox events remain scoped, attributable, and truthful.
- All required unit, integration, migration, lint/type, and installed-package gates
  pass, or any explicitly deferred nonessential contract is documented honestly.

Current result: **closure is not supported by the evidence**. The changes are a
substantial improvement, but the confirmed lifecycle failures above still require
another implementation and verification pass.
