# Durable recovery for runs and nested agent tools

## Goal

Make a crashed or interrupted run discoverable so the host can continue it in the environment that owns its agent. An agent environment may be offline, unloaded, or reachable only by another worker. A tool call may invoke another agent, and that agent may invoke further agents or ordinary tools. Each operation must survive worker loss according to its own recovery contract.

For example, a main run calls a review agent, which calls a test runner. After a crash the host can schedule the test runner independently. The test result makes the review runnable, and the review result makes the main run runnable. A blocking parent releases its run lease when it parks. A background parent can continue until it reaches its existing background wait boundary. A detached child can finish after its parent's turn ends and deliver through the existing detached-result path.

This is an implementation plan. Names and code blocks below specify proposed contracts. The current checkout has schema revision 32. Recheck the revision and repository instructions before coding.

## Current code to read first

| Area | Current entry points and behavior |
| --- | --- |
| Run acceptance and routing | `scopes.py` exposes `enqueue()`, owner-scoped `create_conversation()`, `resume()`, and system-scoped `list_runnable()`. `control.py::list_runnable` projects partition and `ExecutionIdentity.agent_id`. `lifecycle.py::RunnableConversation` carries the candidate's conversation and run IDs. Agent ID can identify many runs. |
| Run checkpoint | `sdk.py::_resume`, `_with_runner`, `_drive_with_endpoints`, `_drive`, and `_execute_pending` are the entry points to trace for conversation authority and the persisted tool journal. The private resume entry already accepts `expected_run_id`. The public scope currently omits it. |
| Bulk recovery | `sdk.py::_resume_unfinished` discovers unfinished runs, can clear usage holds, and schedules `_recover_run`. The scheduled retries currently target a conversation, so carry the selected run ID through the retry loop. |
| Wakeups | `sdk.py::_run_scheduler`, `_handle_work`, `_resume_claimed_work`, and `_wake_for_results`. `store.py::_bump_work`, `pending_work_conversations`, `claim_work`, `ack_work`, and `defer_work` manage durable revisions, claims, and retry times. A wakeup can resume a paused run or create a new run for detached results. |
| Tool dispatch | `execution.py::ExecutionSupervisor.dispatch` and `_invoke_adapter` register, claim, start, save a remote handle, poll, and settle. `store.py::register_execution`, `claim_job`, `claim_next_queued`, `set_remote_operation`, `settle_job`, and `mark_job_uncertain` own the durable transitions. `schema.py::async_jobs` is the job record. |
| Tool recovery | `ExecutionSupervisor.reconcile_expired` starts unclaimed queued jobs, probes `ReconnectableExecutionAdapter.reconnect` when a remote handle exists, and otherwise marks started work uncertain. `reclaim_remote_job` advances both the lease generation and the existing `attempts` counter even on reconnect, so neither identifies a backend launch. `sdk.py::_settle_existing_call` also has a separate `idempotent_executors` replay path through `Store.reopen_job`. Audit its callers and replace that second restart path with the common policy. |
| External completion | `ToolPending`, `control.py::park_pending`, `enter_waiting_tool`, `submit_result`, and `expire_overdue` implement push completion. `scopes.py::submit_tool_result` carries the execution key, optional job ID and completion capability. Existing duplicate, conflict, authorization, and late result behavior is part of the contract. |
| Run-side delivery | Trace `sdk.py::_settle_existing_call`, `_resolve_from_job`, `_continue_waiting`, and `_dispatch_external`, plus `store.py::commit_background_reply` and `_bump_job_work`. Keep ordered tool replies, durable transcript application, archive anchors, and existing fork delivery semantics. |

All module paths above are under `src/perennial_agent/`. Read [lifecycle.md](lifecycle.md), [tools.md](tools.md), [orchestration.md](orchestration.md), and the crash-recovery example under `examples/orchestration/` before changing interfaces.

## Ownership and identifiers

