# Durable recovery and host-managed scheduling

A crashed, interrupted, or disconnected worker leaves durable facts behind: a run
checkpoint, a tool-call journal, a job record, and a wakeup revision. Recovery never
invents an outcome. It discovers exact work, claims it with a fencing generation, asks
the backend or host what happened, and applies the job's recorded policy.

## Deployment mode

`SDKConfig.execution_scheduling` is either `"sdk"` (default) or `"host"`.

- `"sdk"` keeps the standalone automatic scheduler: it consumes wakeups, recovers due
  tool jobs, resumes parked runs, and creates detached wake runs.
- `"host"` turns the SDK worker into an execution-capable worker that is driven by an
  external host scheduler. Periodic maintenance still runs (authorized external
  completion, deadlines, outbox publication, retention), and discovery still lists
  recovery work, but the worker never starts a run, reattaches or restarts a tool
  operation, creates a detached wake run, or bulk-clears usage holds on its own.

Configure every worker serving the same host-managed partition with `"host"`. Enabling
an SDK scheduler on an overlapping partition authorizes that worker to take the
corresponding work. In host mode `resume_unfinished()` and bulk usage-hold clearing
raise `ConfigurationError`; use the exact recovery-work contract instead.

## Public recovery API

`SystemScope` exposes the host contract:

```python
page = await sdk.as_system().list_recovery_work(
    agent_id=None, limit=50, after=None)
for item in page.items:
    receipt = await sdk.as_system().execute_recovery_work(item)
# page.next_cursor is an opaque keyset cursor; pass it as `after`.
```

`list_recovery_work` is an advisory, deterministically ordered snapshot across three
work kinds:

- `RunWork(conversation_id, run_id, reason, source, signal_seq)`: queued,
  interrupted, runner-lost, and pending-cancellation runs, plus pending signals on an
  idle conversation (`source="signal"`). `run_id` is the exact persisted run.
- `WakeWork(conversation_id, revision, eligible_run_id)`: due unhandled
  `conversation_work` revisions, including resumable pauses and idle detached delivery.
  A null `eligible_run_id` is meaningful for an idle wake and is never a wildcard for a
  different active run.
- `ToolWork(conversation_id, job_id, claim_generation, launch_number,
  state_revision)`: queued unstarted jobs and expired running or passively observed
  jobs whose recovery time is due. Live leases and push-pending continuations are
  excluded.

Pages are filtered by partition, agent ID and due time in the database before the page
limit. The cursor is scoped and opaque. A listed item is not authority: execution
re-reads current state and compares the listed identity before acting, returning a
`RecoveryReceipt` with `status` in `handled`, `stale`, `busy`, `deferred` or
`needs_attention` and a stable reason plus optional `retry_at`.

Exact run resumption is also available on the owner scope:

```python
result = await sdk.as_owner(owner_id).resume(
    conversation_id, expected_run_id=run_id)
```

With a newer active run, the recorded result of the requested run is returned; an
unknown run ID uses the scoped missing-run error. Neither case executes the newer run
or creates a turn. Conversation-only resume remains for interactive callers;
orchestrators use an exact target. A suspended, waiting-authorization, or unresolved
tool run follows existing control semantics.

## Wakeup claims

Wake work reuses `conversation_work`. A host worker claims the exact revision and
expected run target in one conditional transaction (`Store.claim_work_exact`). A
superseded revision or changed target returns `stale` so the next sweep discovers the
new row. Deferring releases only the caller's claim generation and never clears a
successor's live claim, and a newly committed revision clears old backoff. A claim is
renewed while a model call is in progress and acknowledged only after a durable
handoff, so a crash leaves the wake discoverable again.

## Tool recovery contract

`async_jobs` records a dispatch journal per logical tool execution:

- `launch_number`: zero before the first launch is reserved; one after the initial
  dispatch intent; incrementing once for each allowed replacement launch.
- `dispatch_intent_at`: committed before any external start call. A recorded intent
  with no saved handle means dispatch may have happened.
- `remote_operation_id`: the exact backend handle saved under owner, generation and
  launch checks.
- `recovery_policy`, `max_launches`, `observation_policy`: trusted registration
  declarations, persisted with the job and pinned for migrated jobs.

The stable execution key plus launch number is the backend launch identity
(`controller.launch_key`). `AsyncJobController.execution_key` stays stable across
launches. Every recovery mutation fences on owner/generation/launch/state revision and
the database clock.

### Recovery policies

| Policy | Automatic recovery |
| --- | --- |
| `manual` | Attach and settle when the backend proves the outcome. Ambiguous outcomes require host reconciliation (`uncertain`, `needs_attention`). |
| `deduplicated_launch` | May retransmit the same launch identity to a backend that guarantees get-or-create, with the same inputs and original deadline. |
| `restart_if_stopped` | May allocate a new launch only after `ConfirmedStopped` and when the registration explicitly permits replaying effects. |

