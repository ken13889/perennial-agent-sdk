# Final implementation review

> Historical, revision-scoped record. It is not a current open-defect list.
> See [docs/status.md](docs/status.md) for what the current checkout verifies.

Date: 2026-11-08 (Asia/Riyadh).

Reviewed the supplied implementation report, the uncommitted changes on commit
`74cbd7c`, and the nine findings in `STRUCTURE_AUDIT.md`. Retained the user's
implementation and pre-existing report deletions. No commit, deployment, production
migration, or paid model request was performed.

## Revisions made

The implementation addresses the original nine findings. The final review found
additional gaps in their failure handling and corrected them:

- **Recoverable registry refusal:** foreground identity mismatch now raises the public
  `ExecutionIdentityError` and marks the run `needs_recovery`, preserving the pending
  tool journal. Never-started reconciliation refusals remain queued with a durable
  diagnostic instead of acquiring an invented uncertain outcome. Restoring the original
  registry permits the original execution to run once. Started mismatches still require
  reconciliation. Repeated identical refusals do not emit duplicate state changes.
- **Deadline snapshots:** database-clock remaining durations now carry a conservative
  process-monotonic deadline. Lock, commit, queue, and dispatch latency cannot restart
  the same duration. Already-expired work is refused before invoking the backend.
- **Bounded renewal authority:** run-lease renewals are bounded by remaining authority,
  including when a renewal never responds. Job renewal/control waits are similarly
  bounded. Renewal authority starts at request dispatch rather than receipt of a delayed
  response. Cancellation forwarding no longer blocks the heartbeat loop.
- **Bounded backend cancellation:** waiting for an adapter lock consumes the cancellation
  budget too. Deadline, shutdown, and ownership loss signal the controller and request
  backend cancellation. Duplicate stop requests share an outstanding cancellation task.
  A detached invocation cannot resume ordinary status polling after supervision ends.
- **Late remote identity:** a slow backend start may return its handle after timeout or
  ownership expiry. That handle can be appended as evidence to the same unresolved
  claim, without renewing ownership or changing its outcome. It cannot replace an
  existing handle, cross claim generations, or alter a host-resolved terminal result.
- **Native database accounting:** cancelled shutdown/drain waits shield the native
  operation wrappers, retaining capacity and completion accounting until the threads
  actually finish. A dedicated database executor prevents blocking tool callbacks from
  starving SQL work and lease renewal; context variables still propagate to database
  callbacks. Disposal runs independently of occupied DB workers and has a bounded wait.
- **Timeout provenance and authoritative replies:** wrapper wait expiry is distinguished
  from a handler's own `TimeoutError`. Every settlement branch uses the authoritative
  stored outcome, including when a completed outcome wins a timeout/cancellation race.
- **Safe error metadata:** arbitrary application exception codes are no longer reflected
  merely because they resemble a short identifier. SDK codes are allowlisted, SQLSTATE
  has its defined shape, and HTTP status values exclude booleans/out-of-range values.
- **Database timeout validation:** positive sub-millisecond statement limits are rejected
  instead of rounding down to PostgreSQL's disabled timeout value.

Documentation now describes ownership restrictions, recoverable refusal behavior,
dedicated database execution, and schema-v8 migration requirements.

## Verification

- Full Python 3.13 container suite: **357 passed**, including all **13 live
  PostgreSQL/Qdrant integration tests**, with **86.68% branch-inclusive coverage**
  (85% required). No integration tests were skipped in that run.
- Ruff passes the entire configured ruleset. Mypy passes all 20 source files.
- All four lab suites pass: **45 store**, **28 registration/contracts**,
  **54 progress guards**, and **12 write guards** (139 checks total).
- The installed-wheel smoke passes from `site-packages` with networking disabled
  and warnings treated as errors, including schema-v8 migration and native lifecycle.
- The real loopback HTTP overflow/retry test passes.
- `git diff --check` passes apart from informational Windows line-ending notices.

- Unit-only Python 3.13 CI coverage gate: **344 passed, 13 deselected**, with
  **86.21% coverage** (85% required), with external networking disabled.
- Full local Python 3.12 suite: **344 passed, 13 integration tests skipped** because
  service URLs were not supplied to that local process. Those same integration cases
  passed in the live container run above.

The final suite includes 15 new final-review unit regressions and two additional
live PostgreSQL cases. The isolated Compose services and their network were removed
when verification finished; unrelated containers and networks were left untouched.

The additional regressions are in `tests/test_final_revision.py` and
`tests/integration/test_async_atomic.py`. Existing structure tests now assert that
identity refusal preserves an unstarted job instead of consuming its journal or
fabricating uncertainty.

Live service checks use a dedicated Compose project, isolated PostgreSQL/Qdrant
services, and synthetic records. The v7-to-v8 migration test constructs an actual
legacy `VARCHAR(256)` column and missing identity field, preserves its job, migrates
twice, and verifies a long Unicode handle through another store connection. The
PostgreSQL timeout test runs `pg_sleep`, checks native query cancellation, then reuses
the connection successfully.

The HTTP recovery test uses a real loopback HTTP server and the SDK's real
`OpenAICompatible` client. Its deterministic endpoint rejects the first oversized
request and accepts a smaller retry. This tests the network/protocol/recovery path;
it is not a claim of testing an external LLM's reasoning quality.

## Upgrade and practical limits

The schema remains **v8**. Back up the intended database, stop older workers, and run:

```text
python -m continuum_agent.manage migrate
```

Restart matching workers and registrations afterward. No production migration was
run during this review. Pre-v8 rows only support the identity labels they originally
recorded; applications must version handlers/contracts deliberately.

Python cannot forcibly stop arbitrary application threads or external effects.
Cancellation is cooperative unless the backend confirms termination. After a deadline
or lost authority, unresolved effects remain uncertain and late work is fenced rather
than reported as successfully stopped. Native driver timeouts and SQL fencing remain
necessary even though SDK waits and executor accounting are bounded.

The original audit is a historical snapshot. This report describes the completed
revision and its exercised guarantees. Passing these checks is not a proof against
every distributed interleaving; no production load test or external LLM inference
was performed.