- The SDK owns the run checkpoint, conversation lease, tool journal, job authority, final tool result, transcript application, and durable wakeup.
- The host owns agent placement, environment readiness, worker dispatch, and the durable mapping for a tool that launches a child agent. A recoverable adapter owns backend operation discovery, replay guarantees, and cancellation confirmation.
- Route by authenticated owner, partition, and stored execution identity. Use the agent ID to select an environment, and the conversation ID plus exact run ID to execute a turn. When configured, the registered profile revision and sandbox/project identity must match before dispatch.
- Keep distinct identifiers for a logical tool execution, physical launch, and current worker authority. The existing execution key is stable for one tool call. Add a persisted launch number to distinguish physical attempts. The existing claim generation fences worker writes and advances on takeover or reconnect. The job's existing `attempts` counter may retain its operational meaning.
- Backend launch identity is `(execution_key, launch_number)` within the trusted backend tenant namespace. Retransmission of that identity must resolve to the same backend operation when the backend declares deduplication. Each permitted replacement launch increments the number once. Reconnects keep it unchanged.
- A child link identifies a particular child conversation and run. A parent can have many child links. Use a dedicated child conversation per logical invocation in the reference adapter. A child run has one owning call in the reference implementation. Detached delivery followers are recipients and do not become owners of that run.

## Host-managed scheduling

Add a validated SDK configuration setting `execution_scheduling: Literal["sdk", "host"]` with default `"sdk"` for standalone deployments. Configure every execution worker serving the same host-managed partitions with `"host"`. Document that enabling an SDK scheduler on an overlapping partition authorizes that worker to take the corresponding work.

In host mode, keep maintenance that persists and publishes facts, including authorized external completion, deadlines, outbox processing, and retention. Disable any maintenance path that starts or reattaches tool operations, resumes a model turn, or creates a detached wake run. Split the dispatching portions out of periodic maintenance instead of shutting down the maintenance loop. Audit calls from lazy maintenance in `ExecutionSupervisor.dispatch` and explicit operator APIs, as well as `_run_scheduler`. Reject system bulk `resume_unfinished()` and bulk usage-hold clearing in host mode. SDK mode should use the same per-item execution primitives as the host mode.

### Public entry points

Implement these at the existing scope boundary. The signatures below omit imports and unrelated existing options.

```python
# Existing owner and system scopes. Authorize before invoking the runner.
async def resume(
    conversation_id: str, *, expected_run_id: str | None = None
) -> RunResult: ...

# System scope. A read-only snapshot, routed through existing partition rules.
async def list_recovery_work(
    *, agent_id: str | None = None, limit: int = 50, after: str | None = None
) -> RecoveryWorkPage: ...

# System scope. Re-read and claim one exact listed item, then handle it.
async def execute_recovery_work(item: RecoveryWorkItem) -> RecoveryReceipt: ...
```

