# Continuum local integration — test findings

Date: 2026-11-16
Environment: Windows, Python 3.13, repository `.venv` (SDK) and `local_testing/.venv`
(combined SDK + observer + authorization).
Scope tested: the full `local_testing` flow (SDK inference, observation capture, observer
comparison, real authorization service, browser UI), the retained live run from the
previous session, the SDK unit suite, and cross-process approval behavior.

No source code was edited. This file is the only addition. Retained run data was changed
only by exercising the app (approval/denial/new offline runs); see "Test-data notes".

## Summary

| ID | Severity | Area | Finding |
|---|---|---|---|
| F1 | High | Observation / review gate | Effective-input capture failure does not affect eligibility or review; the approve path is available with **zero** captured generations. |
| F2 | High | Observation completeness | `job_completed` is never published/ingested during a normal run; every trial retains one unpublished outbox row. The feed has 13 events/trial instead of the eventual 14. |
| F3 | Medium | App state machine | The HTTP smoke test is flaky: `evaluated` is exposed before review submission finishes, so `http_smoke` intermittently asserts `evaluated`. Observed 2 failures in 4 attempts. |
| F4 | Medium-High | Recovery | A server crash between evaluation and review leaves a permanently unreviewable `evaluated` run. Startup only repairs `running`; there is no endpoint/CLI to retry `request_review`. |
| F5 | Medium | Authorization identity | Every run produces the **same** authorization request ID (`review-962291…`) because the idempotency key is the constant `"local-review"`. |
| F6 | Medium-High | Reviewer assurance | The browser reviewer cannot inspect the exact review package or its 21 evidence artifacts; the receipt's `review_url` and the authorization detail/evidence routes are 404 on the lab origin. |
| F7 | Low | Operations | The observer outbox is never consumed: 145 pending rows in the inspected live run, all with no exporter. |
| F8 | Low | Operations | Four new authorization credentials are issued per service-stack open; the inspected DB held 32 credential rows. |
| F9 | Low | Audit | The `simulated` review flag exists only in `summary.json`, not in the immutable authorization decision record. |

## Verified as working

The following were exercised and passed; they are not blockers:

- SDK unit suite: **875 passed, 76 deselected** in 166.84 s (`pytest tests -q -m "not integration"`).
- Integration suite: 76 collected, all **skipped** because `TEST_DATABASE_URL` is unset.
- `local_testing` acceptance tests: **3 passed** in 19.68 s.
- Authorization focused suite: **59 passed**.
- Observer approval/feed suite: **42 passed, 1 skipped** (sibling authorization absent);
  the joint acceptance test then passed **7/7** in the combined environment.
- Ruff on `local_testing`: **all checks passed**.
- Browser UI: page loads; run selection; live approval of `run-6d9ae0c019fc`
  (8 trials, 16 model calls, baseline 50 %, candidate 100 %); offline run
  `run-5e727e66de76` denial (no `deployment.json`); "Load SDK traces" renders 8 traces.
- Authorization negative paths: anonymous 401; requester/executor decision 403; stale
  revision 409; action-digest mismatch 409; immutable flip to denied 409; cancel after
  approval 409; requester claim 403; claim/dispatch on a denied review 409
  (`not_approved`); concurrent approve+deny resolves to exactly one decision;
  concurrent dispatch produces one `succeeded` and one `UncertainOperation`, with
  `physical_effects == 1`.
- Cross-process approval: two separate processes approving the same review produced one
  success and one `UncertainOperation`; deployment retained one physical effect.
- Approval replay in a fresh process: same `execution_id`, `physical_effects == 1`,
  decision remains immutable.
- Observation: 16 effective-request artifacts for 8 live trials; tool schema
  (`read_invoice`), system/user/assistant/tool messages, provider options and model
  captured; all 104 ingested events labelled `evaluation_trial`; no capture artifact hash
  mismatch; one ready snapshot; review pin active; 21 evidence artifacts in the action.
- Secret exclusion: the provider API key appears **0** times in the retained run tree;
  source ZIPs contain no `.env`; `inputs/binding.json` contains only the variable name.
- Event pagination: per-conversation reads at limit 1–10 returned all events exactly once;
  global feed pagination was gap-free and duplicate-free.

## F1 — Capture failure does not gate evaluation or review (High)

