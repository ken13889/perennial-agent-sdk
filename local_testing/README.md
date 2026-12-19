# Perennial local testing app

A small working application that combines the **current sibling source trees**:
Perennial SDK, perennial-observer, perennial-authorization, and the single
authorization-owned contracts 1.2.0 artifact. It uses no imports from their tests.
All run data, SQLite databases, snapshots, archives and local publication effects
live under this folder's ignored `data/` directory. Application and test logs and
JUnit XML files live under the ignored `log/` directory; the app writes
`log/local_testing.log` when it runs.

## Start on this machine

From the SDK directory in PowerShell:

```powershell
.\local_testing\setup.ps1
.\local_testing\start.ps1
```

Open **http://127.0.0.1:8768**. Run an offline experiment first or choose **Run live
experiment**. Review the comparison and traces, then approve or deny local file
publication. The server binds only to loopback and runs one controller process.
Stop it with Ctrl+C. Existing run data is retained on restart.

If the server is already running from this session, open the URL directly rather
than launching another copy. See [RESULTS.md](RESULTS.md) for the actual live and
offline verification results and the live run left pending your review.

`setup.ps1` creates its own `.venv`, installs all three current projects editable,
and checks dependency compatibility. It expects their existing sibling folder
names. It uses `--no-sources` plus the authoritative contracts wheel explicitly
so uv does not resolve that identical artifact from two different file URLs.

## Model configuration

The app reads `MODEL_BASE_URL`, `MODEL_NAME`, and `MODEL_API_KEY` from the process
environment, then the SDK root `.env` without overriding existing variables.
An optional ignored `local_testing/.env` supplies missing values. No key is
copied into the run manifest, UI, archive or console output. The only model input
is synthetic extraction data, system instructions and a bounded tool definition;
repository source archives are retained locally and are not sent to the model.

`MODEL_API_STYLE` selects `chat` (default) or `responses`. For this machine's
`gpt-6-luna`, Chat Completions requires `reasoning_effort=none` to use function
tools. The app explicitly uses that value. `LOCAL_TEST_REASONING_EFFORT` can
override it; an empty value omits the option for endpoints that do not support it.
Provider errors retain only a bounded, key-redacted diagnostic.

Each run has two cases, two implementations, 1â€“4 replicates per pair, and at most
two concurrent trials. The SDK permits three steps and 1,024 output tokens per
generation; provider retries are disabled. The observer's aggregate model budget
is 64 calls. A normal two-replicate run uses eight trials and sixteen model
calls. Actual provider token usage is reported when available; unknown usage
stays null. No currency cost is invented. Live calls can incur provider charges.

## What this tests

1. The observer's allowlisted fixture creates a real Git baseline, captures a
   filesystem snapshot plus its explicitly supplied `MODE` environment value,
   restores independent trial namespaces and applies a retained source change.
2. The baseline extractor deliberately adds one to a total on even replicates.
   The candidate removes that deliberate bug. These are the observer's exact
   two allowlisted extraction programs, not arbitrary downloaded code.
3. A real `AgentSDK` instance per trial calls the `read_invoice` tool and returns
   structured JSON. It has no shell, generic filesystem tool, skills, production
   tools or embeddings. Its SQLite database and attachments/archive directories
   are independent of every other trial and all existing SDK stores.
4. `EffectiveInputCapture` records effective SDK messages/tool schemas/options.
   `PerennialEventReader` and `SDKFeedBridge` ingest the actual committed SDK
   events. A trusted `PurposeRegistry` labels these as `evaluation_trial`, depth
   one, so they do not qualify for recursive automatic optimization triggers.
5. `TrialRunner`, `ExactOutputEvaluator` and `ExperimentService.compare` evaluate
   the model's final answers against protected expected outputs. The final joined
   answers determine correctness. Trial, experiment, conversation, run, case,
   environment and replicate identities are retained. Expected answers are not
   exposed to the model or tool implementation.
6. Eligible candidates enter the real authorization ASGI application through
   the observer's actual HTTP client. Requester, human reviewer, executor and
   administrative recovery use distinct scoped test credentials. Pending reviews
   have no deadline and cannot cause an effect before approval.
7. Approval establishes a claim and durable dispatch fence, then publishes
   `data/<run>/deployment.json`. A second dispatch verifies that publication
   remains one physical effect. Denial produces no file. A fresh service instance
   can read the same review and retained outcome after restarting.

