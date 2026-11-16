# Second-round findings fixes - 2026-11-16

N1 credential retirement/capacity and N2 public error messages are fixed. New regressions: **10 passed**. Full local app suite, including those regressions: **53 passed** in 208.02 seconds. Ruff is clean. See `../docs/audits/2026-11-16-round2-fixes.md` for the actual-bug/expected-behavior disposition and limits. No SDK, observer or authorization core code, schema or distribution version changed.

# Latest acceptance ? 2026-11-16

The final remediation is accepted for continued offline testing. Combined app/publication: **52 passed**; retained-boundary regressions: **17 passed**; clean installed-wheel app: **38 passed**. Observer Linux: **227 passed, 7 skipped**, plus **4 PostgreSQL**; authorization installed wheel: **218 passed, 5 skipped**, then **5 joint** and **2 PostgreSQL** checks passed. See `../docs/audits/2026-11-16-final-remediation.md` for exact evidence and limits. SDK 0.1.1, observer 0.1.3, authorization 1.2.3, contracts 1.2.0.

Earlier sections below are historical.

# Local integration results — 2026-11-16

## Recheck remediation results (R1–R7)

Implemented and verified offline. Live model acceptance and PostgreSQL gates were **not**
rerun in this pass.

| Check | Actual result |
|---|---|
| SDK offline suite | **889 passed, 76 deselected** (service-dependent integration tests) |
| SDK Ruff + mypy | Ruff passed; mypy `Success: no issues found in 45 source files` |
| Lab offline suite | **26 passed** (`local_testing/tests`) |
| R1 assurance join | App no longer defines policy/assessment models; the observer `AssuranceService` binds before scheduling and `compare` reports `policy_declared=True`, `complete/complete/complete` with 8 expected = 8 captured attempts |
| R1 tamper | Missing capture, deleted capture records, corrupt capture bytes and removed ingested events block review; no action and no effect |
| R2 ownership | A live unexpired lease survives a second instance; expiry recovery bumps the fence and rejects the stale token; renewal keeps a long operation alive |
| R3 schema | Future version 999, partial schema, tampered checksum and legacy-v1 upgrade all verified with before/after byte comparison for rejected stores |
| R4 flush bound | Paused authorization, initial/final snapshot and publisher all return within deadline + cleanup; cancellation propagates; `confirmed=False` instead of a stale `drained`; one bounded aggregate observation |
| R5 reconciliation | Denial survives a retry; approval/lost-receipt retry stays `succeeded` with zero new inference and one physical effect; submission binding conflicts are rejected |
| R6 provisioning | A copy with the new reviewer identities removed is provisioned through authorized service APIs; the approved decision and its retained effect are unchanged |
| R7 credentials | Reuse across stack opens, origin-qualified retirement, honest active/cached/retiring/revoked counts |

Coverage limits: no live provider call, no PostgreSQL gate, no clean installed-wheel join
were performed in this pass. Historical live scores below remain historical and are not
rewritten.

## Remediation results (findings F1–F9, A10)

Implemented and verified offline; live model acceptance was **not** rerun in this pass.
The historical live run below remains valid for its original scope and is not rewritten.

| Check | Actual result |
|---|---|
| SDK offline suite | **884 passed, 76 skipped** (skips require a PostgreSQL/S3 endpoint) |
| SDK Ruff + mypy | Ruff passed; mypy `Success: no issues found in 45 source files` |
| Lab offline suite | **17 passed** (`local_testing/tests`) |
| New SDK publication tests | **9 passed** (`tests/test_event_publication.py`) |
| Durable event publication | `event_publication_status` / `flush_events` publish settled outbox rows, respect claim fencing, and report `drained`/`pending`/`delayed`/`deadline`/`batch_limit`/`publication_error` |
| Strict assurance | Missing/duplicate/unexpected generation identities and undrained publication mark a trial `incomplete` and block review, retaining scores |
| Review recovery | `POST /api/runs/{run_id}/review` reuses the exact request identity and performs zero inference |
| Immutable provenance | Self-test and human decisions carry distinct `decided_by`; replay does not rewrite either |
| Evidence | Run-qualified detail, bounded text and byte-exact download verified against the durable artifact store |
| Exports | Reported `not_configured` with real pending backlog; never marked delivered |
| Credentials | Bounded process pool reuses keys across stack opens; active/expired/revoked counts exposed |
| Model adapters | App-constructed adapters closed on every path (asserted with instrumented scripted models) |

