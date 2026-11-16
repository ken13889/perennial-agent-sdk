# Continuum local integration — second-round test findings

Date: 2026-11-16 (second testing round)
Environment: Windows, Python 3.13, repository `.venv` (SDK) and `local_testing/.venv`
(combined SDK + observer + authorization editable installs).
Scope: the updated `local_testing` application (durable app state, authoritative
assurance, run-qualified reviews, evidence API, credential pool, phase contract), the
SDK suite, focused observer and authorization suites, and adversarial probes of
observation, assurance, authorization and recovery behavior.

No source code was edited. `FINDINGS.md` is the only file this round adds. Probes
monkeypatch methods only in their own process; retained runs were not modified except
through normal app use (one UI-approved offline run) and isolated copies under `%TEMP%`.

## Summary

| ID | Severity | Area | Finding |
|---|---|---|---|
| N1 | **High** | Credential lifecycle | Credential revocation/rotation is broken: `CredentialPool._retire` awaits an `@asynccontextmanager`, so every revoke raises `TypeError`, is swallowed, and is counted as a failure. No key is ever revoked, teardown reports `failed=N, revoked=0`, the "bounded active key" claim is false, and the retired-key list grows without bound. |
| N2 | Low | Review evidence API | Error responses from the evidence/download routes leak the internal exception class name (e.g. `HTTPStatusError`) in a 409 body. |

Everything else tested this round behaved correctly. In particular, the nine findings
from the first round are resolved or accepted as correct behavior (see the matrix).

## Verification performed this round

| Check | Result |
|---|---|
| SDK offline suite (`pytest tests -q -m "not integration"`) | **890 passed**, 76 deselected, 169.94 s |
| Local app suite (`pytest local_testing/tests -q`) | **43 passed**, 151.21 s |
| Authorization focused suites (`test_api`, `test_core_service`, `test_authorization_contracts`, `test_wire_contract`) | **70 passed** |
| Observer focused suites (`test_exports`, `test_feed`, `test_approvals`, `test_joint_authorization_acceptance`) | **53 passed, 2 skipped** (Opik module / Opik server absent) |
| HTTP smoke (`http_smoke --simulate-review`) ×3 | **3/3 passed**; assurance `complete`, provenance `self_test` |
| Browser UI | Offline run started, reviewed, approved; phase `succeeded`, provenance `human`, `physical_effects == 1`; evidence table and deep link render |
| Historical run copy | Old live run detail/evidence readable after profile migration; 21 evidence artifacts; decision `approved`; no assurance recorded (expected for a pre-format run) |

Skipped integration profiles remain unavailable: `TEST_DATABASE_URL` is unset, so the
76 PostgreSQL/Qdrant/MinIO/Redis tests were not run. No live provider call was made.

## First-round findings — disposition

| ID | Status | Evidence |
|---|---|---|
| F1 capture failure did not gate review | **Fixed** | Scoped injection of `RecordingService.record_input` for `continuum.effective_request`: comparison became `eligible=false`, assurance `incomplete`, 8 gap events retained, `request_review` returned `not_eligible`, no approval and no deployment. |
| F2 `job_completed` missing from the feed | **Fixed** | Each offline trial now retains 14 contiguous events including `job_completed`; `publication` is `drained=true, confirmed=true, pending=0, event_cursor=14`. |
| F3 flaky HTTP smoke on `evaluated` | **Fixed** | Phase contract replaces `state != running`; `http_smoke` passed 3/3. |
| F4 unrecoverable run after evaluation | **Fixed** | `finalizing_observation` accepts `POST /api/runs/{id}/review` with zero inference and reaches `awaiting_review`; repeat retry is idempotent; explicit generation 2 yields a new run-qualified request ID and the old review stays readable. |
| F5 shared review request ID | **Fixed** | Two fresh runs produced distinct IDs (`review-f968…` and `review-718e…`); identity is run-qualified. |
| F6 reviewer could not inspect evidence; dead review URL | **Fixed** | `GET /api/runs/{id}/review` returns action/receipt/policy/evidence pins/assurance (25 evidence artifacts in the probe run); evidence read (200, `content_utf8`) and download (200, 1,274 bytes, attachment disposition) work; `/runs/{id}/review` deep link returns 200; cross-run evidence, unknown artifacts and traversal all return 409; a run with no review returns 404. Tampered artifact bytes make evidence retrieval fail (503) rather than serve altered content. |
| F7 observer outbox never consumed | **Accepted** | App now reports `exports: {configured:false, reason:"not_configured"}` with the real pending backlog; retained observer rows are documented audit history, not false delivery. |
| F8 credentials accumulated per stack open | **Replaced by N1** | Reuse now works within capacity (5 keys reused across submit/approve/detail), but revocation is broken, so growth returns once capacity is exceeded. |
| F9 `simulated` not in the immutable decision | **Fixed** | Provenance is derived from `decided_by`; a simulated denial reports `self_test`, a browser approval reports `human`; flipping a decision remains rejected by the authorization service. |