- Reuse existing authorization, lifecycle hooks, operator-only checks, and execution identity checks. Listing may be available to a properly scoped control-plane worker. Execution requires an execution-capable worker. Do not accept route fields from tool arguments or use listing data as authorization.
- `resume(expected_run_id=...)` checks under the acquired conversation lease. With a newer active run, return the recorded result for the requested run if it exists. With an unknown ID, use the existing scoped missing-run error contract. Neither case can execute the newer run or create a turn. A suspended, waiting-authorization, or unresolved-tool run follows existing control semantics. Keep conversation-only resume for interactive callers. Orchestrators always use an exact target.
- `RecoveryWorkItem` is a discriminated union with common `conversation_id`, `partition`, `agent_id`, and relevant persisted identity metadata. Its variants are `RunWork(run_id, reason)`, `WakeWork(revision, eligible_run_id)`, and `ToolWork(job_id, claim_generation, launch_number, state_revision)`. A null wake target is meaningful for idle detached delivery. Never use it as a wildcard for a different active run. `RecoveryReceipt` distinguishes `handled`, `stale`, `busy`, `deferred`, and `needs_attention`; use a stable reason code and optional durable retry time.
- Run work includes eligible queued, interrupted, runner-lost, and cancellation work from `list_runnable`. Keep existing signals support. For a signal with no active run, use the existing signal claim/consume semantics with a distinct item kind or explicit source identity. Do not pass a null run ID to implicit resume and let it select an arbitrary turn. Failed and uncertain work remains available through existing inspection APIs.
- Wake work lists due unhandled `conversation_work` revisions, including eligible generation gates, usage holds after a durable readiness signal or scheduled retry, background completion, and idle detached delivery. A usage hold must not become ready just because a worker restarted. Handle stale or ineligible revisions through the shared classifier in `_resume_claimed_work`. Incorporate existing manual-delivery and suspended-run rules.
- Tool work lists due unstarted or expired jobs using the same classifier for SDK and host dispatch. Unstarted foreground-only calls remain eligible through exact parent resume, where foreground restrictions can be enforced. Already launched operations are independently recoverable even if their result is blocking. Push-pending continuations already have an owner and an independent deadline. Exclude them from generic recovery until the existing continuation contract requires action. Exclude live leases.
- Page deterministically with an opaque keyset cursor over a stable total order such as `(eligible_at, kind, unique_id)`, using database-side scope, agent and due-time filtering before limit. Apply filters to every source. Cap page size and allow repeated sweeps from the start. A page is advisory and at least once. The host keeps polling and workers compare the listed identity with current persisted state. A moved or newly eligible item can appear on the next sweep.
- Initial mode changes apply to automatic recovery and wakes. A live, explicitly started turn may invoke its declared tools normally. For work requiring another environment, use an adapter or existing external executor to dispatch there. An offline host leaves listed items pending and never calls the execution endpoint on a substitute worker.

### Wakeup claim and acknowledgment

Reuse `conversation_work` rather than introduce a second event queue. On host dispatch, claim the exact revision and verify the expected target in the same conditional transaction. If a new revision superseded it, return `stale` and let the next poll discover the new row. Keep the existing SDK coalescing behavior only where a consumer explicitly claims the latest revision and uses the returned target.

A wake consumed for a run acquires normal run authority and binds to that run. For an idle wake, acquire conversation authority and recheck idle state and available result revisions before creating the existing deterministic detached wake request. Use its result-derived request ID across all modes. If a run becomes active in between, leave delivery intact and use the existing delivery path at the active run's boundary. Do not acknowledge a deferred wake as handled merely because a lease is busy.

Renew the wake claim if it must remain valid while a model call is in progress, or acknowledge after a durable handoff that remains discoverable after a crash. Ack only the processed revision under the same still-valid claim generation. When deferring, release only the caller's generation and apply backoff only if the pending revision still matches. In particular, audit `Store.defer_work` because its current release update does not filter on generation. Preserve the ability for a newly committed revision to clear old backoff. Test that a stale worker cannot release a successor's live claim.

## Tool recovery contract

Keep existing `ExecutionAdapter.start/status/cancel/reconnect` support for their current semantics. Add an explicit recovery-capable adapter protocol with typed read-only recovery lookup. Use a single engine to apply the recovery policy. A handle-only adapter that implements the existing `reconnect` provides attach-by-handle, with an ambiguous failure treated conservatively. A plain handler has no recovery capability and defaults to manual reconciliation when its effect may have started.

```python
@dataclass(frozen=True, slots=True)
class ToolAttemptRef:
    execution_key: str
    launch_number: int
    remote_operation_id: str | None

@dataclass(frozen=True, slots=True)
class Attached:
    operation: RemoteOperation

@dataclass(frozen=True, slots=True)
class Finished:
    status: AdapterStatus  # Validate terminal and map through existing result handling.

@dataclass(frozen=True, slots=True)
class Unavailable:
    retry_after_seconds: float | None = None

@dataclass(frozen=True, slots=True)
class ConfirmedAbsent:
    pass  # Authoritative guarantee that no operation was accepted for this launch.

@dataclass(frozen=True, slots=True)
class ConfirmedStopped:
    pass  # The prior process stopped. It may already have produced effects.

@dataclass(frozen=True, slots=True)
class UnknownOutcome:
    pass

RecoveryProbe = (
    Attached | Finished | Unavailable | ConfirmedAbsent | ConfirmedStopped | UnknownOutcome
)

class RecoverableExecutionAdapter(ExecutionAdapter, Protocol):
    async def recover(self, attempt: ToolAttemptRef) -> RecoveryProbe: ...
```

