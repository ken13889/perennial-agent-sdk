# Public integration API

## Lifecycle

`async with AgentSDK(config, ...) as sdk` checks the SQL schema, validates the
Qdrant profile/collection, and starts configured embedding workers. It does not
start PostgreSQL, Qdrant, a model server, an editor, or a sandbox. Use Compose for
the storage services and integrate the SDK into your own process.

Constructor injection points: `run_command`, `execute_skill`,
`idempotent_executors`, `on_event`, `token_counter`, `model`, `embedder`, and `index`.
Injected model/embedder/index clients remain caller-owned. SDK-created clients
are closed on exit. Share one instance on one asyncio event loop; create distinct
instances per application process. Do not share it across independent event loops.

## Agent methods

- `await run(conversation_id, user_message, request_id=None) -> RunResult`
- `await resume(conversation_id) -> RunResult`
- `await resolve_tool(conversation_id, execution_key, result) -> int`
- `await status(conversation_id) -> dict`
- `events(conversation_id, after=0, follow=True) -> AsyncIterator[Event]`

`RunResult` has conversation ID, run ID, status (`completed` or `paused`), final
content, final message ID, cumulative generation steps, and optional pause reason.
A `max_steps` limit pauses rather than silently ending the task; the next resume
has a fresh per-invocation step allowance. Operational failures raise typed errors
and persist the run's state.

A host call made while this instance's own background scheduler is driving the same
conversation waits for that automatic resume instead of raising. Two *host* calls
remain mutually exclusive: the second raises `ConversationBusy`, and so does a
separate process holding the lease.

Tool callbacks have the signature:

```python
async def callback(arguments: dict, context: ToolContext) -> ToolResult | str | dict:
    ...
```

`ToolContext` includes conversation ID, run ID, assistant message ID, tool-call ID,
and a stable idempotency key. A dict is serialized as JSON; use
`ToolResult(text, is_error=True)` for a **known, completed** command/skill failure.
Raise an exception for an unknown outcome; the SDK conservatively marks external
execution uncertain. Do not hide an unknown remote side effect as a normal error
result merely to keep the loop running.

## Model-facing tools

Exactly four schemas are in `continuum_agent.TOOL_SCHEMAS` and `tool-schemas.json`.
They reject unknown top-level fields, duplicate JSON keys, and nonfinite numbers.
They do not accept a model-selected conversation ID.

`search_history(query, limit=8, mode="hybrid", include_reasoning=True)` returns
message-ID hits, channel, excerpt, chunk offsets, scores, surrounding read range,
effective retrieval mode, and a degradation reason when applicable. Limit: 1..20.
The model-facing response can contain fewer hits to fit the preview budget.

`read_history(start_id, end_id=None, offset=0, max_chars=12000,
include_reasoning=True)` returns the inclusive original range and `next_offset`.
Repeat the **same range/reasoning settings** with `offset=next_offset` until null.
Range limit: 101 messages; requested page cap: 24,000 characters. The SDK can
reduce model-facing page size to preserve valid output under its preview budget.
Chunk offsets in search hits refer to a message channel; page offsets refer to the
rendered requested range. They are intentionally different coordinate systems.

`run_command(command, cwd=None, timeout_seconds=120)` forwards to the application
callback. `execute_skill(skill, arguments={})` forwards to its callback. The
application owns skill names, instructions, validation, commands, credentials,
filesystem, networking, permissions, cancellation, and sandbox behavior.

## Supervised execution (foreground and background)

Disabled by default. `SDKConfig.async_tools.enabled = True` (or
`ASYNC_TOOLS_ENABLED=true`) switches the effective schema registry to
`EXECUTOR_TOOL_SCHEMAS`, which adds one reserved argument to each external tool:

```json
{"execution_mode": "foreground" | "background"}
```

`TOOL_SCHEMAS` and `tool-schemas.json` remain the legacy four-schema snapshot;
`sdk.tool_schemas` is the registry actually used for inference and token counting.

| Mode | Behaviour |
| --- | --- |
| omitted / `foreground` | Wait up to `foreground_yield_after_seconds` (default 30). A fast call returns its result in the normal tool reply. |
| same, but slow | At the threshold the call is answered with a **job envelope**; the execution keeps running. |
| `background` | Answer with a job envelope immediately, after durable registration. |