**What happens.** `EffectiveInputCapture` is deliberately best-effort: a failed capture
returns `{"observer_capture": "unconfirmed"}` and emits a `capture.gap` hint. The
local app never checks that hint, the comparison gates do not include it, and the review
package does not include the gap events. A run with **zero** effective-input captures is
still `eligible` and reaches `awaiting_review`.

**Reproduction.** Run this from the repository root with the local venv (it monkeypatches
only in the probe process; source is untouched):

```python
import asyncio, json, tempfile
from pathlib import Path
from continuum_observer.agents import capture as capmod
from local_testing.engine import run_experiment
from local_testing.review import request_review, stack, OWNER

async def fail(self, context, request):
    raise RuntimeError("forced capture failure")

async def main():
    root = Path(tempfile.mkdtemp(prefix="continuum-nocapture-")) / "run-eeeeeeeeeeee"
    original = capmod.EffectiveInputCapture.record
    capmod.EffectiveInputCapture.record = fail
    try:
        summary = await run_experiment(root, repetitions=1, offline=True)
    finally:
        capmod.EffectiveInputCapture.record = original
    print("eligible:", summary["comparison"]["eligible"])
    summary = await request_review(root)
    print("state:", summary["state"])
    async with stack(root) as (observer, artifacts, promotion, adapters, clients, context):
        caps = await observer.store.list("observation_records", OWNER, limit=1000)
        print("effective_request records:", sum(1 for c in caps if c.data.get("record_kind") == "effective_request"))
    import sqlite3
    con = sqlite3.connect(root / "experiment/observer.db")
    print("capture.gap events:", con.execute(
        "select count(*) from events where event_type = 'capture.gap'").fetchone()[0])
    print("deployment exists:", (root / "deployment.json").exists())

asyncio.run(main())
```

Observed result (probe run under `%TEMP%\continuum-nocapture-*`):

```
eligible: True
state: awaiting_review
effective_request records: 0
capture.gap events: 8
deployment exists: False
```

Eight `capture.gap` rows existed in the observer `events` table (sequence 11–28, reason
`effective_request_hook_unconfirmed`), but neither the summary, the compare gate, the UI,
nor the review package surfaced them. The comparison still reported
"All predeclared correctness, reliability, coverage and completion gates passed."

**Root cause.**
- `continuum_observer/agents/capture.py` (`EffectiveInputCapture.hooks`) catches every
  capture exception and only returns an unconfirmed hint / best-effort gap event.
- `local_testing/engine.py` records the capture hooks and reads only the trial outcome;
  it never queries capture/gap coverage before returning the trial.
- `local_testing/review.py` builds the review package from comparison/evaluation
  artifacts only; it does not include `capture.gap` records or a capture-coverage count.

**Impact.** A human can approve a candidate whose model inputs were never retained. This
contradicts the assurance value of "Effective generation-input captures" and makes the
review dependent on data that may not exist. The README's warning that capture is
"best effort" does not make the review gate trustworthy by itself.

**Suggested direction.** Add explicit `expected_captures`, `captured`, `gaps` and
`capture_complete` fields to each trial/summary and to the comparison; make missing
capture a hard gate (or require an explicit reviewer acknowledgement); include gap
records in the review evidence and render them in the UI.

## F2 — `job_completed` never reaches the feed during a run (High)

**What happens.** Every trial leaves exactly one unpublished `async_job_outbox` row with
`event_kind = 'job_completed'`. The app reads events and closes the SDK immediately after
`run()` returns, before the SDK scheduler publishes the outbox row. The retained trace and
the observer feed therefore contain 13 events per trial; the durable outbox eventually
produces a 14th (`job_completed`). The app never re-reads the feed, so the event is
permanently absent from the observation.

**Reproduction.**

1. Create an untouched 16-trial run:

```powershell
.\local_testing\.venv\Scripts\python.exe -m local_testing run --offline --repetitions 4 --simulate-review
```

2. Inspect the run it prints (example: `run-b9c28d8c43b8`):

```python
import json, sqlite3
from pathlib import Path
run = Path("local_testing/data/run-b9c28d8c43b8")
total = {"trials": 0, "trace_events": 0, "db_events": 0, "unpublished_job_completed": 0}
for trial in sorted((run / "agents").iterdir()):
    total["trials"] += 1
    total["trace_events"] += len(json.loads((trial / "trace.json").read_text())["events"])
    con = sqlite3.connect(trial / "sdk.db")
    total["db_events"] += con.execute("select count(*) from events").fetchone()[0]
    total["unpublished_job_completed"] += con.execute(
        "select count(*) from async_job_outbox where published_at is null and event_kind='job_completed'"
    ).fetchone()[0]
obs = sqlite3.connect(run / "experiment/observer.db")
total["observer_ingested_events"] = obs.execute("select count(*) from ingested_events").fetchone()[0]
print(total)
```