`recover()` may query by backend handle or by launch identity when the handle was lost. The operation it returns must belong to that exact attempt and namespace. It may read backend state or establish a read/poll connection. Starting, replacing, or cancelling an operation belongs to explicit actions under SDK authority. Use bounded I/O. Timeout, an unavailable registry, HTTP service unavailability, and absent local configuration cannot establish absence or confirm a stop. An expired lease or missing PID alone cannot establish either. A backend with an eventually consistent lookup must return `UnknownOutcome` or `Unavailable` for an inconclusive lookup. To report `ConfirmedAbsent`, the backend must account for delayed launch requests, such as through an atomic reservation, a server-side fence, or durable deduplication of the launch identity.

Declare policy on trusted tool registration and persist it alongside the existing execution target fingerprint. Compare the persisted policy separately when resolving a target. Keep the existing fingerprint calculation stable so an upgraded job can still attach to its original backend. A migrated in-flight job with a conservative policy keeps that policy even if the registered tool now permits replay. A new policy applies to new jobs. User or model arguments cannot opt into replay. Keep temporary inability to load a pinned target distinct from a definitive identity mismatch. Defer the former. Report the latter through the existing execution refusal or uncertainty path. Use these mutually exclusive policies initially.

| Policy | Automatic recovery |
| --- | --- |
| `manual` | Attach and settle when the backend can prove what happened. An ambiguous outcome requires host reconciliation. |
| `deduplicated_launch` | May send the same launch identity again to a backend that guarantees get-or-create, with identical inputs and target. It consumes the same launch number and the original deadline. Use bounded transport retries. |
| `restart_if_stopped` | May allocate a new launch after a backend confirms the prior operation stopped and the tool registration explicitly permits replay of its effects. Use an isolated workspace per attempt for the test runner example. |

All policies can issue the initial dispatch when the journal proves dispatch intent was never written. An authoritative `ConfirmedAbsent` may allow the same launch to proceed if the original request cannot later create a second operation. `Attached` polls the original operation, `Finished` settles its recorded outcome, and `Unavailable` defers without manufacturing a terminal result. `ConfirmedStopped` with a policy that lacks safe restart should settle a confirmed backend failure/cancellation if the adapter supplies one, or require reconciliation if effects remain unknown. `UnknownOutcome` requires reconciliation except for an explicitly deduplicated same-launch retransmission. A deadline or cancellation request blocks replacement launches. Preserve user cancellation and the existing distinction between a confirmed termination and an unknown outcome.

### Durable fields and transaction boundaries

Use the existing `async_jobs` journal. Add `launch_number` (zero before the first launch is reserved), `dispatch_intent_at` (nullable UTC database time for the current launch), and `recovery_due_at` (nullable UTC database time). Persist the normalized recovery policy and maximum launches for the job, or pin them equivalently in the authoritative persisted target contract and verify on every recovered dispatch. Use existing job state, `started_at`, and `deadline_at` for lifecycle timestamps. Keep a structured durable event for each replacement and each terminal recovery decision so prior attempt identity remains auditable. Index due recovery queries using actual query plans for both backends.