The threshold is application configuration, never a model argument, and crossing it
never cancels or restarts the work. Only tools registered with
`ToolSpec(background_supported=True)`, or skills with a handler/adapter, can be
handed off; a foreground-only capability returns a normal validation error with no
side effects.

```python
from continuum_agent import AgentSDK, ToolSpec, SkillSpec
from continuum_agent.tools import Arguments
from pydantic import Field

class ReportArgs(Arguments):
    target: str = Field(min_length=1)

async def fetch_report(arguments, execution):   # execution: AsyncJobController | None
    await execution.report_progress(message="collecting", fraction=0.2)
    execution.raise_if_cancelled()
    return await render(arguments["target"])

sdk = AgentSDK(
    config,
    run_command=run_command_callback,
    execute_skill=execute_skill_callback,
    tools=[ToolSpec(name="fetch_report", description="...", arguments=ReportArgs,
                    handler=fetch_report, background_supported=True)],
    skills=[SkillSpec(name="research", handler=research, background_supported=True)],
)
```

`AsyncJobController` exposes `job_id`, `idempotency_key`, `attempt`, `deadline`,
`cancel_requested`, `report_progress(...)` and `raise_if_cancelled()`. A handler
returns its value once; it never signals completion itself.

### Envelope

The original call receives exactly one `role="tool"` reply, either the result or:

```json
{"job_id": "...", "state": "running", "execution_mode": "foreground",
 "background_reason": "foreground_wait_exceeded", "elapsed_seconds": 30.01,
 "progress": {"message": "collecting", "fraction": 0.2},
 "message": "Execution continues in the background..."}
```

`background_reason` is `requested` for an explicit background call. A completion
never reuses that `tool_call_id`; later results arrive on the background channel.

### Job tools (only when enabled)

`list_background_jobs(state?, cursor?, limit≤100)`, `get_background_job(job_id,
cursor?, max_chars?)`, `wait_for_background_job(job_id, timeout_seconds≤60)`,
`cancel_background_job(job_id, reason?)`, `cleanup_background_jobs(job_ids?,
older_than_seconds?)`. Cancel and cleanup can be withheld from the model with
`allow_model_cancel` / `allow_model_cleanup`.

### Completion, retrieval, and continuation

A completion commits atomically: outcome, durable outbox event, and a pending-work
revision. A scheduler then wakes the conversation. If the model produced a final
answer while required work was still outstanding, that answer is a **draft** and the
run pauses with `reason="awaiting_background_jobs"`; only that reason is resumed
automatically, and an automatic resume does not reset the step budget. A resume
consumes the draft marker and issues a model request, so a host `resume()` always
gives the model a turn — the draft is never mistaken for the run's final answer.
Only work that is still in flight (queued, running or `uncertain`) keeps a run
paused; work that already reached a terminal state does not re-pause it.

Delivery is `automatic` by default: finished outcomes are materialized as one
SDK-generated `role="user"` data message at a safe inference boundary (never inside
a tool round). Retrieval is acknowledged only after the durable thing that carried
the range — a tool reply or a model response — commits, and only for the ranges
actually supplied.

| Mode | What the model receives | Counts as retrieval? |
| --- | --- | --- |
| `automatic` | the payloads, batched (≤4 jobs, per-job preview bounded) | yes, after the response commits |
| `notifications` | a compact "these finished, read them" notice, sent once per result revision | **no** — the model must call `get_background_job` |
| `manual` | nothing; only get/wait return data | only through that call |

A batch that exceeds four ready jobs is paginated and the message states how many
were omitted, so a burst of large results cannot overflow the context window.

### Backends that need hard termination

Thread execution supports cooperative cancellation only. An application that must
actually stop work supplies an `ExecutionAdapter` with `start`/`status`/`cancel` and
an optional `reconnect`. A terminable adapter confirms `cancelled`; one that cannot
confirm termination must report `uncertain`, because a local await cancellation is not
remote termination.