The first-round report is superseded by this one and by
`docs/audits/2026-11-16-final-remediation.md` / `2026-11-16-remediation-recheck.md`.

## N1 — High: credential revocation and rotation silently fail

**What happens.** `local_testing/review.py` defines `_origin` as an async context
manager:

```python
@asynccontextmanager
async def _origin(database_path: str): ...          # line 304-305
```

but `CredentialPool._retire` awaits it as if it were a coroutine:

```python
async def _retire(self, entry: _Entry) -> bool:     # line 223
    try:
        backend, administrator = await _origin(entry.database)   # line 225
    except Exception:
        entry.state = "retiring"
        ...
        self.failed += 1
        return False
```

`await` on an `_AsyncGeneratorContextManager` always raises
`TypeError: object _AsyncGeneratorContextManager can't be used in 'await' expression`.
The exception is swallowed by the broad `except Exception`, so the failure is only
visible as `failed`/`retiring` counters. Confirmed directly:

```text
TypeError: object _AsyncGeneratorContextManager can't be used in 'await' expression
```

**Consequences.**

1. No process-issued key is ever revoked, on rotation or on teardown.
2. `revoke_process_credentials` returns `{revoked: 0, failed: N, remaining: N}`; the app
   calls it on lifespan shutdown, so normal server stop does not clean up.
3. `_retiring` is an unbounded list; `_enforce_capacity` can never free capacity, so once
   the pool reaches 16 entries every eviction leaks a live key and forgets its token.
4. `CredentialPool.stats()["active"]` only counts cached entries and therefore
   under-reports the real number of live keys.
5. The README claim that credentials are "revoked in that same store on normal teardown"
   and the "bounded" active-key bound are not implemented.

**Reproduction A — teardown (single run, default capacity).**

```python
import asyncio, json, sqlite3, tempfile
from pathlib import Path
from local_testing.engine import run_experiment
from local_testing.review import (CREDENTIALS, decide, read_evidence, request_review,
                                  review_detail, revoke_process_credentials)

def counts(db):
    con = sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)
    try: return con.execute("select count(*), coalesce(sum(revoked),0) from api_credentials").fetchone()
    finally: con.close()

async def main():
    run = Path(tempfile.mkdtemp(prefix="continuum-cred-real-")) / "run-aaaaaaaaaaaa"
    await run_experiment(run, repetitions=1, offline=True)
    CREDENTIALS.reset()
    summary = await request_review(run)
    request_id = summary["approval"]["request_id"]
    await decide(run, "approved")
    detail = await review_detail(run, request_id)
    await read_evidence(run, request_id, detail["action"]["evidence"][0]["artifact_id"])
    print("teardown:", await revoke_process_credentials())
    print("pool:", CREDENTIALS.stats())
    print("db (rows, revoked):", counts(run / "authorization.db"))

asyncio.run(main())
```

Observed:

```json
teardown: {"databases": 1, "revoked": 0, "failed": 5, "remaining": 5}
pool: {"active": 0, "cached": 0, "retiring": 5, "revoked": 0, "failed": 5, ...}
db (rows, revoked): [5, 0]
```

**Reproduction B — capacity rotation with four runs at the default limit of 16.**
Create four runs, run `request_review` for each in one process (5 credentials per
store). After the fourth, eviction begins:

```json
{"i": 3, "stats": {"active": 1, "cached": 1, "retiring": 19, "revoked": 0,
                    "failed": 19, "issued": 20, "capacity": 16},
 "db_rows": [5, 0]}
```

Three prior run databases still contain 5 unrevoked keys each that the pool has
forgotten. Keys remain valid until `CREDENTIAL_TTL_SECONDS` (3,600 s).

**Reproduction C — app lifespan.**

```python
app = create_app(Path("local_testing/data"))
async with app.router.lifespan_context(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://testserver") as client:
        await client.get("/api/runs/run-4633f2b89e8b/review")     # opens a credential stack
# rows went 20 -> 25, revoked stayed 0; pool: failed 5, remaining 5
```

