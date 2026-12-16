# Perennial Agent SDK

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

**Agent loop and memory**

- An autonomous tool-calling loop with five built-in tools: `search_history`,
  `read_history`, `read_tool_result`, `run_command`, and `execute_skill`. External execution is supplied
  by application callbacks. Opt-in supervised execution adds registered tools/skills,
  agent-selected foreground/background calls, job management, and automatic handoff
  after a configurable 30 seconds. See [the execution API](docs/api.md#supervised-execution-foreground-and-background).
- Parallel tool rounds: tools declared `parallel_safe` run concurrently with their
  neighbours in one model response while replies are still committed in call order.
  Every call is journaled before dispatch, a failure never cancels a sibling, and a
  resumed run commits finished external results from their durable job rows. Capacity
  is per conversation; there is no database-wide running cap.
- Files of any type: an owner-scoped registry with local or S3 storage selected only
  by the deployment environment. Images, PDFs and text are recognised by content;
  everything else is stored and described, never sent to the model as bytes. An
  optional `attachment_handler` can return what the model should be told (for example
  a sandbox path). The SDK never fetches URLs. See [attachments](docs/attachments.md).
- Automatic **pause -> index -> summarize -> commit -> continue** compaction.
  Original system instructions and the latest complete tool round are retained;
  full summarization falls back to upstream-style simplified history.
- Permanent transcripts, tool calls/results, local-model reasoning, summary attempts,
  summaries, execution journals, and durable status events. Message IDs are
  `1, 2, 3, ...` within each conversation.
- A single Qdrant collection: immediate native BM25 at compaction, asynchronous
  durable dense-embedding jobs, native reciprocal-rank fusion (RRF), strict
  conversation filters, and paginated original-history expansion. The newest 1,000
  chunks per conversation are indexed by default; eviction affects **only the
  searchable index**, never original messages or summaries.
- Per-conversation history-search controls: disable retrieval and indexing while
  keeping foreground compaction and the permanent SQL transcript.
- Bounded context-overflow recovery with separately learned agent and summary
  budgets, smaller tool previews, and an explicit pause when no request fits.

**Durability and isolation**

- Immutable conversation ownership. User-facing calls go through
  `agent.as_owner(owner_id)`, which checks the owner on every access; trusted
  infrastructure uses `agent.as_system()`.
- Concurrent independent conversations, renewable database leases/fencing, request
  idempotency, interrupted-run recovery, uncertain-side-effect handling, bounded
  retries, and resumable embedding jobs.
- Durable generation deferral: a pre-generation hook (for example a credit check) can
  refuse a generation, and the run waits and retries with backoff across restarts
  instead of failing or holding a worker.
- Conversation deletion, and shared-history branching at a complete tool-round
  boundary: a branch stores nothing of its parent's history and reads it through the
  lineage.
- PostgreSQL for production; optional file-backed SQLite for development and offline
  tests.

**Model endpoints**

- OpenAI-compatible model adapters: streamed `chat/completions` (default) and
  non-streaming `responses`. First-token and idle-stall detection apply to chat;
  connect-phase failures retry; failures after the request was sent are never retried
  silently. `EndpointConfig(api_style="responses")` lets a reasoning model keep its
  reasoning effort (`extra_body={"reasoning": {"effort": "low"}}`) while still using
  function tools, which some models refuse on `/chat/completions`. See
  [the API notes](docs/api.md).
- `EndpointConfig(api_style="claude_code")`: the Claude Code CLI with your own Claude
  subscription, for personal use. Perennial keeps the transcript, its compaction and
  durable tool execution; Claude sessions are a resumable cache of it, and only the
  request's tools are visible. See [the Claude Code backend](docs/claude-code.md).
- Ordered endpoint failover with per-endpoint circuit breakers, used only when the
  failed endpoint certainly did not generate.
- Optional per-endpoint admission queues backed by Redis, with adaptive rate limits,
  live queue position and ETA, and queue statistics for dashboards.

**Storage tiers**

- Optional cold storage: summarized history and events older than a configurable age
  move to compressed, checksum-verified immutable segments and remain readable
  transparently.

**Orchestration and operations**

- **Distributed orchestration** for an [external scheduler](docs/orchestration.md): durable
  `suspend` / `resume` / `cancel`; blocking **asynchronous tools** whose executor answers
  later (`ToolPending` -> `waiting_tool` -> `submit_tool_result`), released from any worker;
  `before_tool` / `after_tool` / `on_tool_error` hooks with durable allow / deny / **defer**
  authorization; trusted execution identity passed to executors; lifecycle hooks; a durable
  external **signal** inbox with deduplication; a versioned, cursor-replayable event log
  (transactional outbox); structured per-attempt **usage records**; and an optional
  **OpenAI-compatible Responses** endpoint (plain ASGI, no bundled server; only the
  `/v1/files` upload route needs the `responses` extra's multipart parser).
- Push-assisted event watching: PostgreSQL notifications wake followers across
  processes, while the durable cursor query remains authoritative.
- Optional OpenTelemetry spans and metrics, and operator commands for stuck runs,
  queues, archives, and conversation deletion.

**Multimodal timelines and realtime calls** ([design](docs/multimodal-conversations.md))

- Timelines: one chronological, owner-scoped record per conversation. Its beats hold text,
  audio, image, file and data parts. Appends are idempotent by `client_ref`. Delta sync
  uses a revision cursor, and every read is keyset-paginated. Media are SDK file ids or
  host URIs; bytes never enter the timeline tables.
- Derivations as a durable queue: voice transcripts, image descriptions, short and
  detailed call summaries, and a rolling briefing. A leased `DerivationWorker` runs
  host-registered producers with bounded retries.
- Model cards and projections: each reader gets the timeline within its modalities,
  image limit and context budget, with the briefing in place of older beats.
- Realtime calls: `OpenAIRealtimeSession` (OpenAI Realtime dialect, for example LFM3 on
  llama.cpp or a remote service) and `RealtimeCall`, which records turns as a session,
  takes screenshots mid-call and delegates work with effects to an ordinary run.

There is no manual compaction command, speculative/background summarization of the LLM
transcript,
implicit skill registry, sandbox, local shell runner, or hidden MCP server. Skills
are supplied by your application. Their instructions are read on demand through
your command executor. An MCP-backed executor can be added without changing the
agent loop or adding more model-facing tools.

## Requirements

Python 3.12+ (CI tests 3.12 and 3.13), PostgreSQL (the supplied container uses 18)
or file-backed SQLite, Qdrant **1.20.0+**, a Chat Completions-compatible model
capable of function tools, and an Embeddings-compatible endpoint. Model servers
are not bundled with the SDK or its dependency Compose stack.
The chat and embedding endpoints can be different servers. The same server may expose
both `/chat/completions` and `/responses`; choose per endpoint with
`EndpointConfig(api_style=...)` or `MODEL_API_STYLE`.

Optional features add their own requirements only when enabled:

| Feature | Extra | Additional service |
| --- | --- | --- |
| PostgreSQL driver | `postgres` | PostgreSQL |
| Exact token counting | `tokenizer` | none |
| Admission queues | `admission` | Redis |
| Telemetry export | `otel` | your OpenTelemetry exporter |
| Serving the Responses endpoint | `responses` | none |
| S3/MinIO file storage | `s3` | S3 or MinIO |

`responses` adds the multipart parser the `/v1/files` upload route needs. `s3` is only
required when `PERENNIAL_ATTACHMENTS_BACKEND=s3`; the default `local` backend needs no
extra. The `admission` extra depends on `essential-rate-limiter` 0.3 or later; install that
package from its repository when your package index does not provide it. Cold
archival needs no extra: its built-in store writes to a local directory.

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

`migrate` initializes an empty database at schema revision 24, validates an already-current
database, and upgrades revisions 22 and 23 in place (one transaction; a failure changes nothing).
After an upgrade, adopt each conversation with its original registration. See [schema setup](docs/sdk-upgrades.md#schema-setup-and-deployment).

Large tool results use the environment-selected attachment blob backend and remain readable
through `read_tool_result`, even with history search disabled. `google-re2` is a mandatory
runtime dependency. Use glibc-based Linux images; Alpine Python images are unsupported
because the dependency does not publish musllinux wheels.

Install the SDK in your application environment:

```sh
python -m pip install '.[postgres]'
# POSIX shell: Compose reads .env automatically, Python deliberately does not.
set -a
. ./.env
set +a
python -m perennial_agent.manage check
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
python -m perennial_agent.manage check
```

The optional `probe-model` command makes real chat, embedding, and summary-format
requests, but executes no tools:

```sh
python -m perennial_agent.manage probe-model
```

For a containerized application, use `postgres:5432` and `qdrant:6333` on the Compose
network, not `127.0.0.1`. The optional worker's model URLs use `host.docker.internal`;
configure `CONTAINER_*_BASE_URL` for your deployment. On Linux the host model must
listen on an interface reachable from Docker's bridge; a loopback-only listener
will not be reachable through `host-gateway`.

## Import into your app

```python
from perennial_agent import AgentSDK, Event, RunResult, SDKConfig, ToolContext, ToolResult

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

async def solve(owner_id: str) -> RunResult:
    async with AgentSDK(
        SDKConfig.from_env(),
        run_command=run_command,
        execute_skill=execute_skill,
        on_event=on_event,
    ) as agent:
        user = agent.as_owner(owner_id)
        result = await user.run(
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
message. Many `run(...)` calls for **different conversations** can run concurrently.
The same conversation admits one live runner.

### Owners and scopes

`AgentSDK` itself exposes no conversation methods. Every conversation call goes
through one of two scopes:

```python
user = agent.as_owner(owner_id)   # acting for an authenticated user
system = agent.as_system()        # trusted infrastructure: schedulers, operators
```

- A conversation records its owner when it is created, and the owner never changes.
- Every `as_owner` method checks ownership first. A conversation that belongs to
  someone else is indistinguishable from one that does not exist: both raise
  `UnknownConversation`.
- `as_system` performs no ownership check. Use it only where no user is involved,
  such as a scheduler resuming what `list_runnable()` returned. Creating a
  conversation through it requires an explicit `owner_id=`.
- `user.list_conversations()` returns that owner's conversations, newest first.
- Tool executors, hooks and generation hooks receive the conversation's `owner_id`.

The SDK trusts the `owner_id` the host passes. Take it from your authenticated
session, never from a request body or from model output.

### Generation hooks and credit gates

Pass `generation_hooks=GenerationHooks(...)` to add a pre-generation gate and separate
success/failure callbacks. Hooks receive correlation IDs, the owner, request
snapshots, timing, and response usage/errors, including for summarization and
context-recovery retries.

A gate that cannot allow a generation yet raises `GenerationDeferred`. The run pauses
with reason `awaiting_generation_gate`, releases its worker, and retries with durable
exponential backoff (5 seconds doubling to 5 minutes by default) until the gate allows
it:

```python
from perennial_agent import GenerationDeferred, GenerationHooks

async def check_credit(request) -> None:
    if not await billing.has_credit(request.owner_id):
        raise GenerationDeferred("insufficient_credit", retry_after_seconds=60)

# AgentSDK(..., generation_hooks=GenerationHooks(before_generation=check_credit))
```

`billing` is your service. The deferral reason is a short machine label that appears
in events, so it must not carry free text. Calling `resume(conversation_id)` retries
immediately, for example right after the user refills. A hook that fails for any
other reason is retried the same way, because a failed hook never reached the model.
See [generation hooks](docs/api.md#generation-hooks).

### Model endpoints: streaming, retries and failover

Chat completions are streamed by default and assembled into one completion; token
deltas are not exposed. A stalled stream is detected by
`stream_idle_timeout_seconds`. `first_token_timeout_seconds` is `None` by default so a
local model may spend longer than a minute evaluating a large prompt, and for a
streamed request `timeout_seconds` bounds only the wait for the first chunk, not the
whole answer; set `max_generation_seconds` for an optional total cap. Set
`EndpointConfig(stream=False)` for a server that cannot stream tool calls.

Retries follow one rule: never repeat a request that may already have generated.

- Connection failures retry, because the request was never sent.
- HTTP 408/425/429/5xx responses retry with backoff.
- A failure after the request was sent (timeout, dropped stream) is not retried: the
  server may have finished the completion, and a retry could generate and bill it
  twice. Re-enable with `EndpointConfig(retry_ambiguous_transport=True)`. Embeddings
  always retry.

`SDKConfig.model_fallbacks` lists further endpoints to try in order. The SDK moves to
the next one only when the current endpoint certainly did not generate, and skips an
endpoint that keeps failing until its cool-down passes. When no endpoint is
available the run waits and retries instead of failing. See
[operations](docs/operations.md#failure-behavior).

### Admission queues

Install the `admission` extra and set `SDKConfig.admission.redis_url` (or
`ADMISSION_REDIS_URL`) to queue requests per endpoint across all workers. Each
endpoint and model has its own queue; set `EndpointConfig(queue_key=...)` to share or
split queues. Leave `rpm`, `tpm` and `rpd` unset to let the limiter learn the
provider's limits from its responses, or set them when you know the limits.

- A request that must wait emits `model.queue.entered` and `model.queue.admitted`.
- While waiting, `status(conversation_id)` reports the live position and ETA, and an
  optional `on_queue_update` observer receives position changes. Live positions are
  kept in memory and are not written to the database.
- `agent.queue_stats()` returns depth, running count, ETA, throughput and the learned
  rate for every queue, from any process.
- A wait longer than `busy_threshold_seconds` becomes a durable deferral, so a long
  queue never holds a worker.
- Queues are **fair between owners** by default: round-robin across owners and FIFO
  within one, so an owner with ten queued generations does not put a new owner
  eleventh. Owner IDs are hashed before they reach Redis. Set
  `AdmissionConfig(fair_by_owner=False)` for plain arrival order.

Redis is a required service while admission is enabled: if it is unreachable,
generations wait rather than reach the provider ungated. See
[admission](docs/admission.md).

### Optional history search

```python
result = await user.run("batch-job-42", "Inspect this project.", history_search=False)
# Change the persisted setting explicitly for subsequent work:
await user.reconfigure_history_search("batch-job-42", True)
```

With history search disabled, the conversation has no `search_history` or
`read_history` tools, and compaction skips chunking, BM25 writes and embedding jobs.
SQL messages and summaries are retained. Set `MEMORY_HISTORY_SEARCH=false` to
change the default for new conversations. Existing indexed chunks are not deleted
when disabling search, and enabling it does not backfill previously skipped history.
See [per-conversation history search](docs/api.md#per-conversation-history-search).

### Recovery and status

```python
status = await user.status("project-42")
# status, active_run_id, runner_live, requires_resume, summary_until, memory counters

async for event in user.events("project-42", after=last_event_id, follow=False):
    consume(event)

result = await user.resume("project-42")  # Continue an interrupted/paused run.
```

Repeated `run` calls with the same conversation/request ID and identical input
return the completed result or resume the existing run. A different input with the
same request ID is rejected. A new request cannot overwrite an unfinished run.

If an external callback fails after execution might have started, the SDK raises
`RecoveryRequired` and records `needs_recovery`. It does **not** blindly retry the
command. Query your executor for the outcome and supply it with
`await user.resolve_tool(conversation_id, error.execution_key, known_result)`,
then resume. Only set `idempotent_executors=frozenset({...})` when your backend
**durably deduplicates** each key and returns its original result. The SDK cannot
make arbitrary external effects exactly-once.

### Usage limits and restarts: what you can do

In Python, `sdk` is a started `AgentSDK`. The shell commands apply to the
[Claude Code backend](docs/claude-code.md).

| To | Do this |
| --- | --- |
| Install the Claude Code backend | `pip install "perennial-agent-sdk[claude-code]"` |
| Sign in (once per user) | `python -m perennial_agent.manage claude-code login` |
| Check the account and plan | `python -m perennial_agent.manage claude-code status` |
| List runs stopped by the plan's usage limit | `await sdk.as_system().list_runs(reason="awaiting_usage_limit")` |
| Resume them now, after resetting the limit by hand | `await sdk.as_system().retry_usage_limited()` |
| Lift the limit hold from a shell | `python -m perennial_agent.manage claude-code retry [--account ID]` |
| Add another subscription of your own | `python -m perennial_agent.manage claude-code add "Second plan"` |
| Sign that account in | `python -m perennial_agent.manage claude-code login --account second-plan` |
| See each account's limit and usage | `python -m perennial_agent.manage claude-code accounts` |
| Manage accounts in a browser, with usage bars and notifications | `python -m perennial_agent.manage claude-code serve` ([API and component](docs/claude-code.md#accounts-page-api-and-notifications)) |
| Stop or resume using an account | `python -m perennial_agent.manage claude-code disable ID` (or `enable`, `remove`) |
| Check for an early lift more or less often | `ClaudeCodeSettings(limit_probe_seconds=900)` (seconds, at least 60) |
| Allow pay-as-you-go usage (off by default) | `ClaudeCodeSettings(allow_overage=True)` |
| Resume what a crash or restart left behind | `await sdk.as_system().resume_unfinished()` |
| Resume one conversation | `await user.resume("project-42")` |

- **Without doing anything**, a run that reaches the limit waits, one request is let through
  every 15 minutes, and all waiting runs resume once it succeeds. Nothing is given up.
- **After a restart**, waiting runs wake by themselves, but runs that were executing need
  `resume_unfinished()`. It reports runs that need a person (`needs_recovery`, `failed`)
  without resuming them.
- **`resume()` respects the usage-limit hold.** After a manual reset use
  `retry_usage_limited()`. The shell command takes effect within
  `limit_probe_seconds`.
- **Pay-as-you-go:** the SDK learns that it was used only from a reply, so one request per
  limit window can still be billed. To rule out charges, also turn extra usage off in your
  Claude account.

Details: [usage limits](docs/claude-code.md#when-the-plans-limit-is-reached) and
[restarts](docs/lifecycle.md#after-a-restart-or-crash).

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
size before resuming. Repeated empty, truncated, filtered or over-sized generations
also pause with `model_stalled` or `output_budget_exhausted`. See
[context overflow recovery](docs/api.md#context-overflow-recovery).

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

### Cold storage for old history

Cold archival is on by default. Configure it with `SDKConfig.archive`
(`ARCHIVE_ENABLED`, `ARCHIVE_DIRECTORY`, `ARCHIVE_COLD_AFTER_DAYS`), or inject an
`ArchiveStore` for object storage.

- Only history the **second-last summary** covers is archived. What only the current
  summary covers, and everything after it, stays in the database: a host still shows it
  right after a compaction, a refinement of the current summary reads it back, and
  resuming an old conversation loads nothing from the archive.
- The run detail moves (tool calls, results, reasoning), and so does the text of the
  beats the user saw. A beat keeps its row and parts (file descriptors, steps), and
  every timeline read (`beats`, `beat`, `window`, `changes`, `transcript`) brings its
  text back from the archive. Text search covers hot text only; the summaries and
  derivations cover what is archived.
- A summarized stretch becomes eligible once its newest message is older than
  `cold_after_days` (30 by default). Each stretch ages on its own: after a resumed
  conversation is summarized again, the new stretch gets a full period before it
  moves.
- Archived history is written as compressed, checksum-verified immutable segments and
  removed from the database. `read_history`, search-hit expansion and event replay
  read through to it transparently.
- A missing or corrupt segment raises `ArchiveUnavailable`; history is never returned
  silently shortened.

Segments are not encrypted. Give the archive location the same access control and
at-rest encryption as the database, and include it in backups. See
[archive storage](docs/operations.md#archive-storage).

### Deleting and branching conversations

```python
branch = await user.fork_conversation("project-42", "project-42-branch")
await user.delete_conversation("project-42-branch")
```

A branch references history at a complete tool-round boundary instead of copying it.
It keeps the same owner, starts its own event sequence and search index, and continues
independently; inherited messages carry no run ID. It references the parent's newest
summary at or before the branch point, and the parent's note for an inherited file.
Branching takes no parent run lease, so a parent with a run in progress is still
branchable from an earlier completed point. Creating a branch from an inherited message
attaches it to the ancestor that owns that message;
`AgentConfig.max_branch_depth` bounds the chain.

Deletion removes the conversation's database rows, search index, archived segments and
file links, then file rows and blobs no other conversation references. It refuses while
a run or job is unfinished (cancel or resolve those first) and while another conversation
branches from it (`ConversationHasBranches`); it resumes on its own if interrupted.
Archived segments shared with a branch are kept until no conversation references them.

## Timelines and realtime calls

```python
from perennial_agent import ChatSummarizer, DerivationWorker, Part, Timelines

timelines = Timelines(sdk.store)
mine = timelines.as_owner("user-123")
await mine.create("chat-42", "multi", conversation_id="conv-42")
await mine.append("chat-42", "user", [Part.of_text("Look at this"),
                                      Part.media("image", file_id, media_type="image/png")],
                  client_ref="phone:7f3a")          # retry-safe
page = await mine.beats("chat-42", after_seq=0, limit=100)
delta = await mine.changes("chat-42", after=last_revision)

worker = DerivationWorker(timelines, {"summary_short": ChatSummarizer(model),
                                      "summary_detailed": ChatSummarizer(model),
                                      "briefing": ChatSummarizer(model)})
await worker.run_once()
```

See [multimodal conversations](docs/multimodal-conversations.md) for sessions, projections,
realtime calls, storage and pagination.

## Orchestrating agents from an external scheduler

The application supplies routing, sandboxing and authorization policy. The SDK
enforces hook decisions and exposes durable checkpoints for an external scheduler;
supervised background execution also has an internal scheduler. Workers sharing
the database must use matching configuration, tool/skill registrations and executors.
The following calls assume an open `agent` instance:

```python
from perennial_agent import ExecutionIdentity, ExternalSignal, ToolResult

user, system = agent.as_owner(owner_id), agent.as_system()

result = await user.run("conv-1", "Build the image.", identity=ExecutionIdentity(
    agent_id="coder-1", sandbox_id="sbx-9"))        # may return waiting_tool, suspended, ...

for item in await system.list_runnable():           # queued, worker died, signals pending
    await system.resume(item.conversation_id)       # any worker; one runner per conversation

await user.submit_tool_result("conv-1", execution_key=key, result=ToolResult("built"),
                              executor_ref=ref)     # idempotent; makes the run resumable
await user.resolve_authorization("conv-1", request_id, "allow", decided_by="alice")
await user.submit_signal("conv-1", ExternalSignal(
    event_id="e1", event_type="git.commit.created", source="forgejo",
    payload={"sha": "9f2c1ab"}))
await user.suspend("conv-1")
await user.cancel("conv-1")
page = await user.read_events("conv-1", after=cursor)   # replay with a saved cursor
```

An executor callback returns `ToolPending(external_job_id=...)` to say "accepted, answer later";
the foreground run returns `waiting_tool` and releases its worker while the external
executor owns the pending operation. Submit its result, then resume the run. See
[orchestration](docs/orchestration.md), [lifecycle](docs/lifecycle.md),
[tools and hooks](docs/tools.md), [events and signals](docs/events.md) and the eight
runnable [examples](examples/orchestration/), which include a credit gate and an
admission queue.

## Responses endpoint (optional)

`perennial_agent.responses` is an ASGI app: `POST /v1/responses`, `GET /v1/responses/{id}`,
`POST /v1/responses/{id}/cancel`, with `previous_response_id` continuing the same durable
conversation, `background: true`, mandatory authentication and per-principal isolation.
Each authenticated principal is the owner of the conversations it creates. A response
whose run is waiting on the host reports `in_progress` with the reason in
`incomplete_details`. Client-supplied tools and streaming are refused; instructions
are refused by default (an explicit server setting can ignore them). See
[docs/responses-api.md](docs/responses-api.md).

## Observability and operator commands

Install the `otel` extra and configure OpenTelemetry in the host to export spans and
metrics for runs, generations, tools, compaction, admission and archiving. Telemetry
carries operational metadata only: no prompts, tool content or exception messages,
and no conversation, run or owner IDs as metric labels. See
[observability](docs/observability.md).

The `perennial_agent.manage` CLI is operator tooling. It uses the system scope and
prints no message content or secrets:

```sh
python -m perennial_agent.manage runs --json           # runs that need attention
python -m perennial_agent.manage queues                # admission queue statistics
python -m perennial_agent.manage archive --dry-run     # what is eligible for cold storage
python -m perennial_agent.manage delete-conversation project-42 --yes
```

`runs` lists paused, waiting, failed, interrupted and recovery-required runs with
their reason and owner; `queues` requires admission to be configured. See the
[runbook](docs/operations.md#find-and-resolve-stuck-runs).

## Tests

```sh
python -m pip install -e '.[test,dev]'
python -m pytest -q -m 'not integration' --cov=perennial_agent --cov-fail-under=85
python -m ruff check src tests examples
python -m mypy src/perennial_agent
python -m compileall -q src examples
# the Responses tests use the official `openai` client and a live `uvicorn` (both in the test extra)

# Separate ephemeral PostgreSQL/Qdrant containers; mandatory live integration tests.
docker compose -f compose.test.yaml up --build --abort-on-container-exit --exit-code-from tests
docker compose -f compose.test.yaml down --volumes --remove-orphans
```

These commands match the offline checks in [CI](.github/workflows/tests.yml).
CI also validates an installed wheel outside the checkout and runs the Compose
integration stack. The offline suite needs neither Redis nor OpenTelemetry; the Redis
admission tests run only when `TEST_REDIS_URL` is set. See
[docs/status.md](docs/status.md) for verification workflows and the scope of
historical reports. HTTP mock tests are not evidence of a running Qdrant or inference
server. The live integration suite uses real PostgreSQL/Qdrant but a deterministic
test embedder, so it does not measure learned semantic quality.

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

| Document | Covers |
| --- | --- |
| [Current status](docs/status.md) | What this checkout actually verified |
| [Architecture](docs/architecture.md) | Storage, storage tiers, compaction, crash behavior |
| [Operations](docs/operations.md) | Recovery, scaling, configuration, backups, runbook |
| [API](docs/api.md) | The SDK, scopes, hooks and the tool surface |
| [Orchestration](docs/orchestration.md), [lifecycle](docs/lifecycle.md) | External schedulers and run states |
| [Tools, hooks and usage](docs/tools.md) | Tool execution, authorization, usage records |
| [Events and signals](docs/events.md) | The event log and the external signal inbox |
| [Admission](docs/admission.md) | Queues, rate limits, fair ordering, sizing guidance |
| [Attachments](docs/attachments.md) | Files of any type, storage, handler, token estimates |
| [Multimodal conversations](docs/multimodal-conversations.md) | Timelines, derivations, projections, realtime calls |
| [Observability](docs/observability.md) | Span and metric catalog |
| [Responses endpoint](docs/responses-api.md) | The OpenAI-compatible HTTP surface |
| [Upstream provenance](docs/upstream.md) | How the implementation maps to Copilot |

The model-facing JSON schemas are also exported in
[docs/tool-schemas.json](docs/tool-schemas.json).

`src/perennial_agent/` contains the SDK; `tests/` contains the offline and live
integration suites; `examples/` contains application integration; `vendor/vscode/`
contains the source-derived prompt, its hash manifest, and Microsoft's MIT license.
