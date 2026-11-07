# Delivery validation report

## Executed in the delivery environment

**175 tests passed; 3 live-service integration tests skipped.**

The full local run uses actual file-backed SQLite transactions, the real async
SDK, and scripted model/index/embedding test doubles where external services would
otherwise be required. HTTP contract tests exercise the real HTTP adapters through
`httpx.MockTransport`. The script-generated vectors are not a learned embedding
model and are not represented as semantic-quality measurements.

**94% combined statement/branch coverage** of the core SDK (rounded). Detailed
counts are in `reports/coverage.json` and `reports/environment.json`; line-level
coverage is in `reports/test-output.txt`. The operational management CLI is
excluded from this reported core coverage. Optional local Hugging Face tokenizer
loading was not exercised against real tokenizer files.

Executed command:

```sh
PYTHONPATH=src python -m pytest -q --disable-warnings \
  --cov=continuum_agent --cov-report=term-missing \
  --cov-report=json:reports/coverage.json --junitxml=reports/junit.xml
```

Test coverage includes source-prompt snapshot integrity; eight-section summary
validation; preserving complete recent tool rounds; full/simple fallback; automatic
foreground compaction; refusal to publish bad summaries; archival before summary
commitment; original reasoning persistence; original-history pagination; retention
without transcript deletion; conversation isolation; BM25-first availability;
async embedding retries, restart, cancellation, and dead letters; generation
fencing; stale embedding/eviction races; collection/profile compatibility;
reconciliation; concurrent message IDs and 25 concurrent conversations; lease
renewal/loss; tool validation; external-effect uncertainty; callback timeout;
idempotent recovery; request replay; persisted events; protocol validation; context
overflow handling; configuration; exported schemas; and distribution invariants.

Other executed checks:

- `python -m compileall -q src tests examples`.
- Wheel build using the installed setuptools backend, without network downloads.
- Wheel installation into a separate target directory and import from that target.
- A wheel-based SDK smoke run: external callback delegation, four persisted
  messages, completion, and duplicate-request replay without repeating the callback.
- Verification that wheel Python/prompt payloads match the source tree and that
  both project and Microsoft MIT notices are included.
- TOML/Compose YAML syntax checks and AST verification that the SDK contains no
  built-in subprocess/shell executor or `parse_args()` calls.

The final archive is additionally extracted into a clean directory and the test
suite is rerun there; its result is recorded in `reports/archive-verification.txt`.

## Explicitly not executed here

The environment does **not** provide a Docker executable/daemon, a PostgreSQL
server/psycopg installation, or a running Qdrant/model service. Its package registry
and external network are not reachable from the code-execution container.
Accordingly, Docker image builds, actual PostgreSQL transactions, native Qdrant
BM25/RRF execution, and inference against the user's local model could not be run.
HTTP mocks and PostgreSQL SQL-compilation checks are not substitutes for those
live tests. No claim is made that images were built or that a real model was tested.
Ruff and mypy were not installed and were not run.

## Included live verification

`tests/integration/test_live_services.py` contains three real-service tests:

1. Native Qdrant BM25 followed by real RRF/vector queries, tenant filtering, capped
   retention, and permanent transcript expansion.
2. Multiple PostgreSQL Store connections, lease contention, sequential IDs, and
   disjoint `SKIP LOCKED` embedding-job claims.
3. An end-to-end SDK run against PostgreSQL/Qdrant with source-derived compaction,
   restart, and request replay. Inference is deterministic/scripted for this test.

The dedicated test stack uses PostgreSQL 18 and Qdrant 1.20.0, ephemeral storage,
and no host database ports. `REQUIRE_INTEGRATION=1` makes missing URLs a test failure,
not a silent skip. The fixture uses unique collection/conversation namespaces and
cleans only its own records. Use disposable services for integration testing.

```sh
docker compose -f compose.test.yaml up --build --abort-on-container-exit --exit-code-from tests
docker compose -f compose.test.yaml down --volumes --remove-orphans
```

The GitHub Actions workflow runs the offline suite on Python 3.12 and 3.13 and the
containerized live suite separately. The workflow is supplied, not claimed to
have been run on GitHub in this environment.

For acceptance against the actual local model, configure the endpoints and run
`python -m continuum_agent.manage probe-model`, then execute a representative
application task through your real executor callbacks. The probe validates chat,
embedding dimensionality, and the upstream summary format; it runs no commands.