`examples/subprocess_adapter.py` is a complete reference implementation (argv-only,
no shell, reaps the process tree, `taskkill /T` on Windows / `killpg` elsewhere). It
lives in `examples/` on purpose: importing `continuum_agent` must never spawn a
process, and `tests/test_distribution.py` enforces that.

### Host APIs and states

```python
await sdk.jobs(conversation_id, view="active")     # keyset paginated
await sdk.get_job(conversation_id, job_id)
await sdk.wait_for_job(conversation_id, job_id, timeout_seconds=30)
await sdk.cancel_job(conversation_id, job_id, reason="done")
await sdk.cleanup_jobs(conversation_id, [job_id])
await sdk.resolve_async_job(conversation_id, job_id, "verified by backend")
await sdk.acknowledge_job_result(conversation_id, job_id)
```

Every job operation is conversation-scoped; a job ID is not an access capability.
`status()` additionally reports `jobs.by_state`, `unretrieved`,
`retained_result_bytes`, `oldest_running_age_seconds`, `local_running`, and the run's
`waiting_reason` / `draft_message_id`.

States: `queued → running → completed | failed | cancelled | uncertain`, plus
`running → awaiting_external`. `cancel_requested_at` is orthogonal to state until
termination is confirmed. `uncertain` means the external effect may have happened: it
is never cleanup-eligible and is never resumed automatically.

`cleanup` archives a job only when it is terminal, fully retrieved, not awaiting
cancellation, and not required by a run. Archived jobs disappear from operational
lists; permanent transcript history is untouched.

### Schema migration

Version 1 → 2 is additive (new tables only) and restart-safe:

```bash
python -m continuum_agent.manage migrate
```

## Memory and transcript administration

Host APIs are available under `sdk.memory` / `sdk.store`; they are **not extra tools**:

```python
messages = await sdk.store.read_messages(conversation_id, 1, 50)
summary = await sdk.store.get_summary((await sdk.store.conversation(conversation_id))["summary_id"])
page = await sdk.memory.read(conversation_id, 5, end_id=10, max_chars=24000)
hits = await sdk.memory.search(conversation_id, "error detail", mode="hybrid")
repair = await sdk.memory.reconcile(conversation_id)
retried = await sdk.store.retry_failed_embeddings(conversation_id)
```

The host has privileged access to all conversation IDs. Authorize these calls in
your application layer. Do not expose the Store directly as an unauthenticated
web API. `memory.archive` is an internal compaction operation; ordinary callers
should let automatic compaction select the boundary.

## Model and token adapter protocols

`ChatModel.complete(messages, *, tools=None, max_output_tokens, summarizing=False)`
returns `Completion(content, reasoning, tool_calls, finish_reason, usage, raw)`.
`Embedder.embed(list[str])` returns an ordered `list[list[float]]`.
`TokenCounter.count(messages, tools=None)` returns a conservative integer budget.

The included adapter uses nonstreaming `/chat/completions` and `/embeddings`,
`max_completion_tokens`, and native function-call message shapes. Summary requests
use temperature 0 and `tool_choice="none"` when schemas are present. The current
SDK streams **status events**, not partial model tokens. Provider extensions can
be supplied in `EndpointConfig.extra_body`, except SDK-controlled fields.

## Durable states and events

Conversation states include `idle`, `running`, `model_call`, `tool_call`,
`compacting`, `paused`, `completed`, `failed`, `cancelled`, and `needs_recovery`.
`runner_live` and `requires_resume` distinguish a live operation from a stale state
left by a killed process. A just-killed runner remains leased until its TTL expires.

Event kinds include `run_started_or_resumed`, `model_request`, `model_response`,
`tool_started`, `tool_completed`, `tool_resolved_by_host`, `compaction_started`,
`history_indexing`, `history_lexical_ready`, `summarization_request`,
`summarization_attempt_failed`, `compaction_completed`, `compaction_failed`,
`embedding_started`, `embedding_ready`, `embedding_retry_or_dead_letter`,
`history_search_degraded`, `history_reconciled`, and terminal state events.

Callbacks are awaited with a timeout. Their errors are logged but do not undo
committed work. Event rows are authoritative; a process can die between saving an
event and delivering it to an observer. Poll with a saved cursor for recovery.