1. **Register and claim.** Reuse the logical job row, validate the authorized tool call, and acquire the job lease. The claim and actual launch are separate milestones. Preserve the absolute execution deadline from the first claim on every reconnect, deferral, and replacement. Use database time for eligibility and the existing monotonic budget snapshot for local timers.
2. **Reserve the launch before I/O.** Under current owner and generation, validate state, deadline, and cancel flag. Reserve launch 1 if this is the initial dispatch, then commit dispatch intent. Expose the launch number and stable launch key on `AsyncJobController` or in an explicit start context. Update all start paths, including plain handlers, so no external invocation occurs before the marker. Keep `controller.execution_key` stable. Deduplicated same-launch sends reuse the same marker and launch number. A recorded intent with no saved handle means dispatch may already have happened.
3. **Save the handle.** After dispatch, write the exact returned remote handle under owner, generation, and launch number checks. If authority was lost, the old worker must stop writing. Recovery will find the accepted operation through the backend's launch identity or classify the uncertainty. Never hold a SQL transaction while calling the backend.
4. **Claim before probing.** Take an expired job using an atomic compare-and-swap over job ID, expected current generation, launch number, state revision, due time, lease expiry and allowed states. Revalidate route and cancellation/deadline policy under the claim. The new generation owns recovery. A lease expiry during a bounded probe permits another worker to recover; stale probe results cannot change state. Renew the lease when continuing to poll. Reuse this primitive for automatic and host-driven paths.
5. **Apply the decision.** Persist a returned handle and attach using the same launch and remaining budget. For a finished probe, use the standard fenced settlement and result publication path. On `Unavailable`, atomically release ownership, keep the job operational, and set capped backoff with jitter in `recovery_due_at`. Cap the due time at any nearer deadline and let a deadline or cancellation signal bypass backoff for control processing. Preserve the handle and launch identity. Unavailable jobs must not head-of-line block other agents. On an allowed restart, increment the launch number, clear the old handle and attempt-local progress, and reserve the replacement before backend I/O. Preserve the original tool authorization, deadline, accepted transcript envelope, and result routing. Update the revision so stale work items fail. Event emission for durable launch transitions must use the existing transactional publication mechanism.
6. **Publish once logically.** Terminal settlement fences on the active claim and launch. Any asynchronous callback that can outlive its attempt must carry or authenticate a launch-bound completion token. Validate it in the same transaction as the result write. Retried identical completion is idempotent. A stale attempt or conflicting terminal write cannot replace a newer result. Persist result, outbox, and wakeup through existing settlement paths.

For the repository implementation, read the exact row under the existing SQL write transaction and use its database clock. Reuse the repository's scoped locking patterns. Every recovery mutation after claiming uses these predicates before changing the row, and modifies related journal/wakeup rows in that transaction.

```python
# Illustrative SQLAlchemy predicates, applied inside the write transaction.
authority = and_(
    jobs.c.id == claim.job_id,
    jobs.c.owner == claim.owner,
    jobs.c.claim_generation == claim.generation,
    jobs.c.launch_number == claim.launch_number,
    jobs.c.lease_until > db_now,
    jobs.c.state.in_(("running", "awaiting_external")),
)
may_replace = and_(
    authority,
    jobs.c.cancel_requested_at.is_(None),
    or_(jobs.c.deadline_at.is_(None), jobs.c.deadline_at > db_now),
    jobs.c.launch_number < jobs.c.max_launches,
)
# The caller also holds a ConfirmedStopped verdict for this exact launch,
# and the row's stored policy allows restart. A zero-row update is stale.
update(jobs).where(may_replace).values(
    launch_number=jobs.c.launch_number + 1,
    dispatch_intent_at=db_now,
    remote_operation_id=None,
    state_revision=jobs.c.state_revision + 1,
)
```

For replacement, return the new row before leaving the write transaction and use its launch number when writing the next handle. Additional reset and event fields belong in the same transaction. If service loss occurs after this update and before dispatch, recovery treats the new launch as possibly sent. Completion, progress and cancellation from the old launch lose authority even if the same worker still holds the lease generation.

Use capped launch counts and capped reconnect backoff. Deadline handling applies even while deferred. A timeout while a previously dispatched effect may still be live must go through existing uncertain or cancellation-confirmation semantics. For jobs that never crossed the intent boundary, timeout can produce a definite failure. Ensure recovery scheduling does not refresh TTL-based time budgets as if the job were a newly accepted call.

The push-pending `ToolPending` path keeps its existing completion API. First delivery of the continuation is bound to the accepted operation, and duplicate delivery retains its existing digest semantics. Keep generic automatic replacement out of `pending` rows for this implementation. If a replacement policy is later added for those rows, issuance and validation of a new launch-bound completion capability is a required protocol change.

