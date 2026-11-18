# Continuum libraries — test findings (fourth round)

Date: 2026-11-17 (fourth testing round)
Scope: **continuum-agent-sdk**, **continuum-observer**, **continuum-authorization** library
logic. `local_testing` is only a harness and is out of scope.

No source code was edited. `FINDINGS.md` is the only change in this working tree.

## Result

One new library defect found (observer, medium-high). Everything else probed this round
matched the documented contracts, and all three suites pass on the current tree with
default pytest temp paths.

| Library | Suite | Result |
|---|---|---|
| continuum-agent-sdk | `pytest tests -q -m "not integration"` | **890 passed**, 76 deselected |
| continuum-observer | `pytest tests -q` (own venv, default temp) | **202 passed**, 12 skipped |
| continuum-authorization | `pytest tests -q --basetemp=C:\ctmp\auth3` | **223 passed**, 3 skipped |

Skips are explicit external profiles (PostgreSQL, Redis, S3/MinIO, Opik server, container
runtime, POSIX-only locking, non-editable distribution check, Windows symlink privilege).
None failed.

The prior round's environment findings are fixed and verified:

- **E1 fixed** — `continuum-observer/.venv` now resolves SDK **0.1.1**; the full suite
  passes in that venv.
- **E2 fixed** — the observer fixture no longer fails on Windows long temp paths; the
  suite passes with default `pytest` temp roots.
- **E3 fixed** — missing optional dependencies (`mcp`, `botocore`) now produce skips
  instead of collection errors.

## O1 — Cancelled experiment can enter review from a stale eligible comparison

**Severity: medium-high.** `ExperimentService.cancel` records `cancel_requested=True`
and blocks new work, and `compare()` adds an "experiment was cancelled" blocker — but
the comparison is only evaluated at compare time. Two problems follow:

1. **Promotion ignores cancellation.** `PromotionService.submit_for_review` reads the
   stored comparison and checks `eligible`, candidate/baseline/evaluator digests,
   snapshots and assurance, but never checks the experiment's `cancel_requested`/state.
   A comparison produced *before* cancellation remains `state="eligible"` and is accepted,
   so a cancelled experiment can be submitted for human review.
2. **Re-comparing a cancelled experiment raises `Conflict`.** The comparison identity
   (`comparison_id`) is built from experiment + baseline/candidate digests + trial
   (id, digest, state) — it does not include cancellation. Re-running `compare()` after
   cancelling produces a different report body (the blocker adds `eligible=false`) under
   the same `comparison_id`, so the store rejects it as an idempotency conflict instead of
   returning an ineligible report. The stale `eligible` row stays authoritative.

### Reproduction

```python
import asyncio, json, tempfile
from pathlib import Path
from continuum_observer.errors import Conflict
from continuum_observer.experiments.offline import build_fixture, operation
from continuum_observer.approvals.models import ReviewPackage
from continuum_observer.approvals.service import PromotionService
from continuum_observer.approvals.testing import TestApprovalProvider

async def main():
    root = Path(tempfile.mkdtemp(prefix="obs-cancel-"))
    f = await build_fixture(root, include_test=True)
    s, c, p = f.service, f.context, f.plan
    baseline, candidate = f.baseline.candidate_id, f.candidate.candidate_id
    try:
        await s.start(operation(c, "e"), p.experiment_id, (baseline, candidate), include_test=True)
        await f.runner.run_pending(c, p.experiment_id)
        first = await s.compare(operation(c, "c1"), p.experiment_id, baseline, candidate)
        print("before cancel:", first.eligible)

        await s.cancel(operation(c, "cancel"), p.experiment_id)
        row = await s.store.get("comparisons", c.actor.owner_id, first.comparison_id)
        print("stored after cancel:", row.state, row.data["eligible"])

        try:
            second = await s.compare(operation(c, "c2"), p.experiment_id, baseline, candidate)
            print("recompare:", second.eligible, second.reason)
        except Conflict as exc:
            print("recompare Conflict:", exc)

        provider = TestApprovalProvider(f.db.store, test_mode=True)
        promotion = PromotionService(f.db.store, f.artifacts, provider)
        package = ReviewPackage(
            candidate_id=candidate, candidate_sha256=first.candidate_sha256,
            comparison_id=first.comparison_id, baseline_sha256=f.candidate.baseline_sha256,
            evaluator_sha256=first.evaluator_sha256,
            evidence=(first.report_artifact,),
            snapshot_ids=tuple(item.snapshot_id for item in p.baseline.snapshots),
            target_id="probe-target", target_environment="probe-env",
            expected_target_revision="rev-1", policy_revision="probe-policy",
            migration_plan="No migration.",
            rollback_plan="Retain the prior artifact; rollback needs a separate review.",
            limitations=("Synthetic probe.",))
        receipt = await promotion.submit_for_review(c, package)
        print("submit after cancel:", receipt.state, receipt.request_id)
    finally:
        await f.db.dispose()

asyncio.run(main())
```

Observed:

```text
before cancel: True
stored after cancel: eligible True
recompare Conflict: Idempotency key or record identity has different content
submit after cancel: pending review-fb8fe61b16a2ebde1f67b1f8cc0fea6f72814f9621744144d462fdb45e68d383
```

The review action is created and pending after cancellation. A human reviewer is still a
required gate before any effect, but the system's own "protected eligible comparison"
precondition no longer reflects the experiment's terminal state.

