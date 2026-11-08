# Resilience and implementation-quality audit

> Historical, revision-scoped record. Its findings were addressed or superseded by
> the current code and tests. See [docs/status.md](docs/status.md) for current status.

Date: 2026-11-08 (Asia/Riyadh).
Baseline: commit `74cbd7c` and the current working tree.

The pre-existing working tree deletes the earlier fix plans and implementation
reports. Those deletions were preserved. This audit only adds this report; it does
not change implementation, tests, configuration, or migrations.

## Assessment

The runtime has strong foundations: immutable transcript history, transactional
consumption acknowledgements, fencing tokens, explicit uncertain outcomes,
bounded context-recovery projections, and a durable event outbox. The previous
context fixes are present, including schema v7 summary refinement.

**Further hardening is needed before describing the structure as production-resilient.**
Nine actionable findings remain. Seven concern correctness or failure containment;
two concern resource ownership and storage-bound semantics. Most appear only under
failure interleavings, configuration changes, or cancellation behavior that the
normal test suite does not currently exercise. No SQL transcript corruption was
observed in these probes.

The main structural issue is policy drift between entry points: background
reconciliation validates execution identity, while foreground recovery does not;
shutdown uses bounded cancellation helpers, while execution deadlines and lease
cleanup still depend on cooperative cancellation. Centralizing these policies is
more valuable than splitting large files merely to reduce their line counts.

## Validation and evidence limits

- `py -3.12 -m pytest -q`: **310 passed, 9 skipped**, in 27.77 seconds.
  The skipped tests require real PostgreSQL/Qdrant endpoints. Those services were
  not started for this audit; earlier integration results are not presented as
  fresh verification.
- `py -3.12 -m ruff check src tests examples`: passed.
- `py -3.12 -m mypy src/continuum_agent`: passed, 20 source files.
- Controlled additional probes used temporary SQLite databases, fake model/index
  services, application-owned test adapters, and synthetic data markers. They
  completed and released their blocking events/resources.
- The clock probe changes the test store's clock function, not the computer clock.
  The heartbeat probe shortens the test supervisor lease to avoid waiting for the
  production minimum. These are controlled failure simulations, not claims of a
  live PostgreSQL outage or deployed clock drift.
- No production services, credentials, external inference, or network requests
  were used. This is a targeted code/lifecycle audit, not a production load test or
  a proof against every distributed interleaving.

## Findings index

| ID | Priority | Finding |
| --- | --- | --- |
| S01 | P1 | Foreground crash recovery can execute a different handler version than the journal records |
| S02 | P1 | Execution deadlines subtract the application clock from database-clock timestamps |
| S03 | P1 | Execution and lease-loss deadlines can become unbounded cancellation waits |
| S04 | P1 | Repeated heartbeat-write failure does not revoke local execution authority after lease expiry |
| S05 | P1 | Repeated cancellation loses accounting for a still-running native database operation |
| S06 | P1 | Remote operation identity is silently truncated before durable recovery |
| S07 | P1 | Exception strings leak transcript/SQL parameters into supposedly metadata-only logs/events |
| S08 | P2 | Archived operational rows escape the configured retained-job count bound |
| S09 | P2 | Closing one SDK implicitly closes an injected adapter shared with another SDK |

P1 means a correctness, recovery, confidentiality, or failure-containment issue to
resolve before claiming resilient production behavior. P2 means an operational or
API-contract gap. None of the proposed fixes should silently discard unread results
or claim that arbitrary external effects were forcibly stopped.

## S01 — Enforce execution identity on foreground recovery

Locations: `src/continuum_agent/sdk.py:1046–1070,1120–1161,1916–1937`;
`src/continuum_agent/execution.py:220–267`;
`src/continuum_agent/store.py:883–907`.

`_recovery_target()` correctly compares the current backend and handler version
with the durable job before background adoption. The ordinary foreground recovery
path bypasses that check. For a queued, never-started foreground job, pending-tool
recovery falls through into normal dispatch. `register_execution()` returns the
existing row without validating the supplied target identity. Dispatch then claims
that row and invokes the current handler.

Controlled reproduction:

1. Prepare a foreground tool execution, mark its journal entry running, and register
   a queued job with backend `tool` and handler version `1`.
2. Resume using a registry whose otherwise-compatible tool is version `2`.
3. The version-2 handler executes. The job completes while retaining
   `handler_version="1"`.