### Parent run behavior while recovering

- For blocking adapter-backed calls that already crossed dispatch intent, a parent that resumes first must park while the job is active or deferred. Keep the tool call open. Ensure the eventual settlement produces a wakeup or a runnable parent through the same durable transaction. Reuse the current background wait reason and wake channel where they already carry this meaning. If a separate blocking-job wait reason is required, add it to the wake classifier, status projections, and lifecycle tests. Preserve call order and give the model the original tool reply only after settlement.
- A regenerated model turn must never recreate an already committed tool call, and recovery must never generate a second background envelope. If a job model message exists, final delivery uses the existing result retrieval rules. Detached results continue through normal wake requests or manual delivery when configured.
- Route `idempotent_executors` policy through the common engine. Remove the independent `uncertain -> reopen_job` behavior after porting its call sites and tests. Avoid resetting deadlines or transcript state as a side effect of recovery. Preserve the documented meaning of its trusted same-key guarantee if retained as an input, and only use retransmission when that guarantee covers the exact dispatch identity.
- Audit cancellation of a parked parent, deletion, sweeping and archiving. Operational records needed to recover or deliver a result must stay available. A suspended run stays suspended when its result arrives. A cancelled run never resumes because a result arrives late.
- Audit `ExecutionSupervisor.close()`, heartbeat lease loss and worker task cancellation. Abandon an observation lease on recoverable external work without discarding its handle or writing a terminal result solely because the observer shut down. Explicit user cancellation still uses the existing cancellation path. Preserve the conservative shutdown outcome for unrecoverable in-process work.

## Reference child-agent adapter and host store

Implement a runnable example backed by a durable host store. The SDK core stays backend-neutral. The reference adapter uses `deduplicated_launch` and retains the same child run when reconnecting. An intentionally new review is a new logical invocation.

Use a host table keyed by `(owner_id, parent_execution_key)`, with a unique child conversation reference. Store parent conversation/run IDs, child owner and pinned execution identity, child conversation ID, child request ID, child run ID nullable until known, and a trusted request fingerprint. Keep cancellation intent and terminal delivery state durable. Use an index on each child run ID for lookup and a due-work index for outstanding host intents. Keep the link and idempotency reservation through the parent recovery and result delivery window. Check existing application account isolation before exposing graph queries.

### Binding algorithm

1. Before invoking the child SDK, commit a get-or-create reservation in the host store. Generate the child conversation ID and enqueue request ID once in that transaction. A duplicate reservation returns the original IDs and verifies the request fingerprint and pinned identity. The fingerprint covers canonical input, operation definition, parent identity, and child route. A mismatch fails closed.
2. On the designated authenticated child SDK route, create the conversation idempotently and enqueue the prompt using the reserved request ID. If the environment cannot accept the request yet, retain the reservation and retry acceptance when it becomes reachable. Validate that any existing conversation has the reserved owner and identity. Use the owner scope and store only credential references or delegation configuration outside the conversation. Do not run the child inline while the parent holds a lease.
3. Store the returned child run ID using compare-and-set that permits filling an empty value or seeing the same value. A crash between enqueue and the host update is recovered by repeating the same enqueue or reading its request receipt. A different run ID for that request is a contract violation. The reservation is the durable remote operation handle even while enqueue is pending. The host can reconcile reservations without relying on a live parent polling task.
4. `recover()` looks up the reservation by execution key. `status()` reads the exact reserved child run and returns an in-progress observation while acceptance is outstanding or the child is parked, suspended, offline, or otherwise recoverable. Preserve host attention information if the child is blocked on authorization or uncertainty. Map terminal child results deterministically to the saved tool result using the existing adapter result contract. A completed child stays recoverable for polling until the parent has a durable result. The reference adapter uses pull-based delivery. Push completion remains available for tools registered through `ToolPending`.
5. For the reference implementation, a parent cancellation propagates through its owned blocking and background children when the SDK's existing dependent-cancellation rules request it. Detached children continue according to the existing detached ownership policy. Host cancellation persists an intent for the exact child run, then uses scoped child control in its environment. Guard cancellation by run ID under the child lease or existing control transaction. An offline or cancellation-pending child is still pending. Only a persisted terminal child cancellation can confirm termination to the parent adapter. Preserve existing handling if a child finishes before cancellation takes effect.