Observed:

```
{'trials': 16, 'trace_events': 208, 'db_events': 208,
 'unpublished_job_completed': 16, 'observer_ingested_events': 208}
```

The same check on the live run `run-6d9ae0c019fc` gives 8 trials, 104 ingested events and
8 unpublished rows. Opening one trial's SDK again (probe) published its outbox row and
changed that trial from 13 to 14 events — direct proof of the missing event.

**Root cause.**
- `src/continuum_agent/store.py` (`_job_outbox` / `settle_job`) writes `job_completed` to
  `async_job_outbox`, not to `events`; it is published later by
  `src/continuum_agent/execution.py` (`publish_outbox`) from the scheduler
  (`src/continuum_agent/sdk.py` `_run_scheduler`, publish tick defaults to 5 s).
- `src/continuum_agent/sdk.py` `close()` cancels the scheduler and does not flush the
  outbox; there is no public drain/flush API in the SDK surface.
- `local_testing/engine.py` reads events once immediately after `run()` and stops on the
  first empty page; the feed bridge has no later reconciliation pass.

**Impact.** An observation consumer that drains once after a run permanently misses job
lifecycle events. The `RESULTS.md` statement "104 committed SDK events ingested" is true
at read time but not a complete eventual history (112 for the live run). This affects
trace completeness and any downstream Opik/export pipeline.

**Suggested direction.** Expose and use a supported outbox drain before `close()`, or let
the app poll the feed after a bounded grace window until no new events arrive; include
`async_job_outbox` backlog (or a "feed drained" flag) in the run/trace completeness data.

## F3 — `evaluated` race makes the HTTP smoke test flaky (Medium)

**What happens.** `run_experiment` saves `state = "evaluated"` before `execute` calls
`request_review`. `request_review` opens the observer/authorization stack, migrates/checks
the DB and submits the review before saving `awaiting_review`. During that window
`GET /api/runs/{id}` reports `evaluated`. `http_smoke.py` treats any non-`running` state as
terminal and then asserts `awaiting_review`.

**Reproduction.**

```powershell
.\local_testing\.venv\Scripts\python.exe -m local_testing.http_smoke --simulate-review
```

Observed across four attempts: two failures with:

```
AssertionError: evaluated
```

The same run typically transitions to `awaiting_review` moments later. The browser UI has
the same transient state: it renders an eligible run with no Approve/Deny buttons, and it
re-enables the Run buttons because no run is `running`, while the server controller lock
is still held (a subsequent Start returns 409 "An operation is already running").

**Root cause.** `local_testing/app.py` lines 83–84 (`await run_experiment(...)` then
`await request_review(...)`) combined with `engine.py` line 340 (`state="evaluated"`) and
`http_smoke.py` line 31 (assert on first non-running state).

**Impact.** A documented verification command is nondeterministic. Automated consumers
can misclassify a run as "review unavailable" or as finished.

**Suggested direction.** Use a distinct `review_submitting`/`finalizing` state, or defer
persisting `evaluated` until after review submission succeeds; make the smoke test treat
`evaluated` as nonterminal and keep polling; show "preparing review" in the UI.

## F4 — Crash between evaluation and review leaves an unreviewable run (Medium-High)

**What happens.** On startup, the app only repairs summaries whose state is `running`
(`local_testing/app.py` lines 41–42). If the process dies after `run_experiment` writes
`evaluated` but before `request_review` writes `awaiting_review` (or during review
submission), the run remains `evaluated`. The decision endpoint rejects it with 409
"This run has no pending review", the UI shows no Approve/Deny buttons, and there is no
API or CLI command that calls `request_review` for an existing run.

**Reproduction** (no source changes; temporary data directory):

```python
import asyncio, json, re, tempfile
from pathlib import Path
import httpx
from local_testing.app import create_app

async def main():
    data = Path(tempfile.mkdtemp(prefix="continuum-app-"))
    run = data / "run-000000000002"
    run.mkdir(parents=True)
    (run / "summary.json").write_text(json.dumps({
        "run_id": run.name, "state": "evaluated", "trials": [], "mode": "offline", "model": "scripted"
    }))
    app = create_app(data)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        page = await client.get("/")
        token = re.search(r"const token='([^']+)'", page.text).group(1)
        print((await client.get("/api/runs")).json()[0]["state"])
        response = await client.post(
            f"/api/runs/{run.name}/decision",
            headers={"X-Lab-Token": token},
            json={"decision": "approved"},
        )
        print(response.status_code, response.text)

asyncio.run(main())
```