Observed output: `called=["v2"], stored_version="1", state="completed"`.
This can run different business logic from the one authorized by the original
execution and makes the audit trail inaccurate.

Suggested fix: define one immutable execution identity and one validation path used
before claiming or invoking work through every route. Compare backend, handler
version, tool/skill identity, and relevant argument-contract identity. A mismatch
must leave the job unstarted and expose a specific recovery/configuration reason.
Do not silently relabel the old row to the new version or replay it automatically.

Acceptance: crash between registration and dispatch, then resume with a changed
tool version, adapter name, or skill version. No replacement handler runs. Unchanged
identity resumes exactly once. Exercise both foreground and background entry points.

## S02 — Use one authoritative clock for execution deadlines

Locations: `src/continuum_agent/store.py:954–973`;
`src/continuum_agent/execution.py:342–361,661–668`.

Claiming sets `deadline_at` from the database clock. `_supervise()` converts it into
a duration by subtracting `time.time()` on the SDK host. Both values are epoch
timestamps, but they come from different machines/clocks. Clock drift therefore
extends or prematurely expires the execution budget. Timezone settings are not the
issue; independent wall-clock readings are.

Controlled reproduction: shift the test store clock forward one hour, configure a
0.06-second execution timeout, and run a handler taking 0.16 seconds. It completes
normally because the computed remaining duration is approximately one hour.
Without the skew, that handler exceeds its budget. The same assumption affects
elapsed-time reporting.

Suggested fix: compute remaining time as `deadline_at - database_now` in the same
database operation and enforce that duration with the local monotonic clock. For
newly dispatched work, a monotonic budget can originate from the authorized duration;
for reconnect/recovery, preserve the original deadline and obtain its remainder from
the database. Do not give recovered work a fresh full timeout.

Acceptance: positive and negative clock offsets do not change the allowed duration;
an application wall-clock jump during execution does not change the monotonic
deadline; remote reconnection preserves the remaining original budget.

## S03 — Bound cancellation drainage at execution and lease boundaries

Locations: `src/continuum_agent/execution.py:359–380`;
`src/continuum_agent/leases.py:45–60`;
related pattern in `src/continuum_agent/events.py:31–35`.

Execution deadlines rely on `asyncio.timeout()`. If application code catches and
suppresses the delivered cancellation, `_invoke()` continues and the timeout does
not establish a hard bound on the SDK's wait or the job's unresolved state.

Controlled execution reproduction: a handler catches `CancelledError` and waits on
a separate test event. After the configured deadline has passed and cancellation
has been observed, the durable job is still `running`. Only releasing the event
allows supervision to finish. The probe does not claim Python can forcibly terminate
the handler; it shows that the SDK cannot currently bound its own wait/state transition.

`run_leased()` has another unbounded wait: on renewal failure it cancels work and
awaits `gather(work)` before raising `LeaseLost`, then drains work again in `finally`.
A cancellation-resistant operation prevents the caller from receiving the ownership
failure. A controlled fake-store probe rejects renewal after 0.01 seconds; the caller
remains pending until the test releases the cancelled operation.

Suggested fix: use an explicit bounded wait/drain policy at these boundaries,
consistent with the existing `async_utils.bounded()` approach. On deadline or lease
loss, stop accepting local results, request cooperative/backend cancellation, retain
and observe unfinished tasks, and return an uncertain/ownership-lost outcome within
a documented bound. Fence all late SQL writes. Do not confuse detaching a task with
confirming external termination.

Observer callbacks need the same explicit contract: a best-effort callback should
not indefinitely hold a completed operation's caller merely by suppressing its
timeout cancellation. This related callback path was source-reviewed, not separately
reproduced in this audit.

Acceptance: cancellation-resistant handler, model, adapter status call, and observer
cannot indefinitely hold the SDK wait. Late outcomes cannot overwrite a successor.
Lease loss is reported promptly while unfinished effects remain honestly uncertain.

## S04 — Stop local work when heartbeat failures outlive ownership

Location: `src/continuum_agent/execution.py:411–443`.

When `job_heartbeat()` returns false, the supervisor requests cooperative cancellation.
When it raises, the loop logs and continues without tracking the last successful
renewal or requesting cancellation after the lease must have expired. During repeated
heartbeat-write failures, work can therefore continue without even a cancellation
signal while another process is entitled to reconcile the job.

