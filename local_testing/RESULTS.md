# Local integration results — 2026-11-16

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