**Suggested direction.** `async with _origin(entry.database) as (backend, admin):` and
keep the revoke inside that block; also surface retirement failure in the credential
inventory and, if a retirement genuinely fails, retain the entry rather than losing its
token. Add a regression that forces capacity eviction across two databases and asserts
`revoked` rows in the originating store, plus one that calls the real app lifespan.

**Why the existing 43 app tests miss it.** They exercise review flows and check that
credentials are reused, but none asserts durable `revoked` state after teardown or
forces cross-database eviction, so the swallowed `TypeError` is invisible.

## N2 — Low: evidence route leaks internal exception class in error body

`GET /api/runs/{run_id}/review/evidence/{artifact_id}` returns

```json
{"detail": "HTTPStatusError: evidence is unavailable"}
```

for a foreign artifact (409), an unknown artifact (409), or tampered bytes (503 behind
the authorization call). The status codes are correct, but the message exposes the
internal exception type instead of a stable, content-free reason. Reproduce by
requesting an evidence artifact belonging to a different run:

```powershell
# with the server running and two runs present
Invoke-WebRequest "http://127.0.0.1:8768/api/runs/run-4633f2b89e8b/review/evidence/<artifact-from-another-run>"
# -> 409 {"detail":"HTTPStatusError: evidence is unavailable"}
```

**Suggested direction.** Map not-found/foreign artifacts to a fixed message such as
`"evidence is not bound to this review"` and log the exception type separately.

## Behaviors checked and accepted

These looked surprising during probing but are correct / documented, so they are not
blockers:

- `POST /api/runs/{id}/decision` on an already-terminal run returns 200 and re-runs the
  idempotent dispatch; the immutable decision is not changed, and the deployment keeps
  `physical_effects == 1`. Denying after approval still fails with 409.
- `can_retry_review` is true for `awaiting_review`; retrying there is idempotent and
  returns the same run-qualified request ID.
- A run interrupted between evaluation and review starts as `finalizing_observation`
  (not `evaluated`), and the retry endpoint moves it to `awaiting_review` with no
  inference.
- A pre-format run has no assurance record; it is shown as unproven, and its historical
  action/decision remains readable and immutable.
- `flush_events` with a 50 ms deadline and a snapshot delayed by 400 ms returned in
  0.06 s with `confirmed=false, reason="deadline", pending=-1`. The public operation is
  now bounded, and no counts are invented.
- `PublicationEvidence` rejects `drained` with a backlog, negative frontiers,
  `delayed_count > pending_count`, unavailable observations with counts, and aggregate
  pending/drained values that disagree with their frontiers.
- `ExportStatusService` reports per destination (`audit-file` 0 pending/2 delivered,
  `opik` 1/0), reports the unconfigured destination separately, and returns zeros for a
  different owner.
- App-state schema: unsupported version `999`, an extra column, a missing unique index,
  an extra table, an empty file and a tampered checksum are all rejected read-only with
  file bytes unchanged. A legacy v1 store upgrades to v2 while preserving its row
  (`phase=awaiting_review`, `revision=7`, `reason=kept`) and its legacy marker.
- Lease fencing: a live unexpired operation blocks a second instance; after expiry a
  new instance recovers with `fence+1`; the stale worker's `transition/release` raise
  `WorkflowConflict` and `renew` returns false.
- Review identity is run-qualified; two runs produced distinct request IDs; the exact
  binding is persisted before submission and an idempotent retry returns the same ID.

## Residual coverage limits

- PostgreSQL/Qdrant/MinIO/Redis integration profiles were not exercised
  (`TEST_DATABASE_URL` unset).
- No paid live model call was made this round; the retained live run was only read
  (via an isolated copy) and the UI flow used the scripted model.
- Opik export tests were skipped (`opik` module and test server absent); the local
  profile correctly reports exports as not configured.
- The credential bug was verified with the run-local SQLite authorization store, which
  is what the app uses; the same code path is used for every database in the pool.

## Suggested regression tests (new)

1. Force `_enforce_capacity` across two stores and assert each originating
   `authorization.db` has the expected `revoked` rows; assert `_retiring` is empty.
2. Call `revoke_process_credentials()` in a real app lifespan after a review request and
   assert no uncached, unrevoked key remains.
3. Assert `CredentialPool.stats()["active"]` equals the number of unexpired, unrevoked
   keys actually present across cached entries (and, if retained, retiring entries).
4. Evidence routes: assert foreign/unknown artifacts return a fixed, content-free
   message and that no internal exception class name appears in any 4xx/5xx body.