Controlled reproduction: shorten the test lease to 0.06 seconds and make heartbeat
writes fail while other test-store operations remain usable. After 0.15 seconds,
the persisted lease is expired, local work is still running, and the controller's
`cancel_requested` flag remains false. Production's minimum lease is longer; the
same control-flow gap exists after that longer interval.

SQL settlement fencing still prevents an expired owner from overwriting a successor.
That protection is valuable, but it does not stop a local handler from taking more
external actions while unaware that its authority has expired.

Suggested fix: track renewal authority using a monotonic deadline derived from the
last successful renewal and its granted duration. If renewal cannot be confirmed
before that bound, revoke local authority, request cancellation/termination, and
apply bounded cleanup. If the database is unavailable, record the unresolved outcome
when possible or allow fenced reconciliation after recovery. Never resurrect an
expired claim from an old worker.

Acceptance: repeated exceptions, delayed renewal responses, and explicit renewal
rejection all stop local authority by the same deadline. A successor can reconcile
without the old owner continuing as an apparently healthy worker.

## S05 — Tie database accounting to native completion, not waiter cancellation

Location: `src/continuum_agent/store.py:83–102`.

`Store.call()` initially shields its `to_thread()` task. After the first cancellation,
it directly awaits that task to retain the semaphore slot until native work finishes.
A second cancellation cancels the task wrapper, even though Python cannot stop the
already-running thread. Its done callback removes it from `_inflight`, and the outer
semaphore is released while the native database operation is still running.

Controlled reproduction with `workers=1` and a blocked database callable:

```text
thread_still_running = true
tracked_native_tasks = 0
available_slots = 1
```

The connection pool still limits checked-out connections; this is not evidence of
an extra successful connection beyond that pool limit. However, SDK accounting no
longer bounds or tracks native operations. More default-executor threads can be
launched only to block on the pool, and shutdown cannot see the original operation
through `_inflight`.

Suggested fix: make native completion own semaphore release and inflight removal,
independently of how often the awaiting task is cancelled. Keep the native task
shielded throughout cancellation handling, or use a retained completion callback
with exactly-once slot release. Add connection, statement, and lock-wait deadlines
appropriate to each engine; bounded Python waits alone cannot terminate a hung
database thread. Consider a dedicated database executor to isolate starvation from
other SDK thread work.

Acceptance: repeated cancellation never frees a native slot early or loses the
completion reference. Subsequent calls remain bounded, shutdown reports pending
native work accurately, and completion errors are consumed exactly once.

## S06 — Preserve remote operation IDs exactly

Locations: `src/continuum_agent/store.py:1000–1009`;
`src/continuum_agent/schema.py:202`;
`src/continuum_agent/execution.py:501–507,745–749`.

`set_remote_operation()` silently slices the opaque backend ID to 256 characters,
matching its SQL column. The original `RemoteOperation` continues to work in memory,
but reconnection later receives only the truncated persisted value.

Controlled reproduction: a 310-character operation ID is persisted as 256 characters.
The retrieved identity differs from the backend-issued ID. No error identifies the
loss. After process loss, reconnecting can address a nonexistent or different
operation, and the full handle is no longer present in this field.

Suggested fix: define and validate the adapter handle contract explicitly. Prefer a
bounded, lossless durable representation large enough for supported backend IDs,
with an appropriate schema migration, or a durable reference to the full handle.
Do not silently normalize/slice opaque identity. If an unsupported handle is returned
after the backend has already started, preserve reconciliation information and report
uncertainty rather than pretending no action occurred or starting it again.

Acceptance: long and Unicode backend handles round-trip exactly across restart and
reconnect; unsupported values produce an explicit recoverable contract failure;
reconnection never invokes `start()` a second time to replace a lost handle.

## S07 — Keep exception payloads out of metadata logs and events

Locations: `src/continuum_agent/sdk.py:1635–1681`;
`src/continuum_agent/execution.py:596–607`;
`src/continuum_agent/events.py:25–29`;
`src/continuum_agent/json_logging.py:8–23`.

Scheduler/resume logging includes `str(exc)` inside `agent_event.error`. A SQLAlchemy
exception can include SQL parameters, including transcript or tool-result content.
Truncating that string to 200/300 characters does not sanitize it. `_emit_failure()`
also writes an arbitrary application exception string into the durable event journal,
which `EventBus.notify()` logs.

