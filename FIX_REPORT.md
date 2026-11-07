# Implementation of the second audit fixes

Date: 2026-11-07. Scope: R01?R21 in `plan_fix2.md`, implemented on top of the
existing uncommitted work. The two audit files remain historical snapshots.

## Changes and verification

| Finding | Implemented correction | Main verification |
| --- | --- | --- |
| R01 | Complete immutable result archives and permanent execution-journal lookup anchors; purge requires the current archive and consumption revision. | Exact unique tail survives archive/purge; scoped historical lookup. |
| R02 | Durable model-request coverage; response, consumption acknowledgement, and dependency discharge commit together. | Provider failure does not acknowledge; injected transaction failure rolls back response and acknowledgement. |
| R03 | Coverage derives from final rendered spans, including JSON escaping and truncation; automatic batches respect actual token and character budgets. | Rendered-prefix coverage regressions and existing pagination/compaction tests. |
| R04 | Required unread outcomes block completion in every delivery mode; bounded reminders then an explicit pause. | Manual/notification finalization tests and resume regressions. |
| R05 | Initialized uncertain fallback, unconditional waiter/heartbeat cleanup, and authoritative persisted settlement outcomes. | Injected settlement failure releases waiter without orphan heartbeat. |
| R06 | Serialized status/cancellation and authoritative backend outcomes; reference adapter caches terminal outcomes. | Real subprocess cancellation and repeat terminal status tests. |
| R07 | Bounded shutdown stages, retained cancellation tasks, synchronous abandonment, and safe store disposal. | Hung cancellation and shutdown deadline tests; Python 3.13 resource checks. |
| R08 | PostgreSQL row locks plus owner/generation/state/lease predicates on transitions and scheduling claims. | Real PostgreSQL overlapping claims, concurrent terminal writes, and expired-owner tests. |
| R09 | Recovery excludes live registrations and verifies registry/backend/version; remote reconnection uses the persisted operation. | Missing-target, active-registration, and reconnect-without-restart tests. |
| R10 | Aggregate retention pagination uses HAVING and stable ordering. | Multipage retention regression. |
| R11 | Atomic admission reservations and enforced per-result limits with explicit oversized-result failure. Retained bytes include archived operational rows until purge. | Forced concurrent admission, oversized result tests, and lab byte accounting. |
| R12 | Post-dispatch exception classes cannot establish side-effect certainty. | Handler performs an effect then raises ValueError; outcome remains uncertain. |
| R13 | Explicit zero-length coverage represents consumption of empty results. | Empty result retrieval and cleanup. |
| R14 | Resumption checks expected run under its lease; revision-fenced deferral cannot delay newer work; stale completed-run wakeups retire. | Old-claim/new-revision, expected-run, and completed-run wakeup tests. |
| R15 | Unregistered skill callback fallback is foreground-only. | Existing registration/capability regressions. |
| R16 | Fenced outbox publishing creates one durable logical event with stable ID and original run attribution; independent publisher cadence. | Duplicate-publish/event correlation tests. |
| R17 | Scoped queries precede limits; status inventories queued/running conversations; dry-run shares real eligibility selection. | CLI inventory/retention regressions and lab checks. |
| R18 | Completion-won cancellation preserves the actual terminal outcome and does not permanently block cleanup. | Completion-won cancellation/archive regression. |
| R19 | Raw JSON Schema registration, reserved serialized-alias checks, finite numeric validation, async callable support, explicit backend versions, optional cancellation/reconnection protocols. | Schema/callable/alias/infinity tests; installed-wheel import smoke. |
| R20 | Progress persistence is coalesced to at most 10 Hz during execution; latest pending progress flushes before settlement. | Burst progress regression verifies the final update. |
| R21 | Added targeted lifecycle and controlled PostgreSQL race/migration tests; CI now runs lint/type checks; container enforces coverage. Lab verifier checks permanent archive identity/digest after purge. | Full suite, lab checks, Ruff, mypy, and wheel smoke described below. |

Primary new tests: `tests/test_fix2_regressions.py` and
`tests/integration/test_async_atomic.py`. Existing lifecycle, delivery, recovery,
compaction, and distribution tests were updated to enforce the revised contracts.

## Validation

- Full Docker suite with PostgreSQL and Qdrant: **265 passed**, **85.40% coverage**,
  meeting the configured 85% threshold (Python 3.13).
- `py -3.12 -m ruff check src tests examples`: passed.
- `py -3.12 -m mypy src/continuum_agent`: passed, 19 source files.
- Local store lab: **45 checks passed**.
- Installed wheel smoke: imported schema v4 and optional execution protocols from
  `site-packages` using isolated Python, with networking disabled.
- `git diff --check`: passed (Windows line-ending notices are informational).

The isolated test project uses temporary PostgreSQL/Qdrant services; no production
migration, deployment, external model inference, or production database access was
performed. A complete live-model lab scenario was not run. Passing tests establish
the exercised cases; they are not a proof against every possible distributed race.

## Upgrade and operational contract

1. Back up the database and stop all older SDK workers. Do not mix schema-v3 workers
   with schema-v4 workers.
2. Using the application's configured database environment, run
   `python -m continuum_agent.manage migrate`.
3. Restart matching v4 workers with their tool/skill registry, backend names, and
   versions registered. Review `jobs status` and `jobs reconcile` before normal load.
4. v3 terminal retrieval/archive flags are conservatively revoked so unsafe legacy
   acknowledgements cannot authorize purge. Re-read/reconcile those results and let
   the run lease owner create complete archives. Previously deleted data cannot be
   reconstructed by this migration.

`foreground` remains the default invocation mode. The editable foreground handoff
threshold defaults to 30 seconds; `background` immediately returns a durable handle.
Cancellation is a request until the backend confirms its outcome. Arbitrary Python
threads or external effects cannot be forcibly guaranteed stopped. Shutdown allows
the configured grace plus up to 250 ms for bookkeeping; unavailable storage can
require lease-expiry reconciliation on restart. Oversized tool results must use an
application-managed durable artifact contract instead of embedding unbounded data.

Observer callbacks are best effort; the durable event stream with its logical event
identity is the replay surface. Purge removes operational rows while retaining the
full result and journal anchor; transcript/history retention remains a separate
application policy.

No commit was created. Existing user changes were preserved.