Observed:

```
evaluated
409 {"detail":"This run has no pending review"}
```

A simulated `running` summary is correctly changed to `interrupted`; `evaluated` is left
untouched. `request_review` itself is idempotent enough to be retried (same request ID and
action when the package is unchanged), but nothing exposes that operation.

**Impact.** Completed evaluation data and retained evidence cannot be reviewed or
promoted; the only recovery is a new experiment with new identities, losing continuity.
The `evaluated` state is also indistinguishable from "comparison not eligible".

**Suggested direction.** Expose an idempotent `POST /api/runs/{id}/review` (and/or a CLI
`review` command) that re-runs `request_review`; record a `review_error` instead of
leaving a bare `evaluated`; have startup detect `evaluated` without `approval` and offer
retry.

## F5 — All runs share one authorization request ID (Medium)

**What happens.** `local_testing/review.py` line 177 submits with the constant idempotency
key `"local-review"`. `PromotionService.submit_for_review` derives
`request_id = "review-" + digest({"owner": owner, "key": idempotency_key})`, so every run
for the same owner gets the same request ID. Action hashes differ, so the IDs do not
identify the reviewed candidate.

**Reproduction.**

```powershell
Get-ChildItem "local_testing\data\*\summary.json" | ForEach-Object {
  $s = Get-Content $_.FullName -Raw | ConvertFrom-Json
  if ($s.approval) { [pscustomobject]@{ run = $s.run_id; request_id = $s.approval.request_id } }
} | Format-Table -AutoSize
```

All 14 retained summaries with approvals show:

```
review-962291f9f1925698513d1b8df61b40776597125f09863bb8ecddc4bc843449cd
```

The same ID was also observed for the fresh temp runs in the probes.

**Impact.** Review identity is not unique across runs. Any shared authorization database,
notification fan-out, decision feed, audit aggregation or deep link keyed by
`request_id` will collide. The `review_url` in every receipt is identical. Within this
app each run has its own `authorization.db`, which currently masks the collision.

**Suggested direction.** Include the run ID, comparison ID or candidate digest in the
idempotency key (for example `f"local-review-{root.name}"`), so request IDs are unique
while retries of the same run remain idempotent.

## F6 — Reviewer cannot inspect the exact package or evidence; review URL 404s (Medium-High)

**What happens.** The browser UI shows the run summary, comparison numbers, trial outputs
and optional raw traces. It does not show the authorization action, review package,
limitations, migration/rollback plans, or the 21 evidence artifacts that the reviewer is
asked to approve. The approval receipt advertises `review_url =
/review/review-962291…`, but the lab app serves no such route, and it does not mount the
authorization service at all.

**Reproduction.**

```powershell
$id = "review-962291f9f1925698513d1b8df61b40776597125f09863bb8ecddc4bc843449cd"
Invoke-WebRequest "http://127.0.0.1:8768/review/$id" -UseBasicParsing       # 404
Invoke-WebRequest "http://127.0.0.1:8768/v1/actions/$id/detail" -UseBasicParsing  # 404
```

Read the package from the retained observer store (probe used `local_testing.review.stack`):

```
action keys: action_kind, actor, candidate_sha256, contract_version, evidence,
             expected_target_revision, payload, payload_schema_sha256,
             policy_revision, request_id, review_deadline, run, target_environment,
             target_id
evidence artifacts: 21
review payload fields: baseline_sha256, built_artifacts, candidate_id,
             candidate_sha256, comparison_id, evaluator_sha256, evidence,
             expected_target_revision, limitations, migration_plan, policy_revision,
             rollback_plan, snapshot_ids, target_environment, target_id
```

The authorization service itself exposes `/v1/actions/{id}/detail` and
`/v1/actions/{id}/evidence/{artifact}` (verified by the focused service suite), but the
lab UI neither proxies them nor exposes the in-process reviewer token.

**Impact.** The stated "human review of exact local candidate and evidence" is reduced to
approving aggregate correctness numbers and model traces. A reviewer cannot see the
migration/rollback statements or verify the evidence bundle. The `review_url` is a dead
link.