Policies are declared on trusted tool/skill registration (`ToolSpec.recovery_policy`,
`max_launches`, `observation_policy`) or through `idempotent_executors` for the
built-in executors. Model arguments cannot opt into replay. The existing identity
fingerprint calculation is unchanged; the persisted policy is compared separately so
upgraded jobs keep their original contract.

Recoverable adapters implement:

```python
async def recover(self, attempt: ToolAttemptRef) -> RecoveryProbe: ...
```

where `RecoveryProbe` is `Attached(operation)`, `Finished(status)`,
`Unavailable(retry_after_seconds)`, `ConfirmedAbsent()`, `ConfirmedStopped()` or
`UnknownOutcome()`. Probes are read-only and bounded by
`AsyncToolConfig.recovery_probe_timeout_seconds`; timeout or lookup failure is
`UnknownOutcome`, never proof of absence or stop. An adapter may look up by handle or
by `(execution_key, launch_number)`. A handle-only `reconnect` adapter supports
attach-by-handle; an ambiguous reconnect is conservative.

Decision highlights:

- `Attached` reattaches the exact operation under the same launch and remaining
  deadline.
- `Finished` settles the recorded terminal status.
- `Unavailable` releases the claim, preserves handle and launch, and sets capped,
  jittered `recovery_due_at` (capped at any nearer deadline).
- `ConfirmedAbsent` allows the same launch to proceed only when the request cannot
  create a second operation; cancellation or deadline blocks it.
- `UnknownOutcome` requires reconciliation except for an explicitly deduplicated
  same-launch retransmission.
- `ConfirmedStopped` permits a replacement launch only for `restart_if_stopped`, before
  the launch cap, and without cancellation or an expired deadline.

### Passive observation

Adapters that launch another environment can declare `observation_policy="passive"`.
Their `start` commits the durable handle and returns an operational job in
`awaiting_external` state without holding a live observer lease. The next poll time is
stored in `recovery_due_at`; an exact `ToolWork` item claims one bounded probe and
status check. In-progress observations update the due time and release the claim;
terminal observations settle. A cancellation intent becomes due promptly and follows
the same short-claim pattern. Passive jobs count toward retained and per-tenant
outstanding-work limits, while active execution limits count only live execution and
bounded status probes.

## Blocking, background and detached calls

- **Blocking (foreground):** the run waits for the tool result. If the parent resumes
  while an adapter-backed call has crossed dispatch intent and is still active or
  deferred, the parent parks with `reason="awaiting_background_jobs"`, keeps the tool
  call open, and releases its run lease. Settlement writes a wakeup in the same durable
  transaction; the model receives the original tool reply only after settlement.
- **Background:** the parent receives the existing job envelope and may continue until
  its normal background wait boundary. Completion uses the existing durable wakeup and
  result-retrieval paths.
- **Detached:** the result can arrive after the parent turn ends. It is delivered
  through the normal detached wake request (or manual delivery), at most one logical
  wake per result set, preserving suspended and cancelled parent decisions.

Shutdown or lease loss abandons an observation lease on recoverable external work
without discarding the handle or writing a terminal result; another worker recovers it.
Unrecoverable in-process work keeps the conservative uncertain outcome.

## Reference child-agent adapter

`examples/orchestration/child_agent_host.py` implements the host-owned mapping for a
tool that launches another agent, and `examples/orchestration/j_child_agent_adapter.py`
runs the offline-recovery and main -> review -> tests demonstrations.

- `HostStore` is a separate SQLite database (not part of the SDK schema revision)
  keyed by `(owner_id, parent_execution_key)`, with a unique child conversation,
  nullable child run ID, trusted request fingerprint, pinned identities, depth,
  cancellation intent and terminal delivery state.
- A get-or-create reservation is committed before invoking the child route, generating
  the child conversation ID and enqueue request ID once. Duplicate reservations verify
  fingerprint and pinned identity and fail closed on mismatch.
- `SDKChildRoute.accept` creates the child conversation idempotently and enqueues the
  prompt with the reserved request ID. A crash between enqueue and binding is recovered
  by repeating the same enqueue or reading the request receipt and compare-and-set
  binding the same child run ID; a different run ID is a contract violation.
- Children are fresh conversations per invocation, depth and fan-out budgets are
  validated before enqueue, and `recover()` looks up the reservation by execution key.
  A completed child remains pollable for the parent until durably delivered.
- The adapter uses `deduplicated_launch` and passive observation. Cancellation persists
  an intent for the exact child run, propagates through scoped child control, and only a
  persisted terminal child cancellation confirms termination; a child that finishes
  first keeps its real result. Depth-three nested scheduling works with one worker slot
  because parked ancestors release execution capacity.

## Upgrade notes

Schema revision 33 adds the dispatch journal fields and recovery policies. The upgrade
step backfills conservatively: a job that was ever started or whose history permits a
prior dispatch gets launch 1 with a dispatch-intent marker (using existing durable
timestamps where available); an untouched queued job keeps launch 0 and no intent.
Unknown old replay contracts default to `manual`, `max_launches=1`, and active
observation. Existing terminal results, transcript anchors, waiting tool calls, and
authorizations are preserved.