Controlled reproduction: inject a `StatementError` for an insert whose parameter is
the synthetic marker `PRIVATE_TRANSCRIPT_MARKER`, then run `_guarded_work()`. The
captured log's metadata contains that marker. No real private content was used.

This contradicts the metadata-only logging contract and the operations documentation
that prompts, reasoning, commands, and tool output are excluded. It also creates an
unintended second retention surface when exception text enters durable events.

Suggested fix: serialize only an allowlist of error metadata: error class, stable
SDK error code, safe SQLSTATE/status where available, operation name, and correlation
IDs. Keep arbitrary exception strings and SQL parameters out of standard logs/events.
If hosts need detailed diagnostics, expose a separately authorized diagnostic hook
with an explicit sensitive-data contract. Do not rely on regex redaction of every
possible credential/prompt format.

Acceptance: synthetic SQL parameters, adapter exception text, prompt fragments, and
credential markers never appear in default JSON logs or durable metadata events;
operators still receive enough safe information to correlate and investigate failures.

## S08 — Clarify and enforce the retained-row storage bound

Locations: `src/continuum_agent/store.py:914–923,1859–1874`;
`src/continuum_agent/execution.py:185–203`;
`docs/operations.md:96–97`.

The byte quota correctly counts archived operational payloads until purge. The
retained-job count instead excludes every row with `archived_at` set, even though
those rows remain physically present during retention or publication delays.

Controlled reproduction: with a retained-job limit of one, archive an empty result
and reserve another execution. There are now two operational rows, while admission's
count reports one and the byte count is zero. Repeating empty/small-result workloads
can therefore grow archived operational metadata without the named count limit
bounding that physical inventory.

This is a quota-contract gap rather than evidence of a result being lost. A logical
unarchived-job limit can be useful, but it is different from a physical retained-row
limit and should be named/documented accordingly.

Suggested fix: either include archived, unpurged rows in the existing retained count,
or expose separate logical and physical quotas and metrics. Apply physical admission
reservations atomically, as the existing byte reservations already are. Do not delete
unread results or bypass retention/outbox obligations merely to free quota.

Acceptance: archiving zero-byte results cannot bypass a configured physical-row cap;
purge actually releases that quota; diagnostics distinguish active, archived, and
physically retained inventory.

## S09 — Make adapter ownership explicit

Locations: `src/continuum_agent/sdk.py:275–317`;
`src/continuum_agent/types.py:264–277`; `docs/api.md:12`.

Injected model/embedder/index clients remain caller-owned. Injected tool and skill
adapters are treated differently: `close()` calls any adapter `close()` method
unconditionally, deduplicating only within that SDK. The adapter protocol describes
an application-owned backend, and there is no explicit transfer-of-ownership flag.

Controlled reproduction: register the same host-created adapter in two active SDKs.
Closing the first SDK closes that adapter while the second SDK remains active. This
can invalidate another SDK's operations or terminate remote/local resources it uses.

Suggested fix: declare ownership in registration or construction. Default injected
adapters to caller-owned, consistent with other injected clients, unless the API
explicitly transfers ownership. If SDK-owned adapters are supported, document shared
use restrictions or use an explicit lifecycle manager. Keep job cancellation separate
from destroying an entire shared backend client.

Acceptance: closing one SDK does not close a caller-owned adapter still used elsewhere;
explicitly SDK-owned adapters close exactly once; registration through both tool and
skill paths respects the same ownership policy.

## Recommended fix sequence

1. Fix S01 and S06 first: prevent wrong-version dispatch and loss of remote identity.
2. Implement S02–S05 together as explicit deadline, ownership-expiry, and task/native
   completion policies. Reuse those policies across foreground, background, recovery,
   and shutdown paths; avoid independently patched versions of the same lifecycle rule.
3. Remove unsafe exception serialization (S07), then define ownership and physical
   quota semantics (S08–S09).
4. Add the failure probes as permanent regression tests. Include PostgreSQL coverage
   for identity/handle persistence and concurrent ownership transitions, separately
   from SQLite scheduling tests.

Prefer small typed execution-identity/claim/deadline values and shared validation
functions over broad architectural rewrites. A compact state-transition matrix
should cover every dispatch/recovery entry point, not only one background happy
path. Keep the existing context, transcript, outbox, and consumption guarantees while
hardening these boundaries.

The current passing suite establishes useful behavior, but it does not yet establish
these failure-containment guarantees. No implementation changes were made during this
audit.