**Suggested direction.** Proxy the detail/evidence routes through the lab (server-side
reviewer credential, read-only), render the package and artifact contents, and point
`review_url` at a real page; or mount the authorization review UI with an authenticated
reviewer session.

## F7 — Observer outbox is never consumed (Low)

**What happens.** The observer creates outbox rows for downstream export (destination
`opik`) and for capture gaps, but the lab runs no worker. Rows accumulate indefinitely.

**Evidence.**

```
run-6d9ae0c019fc: outbox 145, all pending
                  (104 opik SDK events + 41 fixture rows)
```

Every new run adds one outbox row per ingested event; the 16-trial run adds 208 SDK
events. This is not required for the local demonstration, but it is unbounded retained
state and it means `capture.gap` records (F1) are never exported.

**Suggested direction.** Document the backlog, run a no-op/retention drain when no
exporter is configured, or disable outbox creation for this local profile.

## F8 — Authorization credentials accumulate per service-stack open (Low)

**What happens.** `local_testing.review.stack()` calls
`DatabaseTokenBackend.issue(...)` for requester, reviewer, executor and recovery every
time it opens. Each review submission and each decision creates four new credential rows;
old rows are never revoked.

**Evidence.** After the probes, the inspected `run-6d9ae0c019fc/authorization.db` contained
32 rows in `api_credentials`. The tokens are hashed, so this is growth/cleanup rather than
a leak.

**Suggested direction.** Reuse a long-lived credential per server process or revoke prior
credentials on stack close; add a retention rule.

## F9 — `simulated` is not part of the immutable decision (Low)

**What happens.** `decide(..., simulated=True)` sets `summary["simulated_review"] = true`
and writes a free-text reason beginning "Explicit simulated local self-test decision.",
but the authorization decision object has no structured `simulated` field. Consumers of
the authorization service alone cannot distinguish a simulated self-test from a human
decision without parsing the reason.

**Evidence.** Decision fields observed:
`contract_version, decision_id, request_id, action_sha256, state, decided_by, decided_at,
execution_not_after, reason, provider_reference`. `simulated_review` is only in
`summary.json`.

**Suggested direction.** Add a structured audit marker (for example `simulated: true` in
the action metadata or decision reason fields) so the distinction is durable and
machine-readable.

## Not tested / coverage limits

- The 76 integration tests were skipped (`TEST_DATABASE_URL` unset), so PostgreSQL,
  Qdrant, MinIO, Redis admission and live service paths were not exercised.
- Full sibling suites were not run; focused authorization (59 tests), observer
  approval/feed (42 + 1 skipped) and the 7 joint acceptance tests were run.
- No new live provider calls were made (cost control). The retained live run was approved
  and replayed; its 8 trials/16 calls are the live evidence.
- Docker/Compose and wheel-install validation were not rerun.
- Capture-failure behavior was tested by monkeypatching the probe process only; no source
  code was changed.

## Test-data notes

- `run-6d9ae0c019fc` (live) was approved through the browser and later replayed in a fresh
  process; one physical effect is retained.
- `run-5e727e66de76` (offline) was denied through the browser; no deployment artifact.
- New offline runs were created by the UI, CLI and smoke attempts, including
  `run-b9c28d8c43b8` (16 trials) used for F2.
- One live trial (`trial-0bedf73a…` in `run-6d9ae0c019fc`) was reopened by a read probe.
  That published its pending `job_completed` outbox row, which is why that trial now has
  14 events while the other seven still have 13. The untouched `run-b9c28d8c43b8` shows
  the deterministic 16/16 unpublished backlog.
- The local server is left running at `http://127.0.0.1:8768`.

## Suggested minimal regression tests

1. Force `EffectiveInputCapture.record` to fail and assert the comparison is not eligible
   (or the review package includes an explicit capture gap).
2. After an offline run, assert `async_job_outbox` has no unpublished `job_completed` rows
   before the observer reports a complete feed, or poll until the feed quiesces.
3. Start an offline run through the app and assert the API never exposes `evaluated`;
   alternatively make `http_smoke` treat `evaluated` as nonterminal and repeat it.
4. Simulate a crash after `evaluated` and assert a retry-review endpoint can reach
   `awaiting_review`.
5. Create two runs and assert their `approval.request_id` values differ.
6. Assert the review detail/evidence routes used by the UI return 200 for a pending
   review and that `review_url` resolves on the lab origin.