### Location

- `continuum_observer/experiments/service.py` — `compare()` identity and
  `cancel_requested` blocker; `cancel()`.
- `continuum_observer/approvals/service.py` — `submit_for_review()` retrieves
  `experiments` only for `plan.baseline`; it does not check `cancel_requested` or the
  experiment state.

### Suggested direction

- In `submit_for_review`, reject when the experiment's `cancel_requested` is true or its
  state is `cancelled` (and, symmetrically, when the comparison row's own state is not
  `eligible`).
- Include cancellation in the comparison identity (or treat a cancelled experiment as an
  explicit non-comparable error) so re-comparison returns a deterministic ineligible
  result instead of `Conflict`.
- Add regressions: compare → cancel → compare returns ineligible; compare → cancel →
  `submit_for_review` is refused; stored comparison row for a cancelled experiment is not
  reported as eligible.

## New probes this round (all passed)

### continuum-agent-sdk — tool authorization hooks

| Probe | Result |
|---|---|
| `before_tool` denies | handler never runs; model receives `AuthorizationDenied`; `tool.denied` + `tool.failed` events |
| `before_tool` raises | fail closed; handler never runs; `tool.authorization_failed` |
| `before_tool` defers | run returns `waiting_authorization`; `list_pending_authorizations` exposes the request |
| Resolve deferred as `allow` | `resume()` dispatches; handler runs exactly once |
| Resolve deferred as `deny` | `resume()` completes without dispatch; handler never runs |
| Repeat the same decision | idempotent, no error |
| Opposite decision | `AuthorizationConflict`, audited as `tool.authorization_conflict` |
| Decision recorded once | hook asked once per authority key; prior decision reused |
| Allow via hook | `tool.authorized`; handler runs |
| Cancel while awaiting authorization | run becomes `cancelled` without dispatch; later `allow` yields `tool.authorization_late` and still no execution |

### continuum-agent-sdk — cancellation, signals, files, feeds

| Probe | Result |
|---|---|
| Submit signal | receipt `queued`; `signal.received`/`signal.queued` |
| Duplicate signal | `deduplicated`; no duplicate |
| Reused `event_id` with new content | `SignalConflict` + `signal.conflict` |
| Run consumes signal | model sees clearly labelled "EXTERNAL SIGNALS (untrusted external data)"; `signal.consumed`; inbox empty |
| Upload/read own file | succeeds; listing scoped to owner |
| Cross-owner read/get | `ValueError`; other owner lists 0 |
| Per-file limit (`max_bytes_per_file`) | `ValueError` before storing |
| Owner quota (`max_total_bytes_per_owner`) | refused when exceeded; second owner unaffected |
| Global feed | complete coverage, unique UIDs; kind filter honoured |
| Arbitrary partition widening | `ValueError` (only `ALL_PARTITIONS` accepted) |
| Event read limit clamping | `0` and `1001` accepted and clamped, no error |
| Conversation listing isolation | owners see only their own |

### continuum-observer — artifacts and recording

| Probe | Result |
|---|---|
| Put/get/verify artifact | digest and size verified; identical content deduplicates |
| Cross-owner get | `NotFound` |
| Tampered artifact bytes | `get` and `verify` both raise `Conflict` |
| Oversize put | `InvalidInput` before write |
| Forged artifact reference | `NotFound` for get and verify |
| `record_input` + repeat | deduplicated to the same record |
| Cross-owner recording | `NotFound` |
| Checkpoint without a durable message boundary | `InvalidInput` |
| Unknown observation | `NotFound` |
| Unregistered schema version | `UnsupportedCapability` |
| Payload value of the wrong type | `InvalidInput` |

### continuum-authorization — holds, expiry, reconciliation

| Probe | Result |
|---|---|
| Claim after approval | `claimed` |
| Dispatch | durable fence |
| Unresolved-effect listing before receipt | 1 item |
| Report `uncertain`, then terminal | 409 `execution_receipt_conflict` (no silent overwrite) |
| Operator reconcile with immutable proof | accepted |
| Reconcile without proof | 422 `invalid_reconciliation` |
| Execution hold (`active=True`) then claim | refused: "An independent execution hold blocks this action." |
| Release hold then claim | `claimed` |
| `expire_due` on a nonexpiring review | expires 0; state/execution preserved |
| Explicit past `review_deadline` | `expired`, decided by `system:deadline` |
| Decide expired action | 409 `decision_conflict` |
| Claim expired action | 409 `not_approved` |

Also re-verified from the prior round: idempotency conflicts, stale revision/digest
rejection, immutable decisions, target-revision CAS, host/grant revocation, reviewer-group
removal, cross-tenant 404s, evidence binding, credential revocation.

## Coverage limits

- PostgreSQL, Redis, S3/MinIO, Opik, container isolation and POSIX-only tests were skipped
  by explicit configuration, not run.
- No paid model call was made; SDK inference used the scripted model.
- Observer optimization/GEPA paths were exercised only through the library suite
  (POSIX-only checkpoint tests skipped on Windows).
- The harness app was not re-probed after its two prior fixes beyond confirming library
  behavior; its own defects remain out of scope.

## Suggested follow-ups

1. Fix O1 in `submit_for_review` (reject cancelled experiments) and make comparison
   identity deterministic for post-cancellation re-comparison.
2. Add the two observer regressions listed under O1.
