# Remaining SDK/app work after implementation recheck — 2026-11-16

Status: **combined acceptance blocked; implement only the remaining work below**.
The previous implemented plan is archived in
`docs/audits/2026-11-16-implemented-plan-before-recheck.md`.
Current AGENTS.md overrides its old predecessors: preserve durable data and use ordered,
tested migrations; unsupported/incomplete schemas must be rejected without mutation.

Read `docs/audits/2026-11-16-remediation-recheck.md` and its adjacent probe/evidence files.
The focused suites pass (26 SDK/app, 49 observer, 11 auth/joint), but independent probes
demonstrate R1–R11. No existing implementation changes should be discarded. This pass
produced plans/evidence, not fixes. No live model calls are necessary for regression.

## Ownership and parallel sequence

- SDK agent: SDK flush boundary, **all local_testing changes**, SDK release artifact.
- Observer agent: default bound-policy enforcement, publication contract invariants,
  per-destination diagnostics and observer release integration. See its PLAN.md.
- Authorization: current runtime conformance accepted; only release dependency alignment
  and joined acceptance remain. Do not add a simulated wire field or new protocol.

SDK/app state, credential and history packets can proceed in parallel with observer
fixes. Join authoritative assurance after the observer fixes; final artifact acceptance
comes after code joins. Coordinate shared package metadata instead of editing peer source.

## 1. Remove the duplicate assurance engine and join the actual observer service (R1)

Current local_testing.assurance implements a second AssuranceRequirements, policy key
and flat row format incompatible with `continuum_observer.capture.assurance`. Probe:
app says complete, real policy lookup returns None, comparison says not_declared, and
corrupt capture bytes still allow pending review. This is the principal acceptance blocker.

Required implementation:

1. Import observer's actual AssuranceRequirements and AssuranceService. Remove the app's
   duplicate bind/assess/models and direct writes to its assurance tables. The app keeps
   only trusted adapters and local presentation; no legacy detection/import fallback.
2. Bind the real service policy before scheduling using its public bind API. Construct
   ExperimentService with the real assurance service before start/compare. The helper's
   default non-assurance service is insufficient for this strict app.
3. Implement the observer's GenerationAttemptSource adapter against retained actual SDK
   attempt evidence. Enumerate physical generation IDs including failed/non-invoked
   attempts and summaries where present; do not derive expectation from captures or a
   fixed calls-per-trial formula. If enumeration cannot be proven, return incomplete/
   unknown. Persist trusted receipt/inventory evidence and implementation revisions.
4. Implement PublicationEvidenceProvider using public SDK flush/status receipts plus
   actual ingested event identities/frontiers. Prove each selected conversation/run
   independently: per-conversation integers and opaque global feed cursors are not
   interchangeable. An aggregate must not let surplus events in one conversation hide
   missing events in another. Keep external export delivery independent.
5. Call real assess/compare and consume their typed status, policy hash, assessment IDs
   and artifact refs. Quality scores remain available when strict assurance blocks review.
6. Review submission and dispatch must use the observer's canonical verified assessment
   and evidence path. A cached summary `status=complete` never authorizes promotion.
   The exact action includes policy, assessment, capture and relevant gap/publication
   refs. Required artifacts are verified again before a new effect.
7. Retain old app-format rows/artifacts as historical evidence. Do not overwrite them
   into the new format or retrospectively bind policy after old trials were scheduled.
   Display those runs as unproven for the new strict policy. Existing actions/decisions
   remain immutable and readable; new strict promotion may require an explicit new run/
   review rather than fabricating missing historical assurance.

Tests use real SDK scripted inference + real observer + real auth ASGI: happy path has
policy_declared and matching canonical hashes; missing capture blocks; corrupt one
capture after assessment and before review/dispatch and assert rejection/no effect;
wrong owner/environment/run or duplicate IDs fail; changed summary flag cannot bypass
the service; default compare omission fails closed under the bound policy. Test uneven
multi-conversation ingestion. No peer test imports or private SDK supervisor calls.

## 2. Fix durable workflow ownership, renewal and mutation fencing (R2)