### Nested scheduling

Every child is an ordinary independently discoverable run and every tool is an ordinary independently discoverable job. A root-resume UI may enumerate outstanding descendants through the host links for visibility or prioritization. It does not need to recurse synchronously inside `resume()`. Use bounded paginated traversal with a visited set. Keep a configured invocation-depth and fan-out budget for the host adapter. Validate the parent link and depth before enqueue, keep a one-owner link, and disallow attaching an existing ancestor as a new child. A fresh child per invocation makes dependency edges acyclic by construction. Do not hold a parent lease, worker slot, or host database transaction while waiting for child execution or traversing its descendants.

Separate polling for an outstanding job from admission of a live execution. A parked parent with an outstanding adapter must release model capacity, and a parked child waiting on its own tool must still have capacity to resume. Give the reference adapter an explicit passive observation mode. Its start creates or retrieves the short-lived reservation, saves the handle, and hands back an operational `awaiting_external` job without a live observer lease. Store the next poll in `recovery_due_at`. An exact recovery item claims one bounded probe and status check. An in-progress observation updates the due time and releases that claim. A terminal observation settles. A cancellation intent becomes due promptly and follows the same short-claim pattern while the child processes it. Distinguish this state from push-pending continuations by using the registered adapter observation policy and the job state. Account for passive jobs in retained and per-tenant outstanding-work limits, while active execution limits count only live execution and bounded status probes. Audit `running_job_counts`, dispatch admission, and background-wait predicates accordingly. Include a depth-three test with a single worker slot.

## Migration

Follow `AGENTS.md` before making schema edits. Revision 32 is the baseline observed while writing this plan. Use the current head if it has advanced by implementation time.

1. Freeze the previous head using `scripts/freeze_schema_fixture.py` against a checkout of that revision. Use `--sdk-root`, `--sqlite-out tests/fixtures/schema32.sqlite.sql`, and the matching SQLite archive directory. Populate an empty PostgreSQL fixture database with `--postgres-url`, capture it with the same dump procedure as existing fixtures, and write the matching PostgreSQL archive directory. See the script and current test fixture conventions for exact command requirements.
2. Bump `src/perennial_agent/migrations/__init__.py::HEAD` once and add one `UPGRADES` step from the old head. Update canonical metadata in `schema.py`. Preserve SQL rows, run IDs, waiting tool calls, authorizations, transcript pointers, durable wake revisions, outbox entries and archive reachability.
3. Backfill the dispatch journal conservatively. An unstarted queued job with no recorded attempts gets launch zero and no dispatch intent. A previously started job, an accepted pending continuation, or any job whose history permits a prior dispatch must retain a nonzero launch and a marker for possible prior dispatch. Use existing durable timestamps where available. Unknown old replay contracts default to conservative manual recovery. Never assign a new backend launch identity to an old accepted job and submit it as if it were new. Preserve known remote handles for attachment. Existing terminal rows remain terminal and keep their results.
4. Regenerate `tests/contracts/schema_head.json` using the repository's schema-head workflow and include the frozen predecessor in `tests/test_schema_upgrades.py` coverage. Verify populated baseline upgrade on SQLite and PostgreSQL, exact schema parity with a fresh store, and refusal without modification outside the supported revision interval. The host example's separate store has its own initialization and stays out of the SDK schema revision.

## Implementation order