Coverage limits: PostgreSQL-only integration tests and real provider calls were not run.
The lab has no exporter configured, so export delivery is intentionally untested here.


## Live result retained for browser review

The app is available at **http://127.0.0.1:8768** while the launched local server
is running. Select run **`run-6d9ae0c019fc`** (the latest live run).

| Check | Actual result |
|---|---|
| Model | `gpt-6-luna`, real configured OpenAI endpoint |
| SDK adapter | Chat Completions, explicit `reasoning_effort=none`, non-streaming |
| Independent trials | **8**, with two concurrent trial environments |
| Physical model calls recorded | **16** |
| Baseline exact-output correctness | **50%** |
| Candidate exact-output correctness | **100%** |
| Protected observer comparison | Eligible for review |
| Effective generation-input captures | **16** |
| Committed SDK events ingested | **104** |
| Trusted purpose labels | All retained purpose records are `evaluation_trial` |
| Captured filesystem snapshots | **1**, independently restored for the trials |
| Current authorization state | **Pending**; no review deadline |
| Local publication | **Absent**, awaiting your browser approval |
| API key found in retained local run files | **0 occurrences** in a read-only scan |

The baseline contains the documented deliberately injected extraction bug. These
scores verify the control flow; they are not a claim of discovered real-world
improvement or statistical significance.

Evidence is under `data/run-6d9ae0c019fc/`: summary, comparison, effective input
artifacts, SDK traces/stores, observer/authorization stores, source archives and
dependency inventory. These local files are ignored by Git.

## Other successful verification

- Earlier live CLI run **`run-44f82b7c218d`**: eight trials, sixteen model calls,
  50% baseline / 100% candidate, explicitly simulated local review, successful
  authorization dispatch/report and **one** retained physical file effect after
  a duplicate dispatch. This run predates the final source-archive enhancement;
  use the latest live run for the complete retained input bundle.
- Real HTTP offline run **`run-c69064e87696`**: eight trials, sixteen scripted
  SDK generations, eligible comparison, explicitly simulated test review and
  successful local publication through the running app's HTTP endpoints.
- Automated offline acceptance: **3 passed**. Tests cover independent trial
  identities, exact evaluation, actual effective-input/event retention, separate
  service instances across approval retries, no duplicate file effect, immutable
  decisions, denial preventing publication, and HTTP token/origin/path controls.
  See `test-results.xml` and the source under `tests/`.
- Ruff: passed for the complete `local_testing` Python implementation.
- Browser JavaScript: Node syntax check passed.
- `setup.ps1`: executed successfully; dependency check reports all **50**
  packages compatible in the application's separate virtual environment.
- A browser automation surface was not available in this session. Page delivery
  and application behavior were checked through real HTTP; visual browser
  rendering was not inspected.

## Configuration issue found and handled

The configured model initially rejected function tools in Chat Completions with
its default reasoning mode. Its actual HTTP 400 response instructed using the
Responses API or `reasoning_effort=none`. The local app now explicitly uses the
latter for this bounded serialization task. Failed diagnostic runs are retained
as failed; they were not rewritten as successful trials. One additional small
direct provider diagnostic request confirmed endpoint availability. No model API
key was printed or copied into an input manifest.

## Boundaries

No existing SDK database, source file in the three libraries, production resource
or external notification was modified. The app uses explicit SQLite test mode,
allowlisted local source fixtures, synthetic documents and a local JSON target.
The live call is real inference; the test evidence/permission host and file
target are local demonstration adapters. Production sandbox enforcement,
arbitrary-code optimization, remote MCP/Opik/S3 services and GEPA search are not
part of this application test.