`AppState._recover` currently clears even an unexpired operation owned by another live
instance. The probe starts A, opens B, then B successfully steals A's work. Every worker
also lacks lease renewal, and optional owner checks permit unfenced phase writes.

- Opening/initializing a second instance must not revoke live leases. Recover only an
  expired lease, or after verifiable owner-death proof with PID/boot identity or an
  appropriate OS lock. A random instance token alone is not death proof.
- Add a monotonically increasing operation generation/fence. Claim/renew/update/release
  must atomically check owner, fence and valid lease/expected revision. A stale worker
  cannot change phase, submission state or a derived summary after takeover.
- Renew legitimate long operations; expiry must not allow a second worker while the
  first is still legitimately working. A controllable clock or explicit lock lease
  interface makes this testable without waiting fifteen minutes.
- Eliminate unrestricted set_phase writes on actively owned work. Separate read-only
  adoption/inspection from authorized transitions and explicit recovery.
- Keep summary writes derived from committed authoritative state and fence them too.
  An in-memory asyncio lock remains a local optimization, not the authority.

Tests: two live AppState instances and two processes; unexpired A survives B startup;
renewal; actual death/expiry recovery; stale updates/releases after re-claim; concurrent
review retry; no repeated inference/effect. Use barriers/fake time, not sleeps.

## 3. Reject unsupported/partial app schemas without mutation (R3)

Probe schema_migrations version 999 was accepted and changed to versions [1,999] with
new app tables. initialize also uses script length as a checksum and changes WAL mode
before determining support. This concerns app-state.db, not SDK schema 22.

- Preflight existing stores read-only: ordered supported migration history, genuine
  definition/checksum identity, required tables/columns/indexes and complete schema.
- Unknown future versions, gaps, tampered definitions and partial schemas must fail
  before CREATE/ALTER, migration bookkeeping, persistent PRAGMA changes or recovery writes.
- Migrate known supported versions atomically with real checksums. Provide a deliberate
  verified upgrade for already-created v1 app stores containing the old length marker;
  do not discard them, silently recalculate historical checksums, or accept arbitrary
  structures just because they have a v1 row. Preserve submissions and operation history.
- Serialize initialization/migration across concurrent processes.

Test new store; recognized v1 preservation/upgrade; future 999; missing migration/table/
index; changed checksum; failed migration rollback; concurrent initialize. Compare
schema/rows and relevant persistent metadata before/after every rejected case.

## 4. Bound the entire public SDK flush and final consistent observation (R4)

The final publication_snapshot awaits outside `_flush_events`' timeout, and public
scope authorization happens earlier still. A 20 ms call stayed pending at a controlled
final-read barrier and later returned drained. Fix the **public** operation, not just
one loop inside it.

- Cover authorization, publication and final observation with one finite deadline.
  Cancellation must propagate and not run tools/models. Document bounded cleanup overhead.
- Do not perform an unbounded final status read after the deadline. If no confirmed
  snapshot exists, raise a documented observation timeout/unknown result; do not invent
  counts, return a falsely current drained status, or loop on delayed claims.
- Use bounded SQL aggregates instead of fetching every pending retry timestamp. Counts
  and event frontier must share an actual observation snapshot, including PostgreSQL READ
  COMMITTED semantics; one transaction around multiple SELECTs is not sufficient by itself.
  A single correctly scoped aggregate statement is a straightforward option.
- Keep owner/partition authorization and existing claim-generation fencing. Listener
  notification failure after durable commit is not a failed event commit; keep count/
  reason semantics honest and do not republish the logical event.
- Preserve read-only status and close() ownership/boundedness. Do not solve this with a
  fixed sleep or a private supervisor call in the app.

Tests: paused authorization; paused initial/final snapshot; paused publisher; batch cap;
delayed/leased row; cancellation; concurrent publisher between snapshot reads; PostgreSQL
cursor/backlog consistency; large backlog aggregation; no duplicate event after notification
failure. Return within deadline plus documented cleanup bound, not only after probe release.

