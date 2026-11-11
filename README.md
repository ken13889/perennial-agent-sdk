# Continuum Agent SDK

An importable asynchronous Python agent runtime with **VS Code-derived foreground
conversation compaction**, a permanent SQL transcript, and conversation-scoped
Qdrant BM25/dense retrieval. The application supplies Chat Completions and
Embeddings endpoints (local or hosted) and the execution callbacks or registered
handlers. Commands run through application code; the SDK has no built-in shell runner.

This is an independent Python adaptation of the relevant Copilot agent behavior,
not the official Copilot SDK or a port of the entire VS Code extension. The
summarization prompt and strategy are derived from the actual upstream source;
see [source provenance](docs/upstream.md), the vendored prompt, and MIT notices.

## What is implemented

- An autonomous tool-calling loop with four default tools: `search_history`,
  `read_history`, `run_command`, and `execute_skill`. External execution is supplied
  by application callbacks. Opt-in supervised execution adds registered tools/skills,
  agent-selected foreground/background calls, job management, and automatic handoff
  after a configurable 30 seconds. See [the execution API](docs/api.md#supervised-execution-foreground-and-background).
- Automatic **pause -> index -> summarize -> commit -> continue** compaction.
  Original system instructions and the latest complete tool round are retained;
  full summarization falls back to upstream-style simplified history.
- Permanent PostgreSQL transcripts, tool calls/results, local-model reasoning,
  summary attempts, summaries, execution journals, and durable status events.
  Message IDs are `1, 2, 3, ...` within each conversation.
- A single Qdrant collection: immediate native BM25 at compaction, asynchronous
  durable dense-embedding jobs, native reciprocal-rank fusion (RRF), strict
  conversation filters, and paginated original-history expansion.
- The newest 1,000 chunks per conversation by default. Eviction affects **only the
  searchable index**, never original messages or summaries.
- Concurrent independent conversations, renewable database leases/fencing,
  request idempotency, interrupted-run recovery, uncertain-side-effect handling,
  bounded retries, and resumable embedding jobs.
- Optional file-backed SQLite for development and offline tests. The supplied
  Docker Compose stacks and live integration tests use PostgreSQL.
- Per-conversation history-search controls: disable retrieval and indexing while
  keeping foreground compaction and the permanent SQL transcript.
- Bounded context-overflow recovery with separately learned agent and summary
  budgets, smaller tool previews, and an explicit pause when no request fits.
- **Distributed orchestration** for an [external scheduler](docs/orchestration.md): durable
  `suspend` / `resume` / `cancel`; blocking **asynchronous tools** whose executor answers
  later (`ToolPending` -> `waiting_tool` -> `submit_tool_result`), released from any worker;
  `before_tool` / `after_tool` / `on_tool_error` hooks with durable allow / deny / **defer**
  authorization; trusted execution identity passed to executors; lifecycle hooks; a durable
  external **signal** inbox with deduplication; a versioned, cursor-replayable event log
  (transactional outbox); structured per-attempt **usage records**; and an optional,
  dependency-free **OpenAI-compatible Responses** endpoint.

There is no manual compaction command, speculative/background summarization,
implicit skill registry, sandbox, local shell runner, or hidden MCP server. Skills
are supplied by your application. Their instructions are read on demand through
your command executor. An MCP-backed executor can be added without changing the
agent loop or adding more model-facing tools.

## Orchestrating agents from an external scheduler

The application supplies routing, sandboxing and authorization policy. The SDK
enforces hook decisions and exposes durable checkpoints for an external scheduler;
supervised background execution also has an internal scheduler. Workers sharing
the database must use matching configuration, tool/skill registrations and executors.
The following calls assume an open `agent` instance:

```python
from continuum_agent import ExecutionIdentity, ExternalSignal, ToolResult

result = await agent.run("conv-1", "Build the image.", identity=ExecutionIdentity(
    agent_id="coder-1", sandbox_id="sbx-9"))             # may return waiting_tool, suspended, ...

for item in await agent.list_runnable():                 # queued, worker died, signals pending
    await agent.resume(item.conversation_id)             # any worker; one runner per conversation

await agent.submit_tool_result("conv-1", execution_key=key, result=ToolResult("built"),
                               executor_ref=ref)         # idempotent; makes the run resumable
await agent.resolve_authorization("conv-1", request_id, "allow", decided_by="alice")
await agent.submit_signal("conv-1", ExternalSignal(event_id="e1", event_type="git.commit.created",
                                                    source="forgejo", payload={"sha": "9f2c1ab"}))
await agent.suspend("conv-1"); await agent.cancel("conv-1")
page = await agent.read_events("conv-1", after=cursor)   # replay with a saved cursor
```

An executor callback returns `ToolPending(external_job_id=...)` to say "accepted, answer later";
the foreground run returns `waiting_tool` and releases its worker while the external
executor owns the pending operation. Submit its result, then resume the run. See
[orchestration](docs/orchestration.md), [lifecycle](docs/lifecycle.md),
[tools and hooks](docs/tools.md), [events and signals](docs/events.md) and the six runnable
[examples](examples/orchestration/).

## Responses endpoint (optional)

`continuum_agent.responses` is an ASGI app: `POST /v1/responses`, `GET /v1/responses/{id}`,
`POST /v1/responses/{id}/cancel`, with `previous_response_id` continuing the same durable
conversation, `background: true`, mandatory authentication and per-principal isolation.
Client-supplied tools and streaming are refused; instructions are refused by default
(an explicit server setting can ignore them). See [docs/responses-api.md](docs/responses-api.md).

## Requirements

Python 3.12+ (CI tests 3.12 and 3.13), PostgreSQL (the supplied container uses 18)
or file-backed SQLite, Qdrant **1.20.0+**, a Chat Completions-compatible model
capable of function tools, and an Embeddings-compatible endpoint. Model servers
are not bundled with the SDK or its dependency Compose stack.
The chat and embedding endpoints can be different servers.

Disabling history search skips per-conversation indexing; the default SDK still
initializes and validates Qdrant at startup.

Qdrant 1.20 is required for **native BM25 scoring on a text payload index**. Earlier
full-text filtering is not an equivalent BM25 implementation. Startup rejects an
older server, a mismatched dense vector model/dimension, or an existing text index
without scoring.

## Start the dependencies

```sh
cp .env.example .env
# Edit model names, endpoint URLs, embedding dimensions, and database credentials.
docker compose up -d postgres qdrant
docker compose run --build --rm init
```

`init` creates the current SQL schema and initializes/validates the Qdrant collection.
It does not contact either model endpoint. Services use persistent named volumes
and bind database ports to localhost. Do not use the development password or
expose these unauthenticated development services to other machines.

This development build has no database upgrade path. An incompatible schema is
rejected; recreate the development database and initialize it again. The command
named `migrate` initializes a fresh database rather than upgrading an old schema.

Install the SDK in your application environment:

```sh
python -m pip install '.[postgres]'
# POSIX shell: Compose reads .env automatically, Python deliberately does not.
set -a
. ./.env
set +a
python -m continuum_agent.manage check
```

In PowerShell, use `Copy-Item .env.example .env` for the initial copy. After editing
the file, load its simple `KEY=value` assignments into the current process before
running Python:

```powershell
Get-Content .env | ForEach-Object {
    if ($_ -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$') {
        [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2], 'Process')
    }
}
python -m continuum_agent.manage check
```

The optional `probe-model` command makes real chat, embedding, and summary-format
requests, but executes no tools:

```sh
python -m continuum_agent.manage probe-model
```

For a containerized application, use `postgres:5432` and `qdrant:6333` on the Compose
network, not `127.0.0.1`. The optional worker's model URLs use `host.docker.internal`;
configure `CONTAINER_*_BASE_URL` for your deployment. On Linux the host model must
listen on an interface reachable from Docker's bridge; a loopback-only listener
will not be reachable through `host-gateway`.

## Import into your app

```python
from continuum_agent import AgentSDK, Event, RunResult, SDKConfig, ToolContext, ToolResult

async def run_command(arguments: dict, context: ToolContext) -> ToolResult:
    result = await your_sandbox.run_command(
        command=arguments["command"],
        cwd=arguments["cwd"],
        timeout=arguments["timeout_seconds"],
        idempotency_key=context.idempotency_key,
    )
    return ToolResult(content=result.output, is_error=result.exit_code != 0)

async def execute_skill(arguments: dict, context: ToolContext) -> dict:
    return await your_skill_executor.execute(
        skill=arguments["skill"],
        arguments=arguments["arguments"],
        idempotency_key=context.idempotency_key,
    )

async def on_event(event: Event) -> None:
    # Persisted before this optional observer is called. Keep observers lightweight.
    your_logger.info("agent_state", extra={"kind": event.kind, "data": event.data})

async def solve() -> RunResult:
    async with AgentSDK(
        SDKConfig.from_env(),
        run_command=run_command,
        execute_skill=execute_skill,
        on_event=on_event,
    ) as agent:
        result = await agent.run(
            "project-42", "Inspect the project and fix the failing tests.",
            request_id="stable-request-id-from-your-app",
        )
        # Inspect status: a durable run may pause or wait for external work.
        return result
```

`your_sandbox`, `your_skill_executor`, and `your_logger` are existing application
services, not SDK globals. [examples/imported_app.py](examples/imported_app.py)
provides a complete HTTP-callback example with environment configuration.

Keep an SDK instance open for the application lifetime instead of reopening it per
message. Many `agent.run(...)` calls for **different conversations** can run
concurrently. The same conversation admits one live runner. Your app must authorize
conversation IDs before invoking the SDK; IDs are not authentication credentials.

Pass `generation_hooks=GenerationHooks(...)` to add a pre-generation gate and
separate success/failure callbacks for future billing or application triggers.
They receive correlation IDs, request snapshots, timing, and response usage/errors,
including for summarization and context-recovery retries. See
[generation hooks](docs/api.md#generation-hooks) for the API and delivery semantics.

Chat generation does not retry transport failures (timeouts, dropped connections): the
server may have finished the completion, so a retry could generate and bill it twice.
HTTP 408/425/429/5xx responses still retry with backoff, and embeddings retain transport
retries. Re-enable them for a generation endpoint with
`EndpointConfig(retry_ambiguous_transport=True)`; see
[operations](docs/operations.md#failure-behavior).

### Optional history search

```python
result = await agent.run("batch-job-42", "Inspect this project.", history_search=False)
# Change the persisted setting explicitly for subsequent work:
await agent.reconfigure_history_search("batch-job-42", True)
```

With history search disabled, the conversation has no `search_history` or
`read_history` tools, and compaction skips chunking, BM25 writes and embedding jobs.
SQL messages and summaries are retained. Set `MEMORY_HISTORY_SEARCH=false` to
change the default for new conversations. Existing indexed chunks are not deleted
when disabling search, and enabling it does not backfill previously skipped history.
See [per-conversation history search](docs/api.md#per-conversation-history-search).

### Recovery and status

```python
status = await agent.status("project-42")
# status, active_run_id, runner_live, requires_resume, summary_until, memory counters

async for event in agent.events("project-42", after=last_event_id, follow=False):
    consume(event)

result = await agent.resume("project-42")  # Continue an interrupted/paused run.
```

Repeated `run` calls with the same conversation/request ID and identical input
return the completed result or resume the existing run. A different input with the
same request ID is rejected. A new request cannot overwrite an unfinished run.

If an external callback fails after execution might have started, the SDK raises
`RecoveryRequired` and records `needs_recovery`. It does **not** blindly retry the
command. Query your executor for the outcome and supply it with
`await agent.resolve_tool(conversation_id, error.execution_key, known_result)`,
then resume. Only set `idempotent_executors=frozenset({...})` when your backend
**durably deduplicates** each key and returns its original result. The SDK cannot
make arbitrary external effects exactly-once.

### Context sizing and reasoning

The default counter is deliberately conservative: serialized UTF-8 bytes plus
framing overhead, not a misleading universal characters/4 token estimate. It can
compact earlier than necessary. For efficient use of a real model window, install
`.[tokenizer]` and pass `HuggingFaceTokenCounter("/path/to/local/tokenizer")`, with
the **same chat template and template options** as your inference server. Tokenizers
are loaded locally only; remote tokenizer code is not trusted. A custom object
with `count(messages, tools=None) -> int` can also be supplied.

`context_window`, generation and summary output reserves, the safety margin,
compaction ratio, and tool-preview size are explicit `AgentConfig` fields.
Compaction triggers at 75% of the remaining input budget by default. An
oversized current request/retained round is not silently discarded. On overflow,
the SDK attempts bounded compaction, summary refinement and preview reduction,
tracking agent and summary capacity separately for the endpoint profile. If no
projection fits, the run returns `paused` with reason `context_configuration_required`.
Inspect its context diagnostics and adjust the model window, instructions or preview
size before resuming. Repeated empty or truncated generations also pause with
`model_stalled` or `output_budget_exhausted`. See [context overflow recovery](docs/api.md#context-overflow-recovery).

Local endpoint `reasoning_content` or string `reasoning` fields are persisted and
indexed separately. They are treated as historical hypotheses, not facts.
Reasoning replay into the inference request is off by default. Set
`replay_reasoning_field` only when required by your server's chat protocol. If a
model embeds thinking only in ordinary content tags, it remains preserved as
content; use a custom adapter to normalize it into a separate reasoning field.

### Embedding worker placement

By default, each SDK starts two async embedding workers. They share durable jobs;
multiple processes are supported. For a separate Docker worker, set
`EMBEDDING_WORKERS=0` in the application environment and run:

```sh
docker compose --profile worker up -d --build
```

The worker service uses `WORKER_SERVICE_CONCURRENCY`, default 2. Compaction itself
is **always synchronous foreground work**; only dense indexing runs in background.
BM25 is committed before summary publication. A failed embedding server therefore
does not prevent lexical history retrieval.

## Tests

```sh
python -m pip install -e '.[test,dev]'
python -m pytest -q -m 'not integration' --cov=continuum_agent --cov-fail-under=85
python -m ruff check src tests examples
python -m mypy src/continuum_agent
python -m compileall -q src examples
# the Responses tests use the official `openai` client and a live `uvicorn` (both in the test extra)

# Separate ephemeral PostgreSQL/Qdrant containers; mandatory live integration tests.
docker compose -f compose.test.yaml up --build --abort-on-container-exit --exit-code-from tests
docker compose -f compose.test.yaml down --volumes --remove-orphans
```

These commands match the offline checks in [CI](.github/workflows/tests.yml).
CI also validates an installed wheel outside the checkout and runs the Compose
integration stack. See [docs/status.md](docs/status.md) for verification workflows and the
scope of historical reports. HTTP mock
tests are not evidence of a running Qdrant or inference server. The live integration
suite uses real PostgreSQL/Qdrant but a deterministic test embedder, so it does not
measure learned semantic quality.

## Release tooling and local labs

`python scripts/build_release.py` builds a wheel in `dist/` and writes
`RELEASE_MANIFEST.json` with the artifact hash and source identity. It requires a
clean working tree unless `--allow-dirty` is supplied. See
[release evidence](docs/status.md#verified-in-this-checkout) and
[the installed-wheel smoke check](scripts/wheel_smoke.py).

[local-test-lab/](local-test-lab/README.md) is a separate disposable coding and
compaction test environment with a dashboard, model gateway and workspace. Its
launcher supports local or hosted chat endpoints. [lab/](lab/README.md) contains
machine-specific model benchmarks, image tooling and schema experiments. These
directories and the root MiniCPM launcher are outside the installed SDK and its
supported release interface.

## Documentation and layout

[Current status](docs/status.md) says what this checkout actually verified.
[Architecture](docs/architecture.md) explains storage, compaction, and crash behavior.
[Operations](docs/operations.md) covers recovery, scaling, configuration, and backups.
[API](docs/api.md) documents the SDK and its tool surface.
[Orchestration](docs/orchestration.md), [lifecycle](docs/lifecycle.md),
[tools/hooks/usage](docs/tools.md), [events/signals](docs/events.md) and the
[Responses endpoint](docs/responses-api.md) document the distributed-execution layer.
[Upstream provenance](docs/upstream.md) maps the Python implementation to Copilot.
The model-facing JSON schemas are also exported in [docs/tool-schemas.json](docs/tool-schemas.json).

`src/continuum_agent/` contains the SDK; `tests/` contains the offline and live
integration suites; `examples/` contains application integration; `vendor/vscode/`
contains the source-derived prompt, its hash manifest, and Microsoft's MIT license.