1. Add exact public run targeting and verify all paths that start a turn. Refactor scheduler execution into per-item primitives, add host mode and scoped discovery, and prove SDK mode uses the same claim and wake rules.
2. Freeze the predecessor before schema edits. Add the dispatch journal, recovery protocol and transactional state transitions. Route existing reconnect and idempotent execution paths through them. Reuse settlement and cancellation rules.
3. Make blocking recovery park and wake correctly. Verify background and detached delivery, deadlines, cancellation, shutdown, archive retention, and wakeup generation races.
4. Build the durable reference child adapter and a host-managed worker example. Demonstrate main → review → tests, offline child environment followed by recovery, and restart of a positively stopped isolated test attempt.
5. Document public API, adapter policy, deployment configuration and the differing behavior of blocking, background and detached calls. Run the focused tests and the complete suite. Keep unrelated refactors out of this change.

## Required verification

Use deterministic barriers at transaction and backend boundaries so tests can stop a worker between operations. Use separate SDK instances on the same database for contention, and exercise SQLite and PostgreSQL where behavior depends on locking or migration.

| Scenario | Required invariant |
| --- | --- |
| Crash after registration, after claim, and before dispatch intent | A worker can launch the same logical job. A proven unstarted operation produces only one backend launch. |
| Crash after intent but before handle write, including after backend acceptance | Recovery by launch identity or deduplicated send reaches the same backend operation. An opaque backend enters uncertainty. |
| Crash after terminal backend completion but before settlement, and after settlement but before wake/notification delivery | Replay settles the saved result once logically. The parent can recover even if notifications were missed. |
| Two workers discover one job, or a probe outlives its lease | Only the active generation can update, restart, settle, release or acknowledge. The stale worker's backend result cannot overwrite the successor's result. |
| Worker process dies while a local subprocess is still alive | A lease expiry alone cannot trigger a replacement. Cancellation requires confirmation, and a missing environment yields deferral. |
| Remote service returns unavailable, ambiguous lookup, confirmed absent, and confirmed stopped | Each verdict takes its specified path. Capped retries and launch counts hold. Reconnects do not increase launch number or reset deadline. |
| Confirmed-stopped restart with a late old completion | New launch number is durable and monotonic. Old completion cannot win after replacement. Existing duplicate/conflict/authorization tests pass. |
| Host startup and maintenance with an offline environment | No implicit model call, detached wake run, restart, reattach, or bulk clearing of usage holds. Discovery still returns work. Outbox and allowed deadline maintenance continue. |
| Agent/partition filtering and competing workers | Pagination does not hide a routed item behind unrelated rows. Owner or profile mismatches cannot execute or disclose the operation. Multiple runs for one agent keep distinct identities. |
| A listed turn completes before dispatch and a new turn takes its slot | Exact-run resume never starts the newer turn. |
| Wake revised during a claim, stale ack/defer, and idle wake racing a new run | New intent survives. Old generation cannot clear a new claim. Detached delivery produces at most one logical wake request per result set. |
| Crash before child acceptance and after acceptance but before binding update | Reservation retries target the same conversation and request. The child prompt is queued once, and recovery discovers its exact run ID. |
| Main → review → tests with one worker slot, an offline branch, and multiple children | Blocking ancestors park, the scheduler can pick the leaf, and results unblock ancestors exactly once. Ready siblings progress independently. |
| Background and detached paths, including a completed parent turn | Parent keeps appropriate existing progress or completion behavior. A detached result reaches the configured recipient through normal wake or manual delivery. |
| Suspended parent, authorization wait, pending cancellation, and app restart | Recovery preserves host/user decisions. Cancelling while a child is offline leaves a durable intent. Cancellation and late completion preserve terminal run state. |
| Revision upgrade containing active external continuations and authorizations | Same execution IDs, completion authority and transcript anchors work after upgrade. No tool is inadvertently relaunched. |

Start with `tests/test_recovery.py`, `tests/test_run_control.py`, `tests/test_host_runs.py`, `tests/test_async_jobs.py`, `tests/test_background_pending.py`, `tests/test_async_hardening.py`, `tests/test_structure_hardening.py`, `tests/test_schema_upgrades.py` and `tests/integration/test_orchestration_live.py`. Add targeted regression tests for the new race boundaries, host-mode behavior and nested example. Use the project's configured test dependencies and PostgreSQL integration setup.