This demonstrates **tool/harness source improvement with live inference**. It
does not run an open-ended GEPA search or claim that the candidate was discovered
automatically. The two implementations are intentionally controlled. Two cases
and a few replicates do not establish statistical significance or generalization.
GEPA, MCP servers, Opik servers and production databases are not needed here.

## Durable lifecycle and review recovery

`app-state.db` is a small ordered-migration SQLite store. It owns the authoritative
phase, a monotonic **operation fence**, process ownership of the active operation and
the retained review-submission identity. `summary.json` is a derived summary, never the
activity authority. Phases are `queued`, `evaluating`, `finalizing_observation`,
`review_submitting`, `awaiting_review`, `approved_ready`, `executing`, `not_eligible`,
`blocked`, `review_retryable`, `interrupted`, `failed`, `cancelled`, `expired`, `denied`,
`succeeded` and `effect_uncertain`. An evaluated comparison is a checkpoint, not the
terminal state of run-to-review.

Ownership rules:

- Opening a second instance or process never revokes a live, unexpired lease. Startup
  recovery applies only to expired leases, and bumps the fence so the stale worker's
  writes are rejected.
- `claim/renew/transition/release` and derived-summary writes all check owner + fence +
  valid lease atomically. `renew` keeps a legitimately long operation alive.
- Unsupported, partial, tampered or future-versioned `app-state.db` files are rejected
  read-only before any CREATE/ALTER/PRAGMA change. Migrations are ordered and checksummed;
  a recognized legacy v1 store is upgraded deliberately, preserving its rows and its
  historical (non-digest) marker.

The API exposes `phase`, `operation_active`, `can_retry_review`, the phase-specific
`reason` and `review_error`. The UI and HTTP smoke poll that contract, not
`state != running`. `POST /api/runs/{run_id}/review` retries or reconciles the
exact retained review with **zero inference**; it is rejected while another
operation is active and for a terminal outcome, so a denial is never reopened.

## Authoritative assurance and publication proof

There is exactly one assurance implementation: the observer's `AssuranceService`. The
app supplies two trusted adapters and never keeps a second policy/assessment format.

- The policy (`effective_inputs` and `terminal_events` both `required`) is bound through
  `AssuranceService.bind` before any trial is scheduled, and `ExperimentService` is
  constructed with that service so `compare` enforces it.
- Expected physical generation IDs come from the retained SDK attempt evidence
  (`model.generation.started/failed/completed` and `model.usage.recorded`), never from
  captures or a fixed calls-per-trial formula. A trace whose publication boundary was
  not proven drained yields an incomplete inventory rather than a guess.
- Effective inputs are recorded through the observer `RecordingService`, so the
  authoritative capture source can verify the exact artifacts by generation identity.
- Publication proof is per conversation: each selected conversation gets its own
  frontier (backlog plus committed and ingested counts) from the public `flush_events`
  receipt and the actual ingested events. Surplus events in one conversation cannot
  certify another.

Review submission re-assesses through the same service, and the observer's
`PromotionService` independently verifies the policy, the assessment artifacts and the
required dimensions before an action exists. A cached `status=complete` summary string
never authorizes promotion, and evidence changed after the comparison blocks review.

Runs created before this format are shown as unproven under the strict policy; their
existing actions and decisions remain readable and immutable.

Review identity is run-qualified: `local-review:{run_id}:{generation}`. The exact
submission binding is persisted **before** the request leaves the process; a lost
acknowledgement is reconciled by fetching the same request identity and verifying it
against the stored action bytes. Historical runs keep their original stored request IDs.
A distinct provisioned `local-self-test-reviewer` principal supplies immutable
`decided_by` provenance for simulated decisions; the browser human reviewer is separate,
and replaying a decision with the opposite flag rewrites neither the decision nor its
provenance.

Recognized prior local authorization stores are upgraded by an explicit, versioned
application-profile provisioning migration that registers only this app's scoped
test identities, group and grants. Unknown stores are refused with a clear message and
no mutation.

## Review evidence

- `GET /api/runs/{run_id}/review` returns the exact authenticated `ActionDetail`
  (action, receipt, policy, evidence pins) plus the retained assurance assessment.
- `GET /api/runs/{run_id}/review/evidence/{artifact_id}` returns bounded, verified
  UTF-8 evidence.