## 5. Preserve authoritative terminal outcomes and exact bindings on retry (R5)

Probe: denied action + request_review retry becomes phase/state awaiting_review while
receipt.state remains denied. Fix both API and CLI reconciliation:

- Map pending, denied, cancelled, expired, approved-not-started, claimed, succeeded,
  failed and uncertain authoritative states explicitly. Add an approved-ready phase if
  needed; an approved action is not waiting for another human decision.
- A review retry never automatically dispatches, resets decisions, redoes inference or
  makes a fresh request ID. Existing effect receipts remain idempotent read-only outcomes.
- Bind the full canonical review package/action (including destination revision, evidence,
  evaluator, limitations and rollback/migration statements), not only selected fields.
  Verify a fetched receipt against the stored action binding before accepting it.
- Persist reconciled receipt/outcome and phase atomically/fenced. Preserve immutable
  human/self-test provenance. UI controls derive from those facts.

Test retry after every authoritative state, after lost response and after service restart;
same ID/digest, no additional model/effect, no pending UI on terminal denial, changed
package conflict and stable decided_by even when replay passes the opposite simulation flag.

## 6. Migrate recognized historical test identities without rewriting decisions (R6)

Opening a read-only backup of run-6d9ae0c019fc with current review_detail fails
principal_disabled: the new human/self-test identities are only registered for fresh DBs.

Add an explicit versioned **application test-profile provisioning migration** for known
prior local databases. Register the new scoped identities/group/grants through authorized
service APIs, once, after validating the expected owner/test target/profile. Preserve old
principals, action bytes, request IDs, reviewer IDs, decisions and old simulation ambiguity.
Never reset the store or automatically expand an arbitrary deployment's permissions.

Test from a true prior-profile database fixture/safe SQLite backup, not a summary-only
mock. Historical detail and evidence remain readable, terminal replay preserves effect
identity/count, and new test identities have no production access. Unknown profiles fail
with a clear supported-upgrade message and no mutation.

## 7. Route credential retirement to the originating store (R7)

Pool eviction currently revokes an A key via B's backend, swallows the failure and forgets
the still-active A key. Web shutdown calls the cleanup helper on the data parent, while
the helper expects a run directory containing authorization.db.

- Retain origin-qualified cleanup ownership, expiry and key ID. Resolve the matching
  backend/admin for retirement; never use the backend for the newest request by accident.
- Do not forget an entry before confirmed revocation or explicit pending-retirement
  tracking. Distinguish not-found, failed cleanup and expired/inert rather than swallowing
  every exception as already inert. Plaintext remains memory-only.
- Teardown visits all run stores containing this process's keys, without creating/migrating
  missing databases or revoking another process's keys. Expiry remains crash protection.
- Make active/cached/retiring/revoked counts honest and capacity behavior explicit.

Tests: >1 database with max_entries=1, eviction/rotation, backend outage, real lifespan
shutdown of multiple runs, and isolation from another process's credentials.

## 8. Release and joined acceptance (R11)

Current root SDK dist lacks scopes.py; observer's vendor SDK lacks flush_events;
observer dist lacks its assurance module. Editable passes are not a release gate.

After fixes, build clean SDK and coordinate observer's pin/vendor/provenance/locks.
Choose versions from actual publication history: never replace publicly published bytes
under the same identity. If SDK version changes, coordinate authorization's optional
SDK pin too. Keep the authoritative authorization contracts unchanged.

Install all products into a fresh non-editable environment, outside source cwd/PYTHONPATH
overrides. Verify import origins, SDK publication API, assurance policy/assessment,
migration resources, real review/evidence and duplicate dispatch. Run current focused
SDK/app tests plus all new probes as regressions, required SDK offline/contract/Ruff/mypy
checks, and disposable PostgreSQL gates for changed query/migration behavior.

Update README/RESULTS and the recheck disposition with actual evidence. Historical live
scores remain historical; no new live calls are needed while these offline blockers are
open. Done means the probes demonstrate corrected behavior and the clean installed-artifact
join passes. Do not reimplement already working F3/F5/F6/F9/model-client cleanup paths.