- `GET /api/runs/{run_id}/review/download/{artifact_id}` returns exact retained
  bytes as an attachment for inspection; nothing is executed or extracted.
- `GET /runs/{run_id}/review` is a real local deep link, presented separately from
  the upstream receipt link. Upstream tokens never reach the browser.

The app's `ArtifactHost` overrides the observer's memory-only reader to authorize
and read the exact pinned bytes from the durable artifact store; proxying the
authorization URL alone still returns 409 for retained evidence.

Exports are reported honestly as `not_configured` with the real pending backlog;
no no-op sink is ever marked delivered. Authorization credentials are reused from a
bounded process-owned pool, keyed by their originating database, rotated when expiring,
and revoked in that same store on normal teardown; a failed retirement stays visible in
the retiring count instead of being forgotten. Pending retirements count against capacity;
new issuance stops when revocation cannot free a slot and retries cleanup on the next
admission. Process `active` includes unexpired retiring keys until their revocation is
confirmed. `failed` counts failed cleanup attempts cumulatively. Retained hashed rows and audit history
are reported separately from active credentials. Live model adapters constructed by
the app are closed in `finally` on success, rejection, cancellation and finalization
failure.

## Retained files

Each fresh `data/run-<id>/` contains:

- `summary.json`: states, identities, comparison and repository commit/source
  fingerprints (source hashes also cover siblings that are not Git checkouts).
- `inputs/`: source ZIPs for the three repositories, the actual local app's Python
  files and `binding.json` with the prompt, model options, schemas and empty
  skills/MCP declarations. Source archives exclude dotenv and credentials.
- `experiment/`: real observer database, artifact store, retained tool source Git
  repository, capture implementation and filesystem snapshot/provider state.
- `agents/<trial>/`: SDK database, raw final output, SDK events, measured usage,
  identity linkage and `outcome.json` for completed-work reconciliation.
- `authorization.db`: identities, grants, immutable human decision, claim and
  dispatch/reporting records. Test tokens are generated in memory, never displayed.
- `comparison.json` and, only after approval, `deployment.json`.

The fixture's original run manifest describes the captured extraction tool.
The additional `inputs/` binding and per-generation capture describe the live
SDK orchestration layered on it. Capture is complete only for this declared
scope; it is not a machine/VM snapshot and does not archive arbitrary host
environment variables, database services, secrets or process memory. The SDK's
content hook is best effort; a missing capture is not proof of completeness.

On Windows, nested fixture directories exceed CreateProcess's working-directory
limit. The app uses `GetShortPathNameW` for the already allocated process path,
without changing the stored ownership checks or mapping a drive. This volume
must support short filenames. Linux uses the original path.

## CLI and verification

```powershell
# Deterministic integration test, including an explicitly simulated local review:
.\local_testing\.venv\Scripts\python.exe -m local_testing run --offline --repetitions 2 --simulate-review

# Live inference; leave the review pending for the browser:
.\local_testing\.venv\Scripts\python.exe -m local_testing run --repetitions 2

# Retry/reconcile the exact retained review of an existing run (zero inference):
.\local_testing\.venv\Scripts\python.exe -m local_testing review-retry --run-id run-<id>

# Real HTTP smoke against the running server; default is offline:
.\local_testing\.venv\Scripts\python.exe -m local_testing.http_smoke --simulate-review

# Live HTTP smoke; leave its review pending:
.\local_testing\.venv\Scripts\python.exe -m local_testing.http_smoke --live

# Offline automated checks, no provider calls:
.\local_testing\.venv\Scripts\python.exe -m pytest local_testing/tests -q
```

The optional `--simulate-review` flag is an explicit **test-only** reviewer
decision, recorded as simulated. Browser decisions use the provisioned local
reviewer identity. This app is not a production login/identity provider. The
single-process JSON target and test evidence host are local adapters, not
distributed production execution enforcement or an untrusted-code sandbox.

Failed/interrupted work is retained without resetting stores or automatically
rerunning ambiguous model calls. The UI allows a fresh experiment with new
identities; it does not claim general process/checkpoint resumption. Completed
local effects are idempotent, and approval/reporting can be retried from retained
records. Recoverable review submission is explicit (`review_retryable`); missing
required evidence fails closed as `blocked`. Production providers still own their
full sandbox, runtime, secret, network and fenced-effect implementations.
