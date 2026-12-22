# Public integration API

See [durable recovery and host-managed scheduling](durable-recovery.md) for exact
run resume, `list_recovery_work` / `execute_recovery_work`, recovery policies and the
host scheduling mode.

Conversation operations live on `sdk.as_owner(owner_id)`. The host obtains the owner
from its authenticated session; ownership is immutable and checked on every call.
`SystemScope` is for trusted schedulers and operators and bypasses owner checks.
System creation requires `owner_id=`. Host callbacks receive the stored `owner_id`.

Conversation-scoped calls also pin the conversation generation and recheck it with
the owner/profile in each data transaction. See the [audit hardening contracts](sdk-upgrades.md#audit-hardening-access-maintenance-and-shared-services).
Injected shared services need a stable `infrastructure_identity` declaration, either
on the service or through the `AgentSDK(..., infrastructure_identity=...)` argument.


## Generation hooks

Pass `generation_hooks=GenerationHooks(...)` to `AgentSDK` to intercept each SDK
chat-model call. There are three independent async callbacks:

```python
from perennial_agent import (
    AgentSDK, GenerationHooks, GenerationRequest, GenerationSuccess, GenerationFailure,
)

async def before_generation(request: GenerationRequest) -> dict | None:
    # Look up your account using conversation_id/request_id, authorize the request,
    # and optionally reserve credit. Raising prevents this model call entirely.
    reservation = await billing.reserve(
        key=request.generation_id,
        conversation=request.conversation_id,
        estimated_input=request.estimated_input_tokens,
        max_output=request.max_output_tokens,
    )
    return {"reservation_id": reservation.id}  # forwarded to the outcome hook

async def after_generation_success(event: GenerationSuccess) -> None:
    await billing.record_completion(
        key=event.request.generation_id,
        reservation=event.request.metadata.get("reservation_id"),
        usage=event.completion.usage,
        provider_response_id=event.completion.raw.get("id"),
    )

async def after_generation_failure(event: GenerationFailure) -> None:
    await billing.record_failure(
        key=event.request.generation_id,
        reservation=event.request.metadata.get("reservation_id"),
        model_invoked=event.model_invoked,
        cancelled=event.cancelled,
        error_type=type(event.error).__name__,
    )

hooks = GenerationHooks(
    before_generation=before_generation,
    after_generation_success=after_generation_success,
    after_generation_failure=after_generation_failure,
    timeout_seconds=5,
    metadata={"application": "my-service"},
)
# Include your ordinary model/index/execution configuration as usual.
# async with AgentSDK(config, generation_hooks=hooks, ...) as sdk: ...
```

`billing` above is an application service, not part of this SDK. Any callback may
be omitted. With no hooks supplied, generation follows the normal direct path.

### Scope and correlation

Hooks run for **each `ChatModel.complete` invocation**: normal agent requests,
summary requests (full/simple/refinement), context-overflow retries, and automatic
resumes. Every invocation has a fresh `generation_id`. Agent invocation IDs match
the durable `model_requests.id`; summary invocation IDs are generated separately.
Completed request-id replays that return an existing answer do not generate again
and therefore do not fire hooks again. Embeddings, tool execution, and standalone
`manage probe-model` calls are outside these hooks.

`GenerationRequest` provides:

- `generation_id`, `conversation_id`, `run_id`, and the run's original caller
  `request_id` (also retained on resume);
- `kind` (`agent`, `summary` or `tool_result_summary`), `step`, recovery `attempt` (one based), and
  `details`: the effective budget projection, plus agent `automatic` or summary
  `summary_mode`, `refine`, and `through_message_id`;
- UTC `started_at`, configured model/endpoint, adapter class, and
  `model_is_injected`. Configured labels may differ from an injected model's actual
  endpoint/model; actual provider identity, when supplied, is in `completion.raw`;
- full rendered `messages`, tool schemas, `max_output_tokens`, the token counter's
  `estimated_input_tokens`, and `provider_options` (configured extra request body,
  timeout, transport retry limit, and whether ambiguous transport failures are retried);
- `metadata`: a detached copy of `GenerationHooks.metadata`, merged with metadata
  returned by the pre-hook (returned keys win).

Success provides the full `Completion` (content, reasoning, tool calls, finish
reason, usage including provider-specific cached/reasoning token breakdowns, and
raw provider response). Both outcomes include UTC `finished_at`, total
`elapsed_seconds` including the pre-hook, and `model_elapsed_seconds` excluding
hook time. Failure also provides the original `error`, `phase`
(`before_generation` or `model`), `model_invoked`, and `cancelled`.

Payloads are detached snapshots; mutating them does not change generation or
persistence. Credentials from `EndpointConfig.api_key` are not included, and endpoint
query strings/fragments are removed. Prompts, raw responses, extra request bodies,
metadata, and original exception objects can still contain sensitive application
data. Only opt-in callbacks receive these; the SDK does not log these payloads.

### Failure and billing semantics

A pre-hook exception, invalid return value, or timeout prevents model invocation
and produces `GenerationHookError`; the failure hook receives that error and
`model_invoked=False`. The run pauses durably with `awaiting_generation_gate` and
retries automatically. Raise `GenerationDeferred("credit", retry_after_seconds=30)`
for an intentional refusal. Reasons are machine labels (`[a-z0-9_.-]`, 1?64 characters).
Other hook errors and timeouts also defer safely. Default backoff starts at
`gate_retry_base_seconds=5`, doubles with ?10% jitter, and caps at
`gate_retry_max_seconds=300`. Attempts survive restarts and reset once the model
is invoked. `scope.resume(conversation_id)` retries immediately after a refill. Cancellation remains `CancelledError`, including while
waiting on hooks. A denied summary request does not fall back to another summary
mode. Hook waits are bounded even if the callback suppresses cancellation.

A success hook means **the model returned a completion**, before SDK validation or
transcript/summary commit. A truncated completion or subsequently rejected summary
is still a successful model invocation that may have consumed billable tokens.
Database failures after generation do not turn that invocation into a failure.
A failure hook covers exceptions and cancellation before a completion is obtained;
failure usage/cost is **unknown, not zero**. `model_invoked=True` means the adapter
was called, not proof of a network dispatch or provider charge.

Within a live invocation the SDK selects one outcome callback. Outcome callbacks
are attempted once with bounded waiting; errors/timeouts emit metadata-only
`generation_hook_failed` warnings with the generation ID, and do not cause another
model call or replace the provider outcome. Caller cancellation during outcome
delivery is deferred for its bounded wait, then re-raised. A timed-out callback may
continue externally; cancellation does not prove its side effects stopped.

These hooks are **not a durable, exactly-once billing outbox**. Process loss can
interrupt delivery, and provider adapters may internally retry multiple HTTP
requests within one invocation (HTTP-status retries for chat; transport-failure
retries after sending only if `EndpointConfig(retry_ambiguous_transport=True)`;
connect failures always retry). Those internal attempts are not separate
hook events. Use `generation_id` to deduplicate your durable reservation/event sink,
retain provider response IDs and actual usage, and reconcile unknown outcomes with
your provider. Token estimates and output limits are reservation inputs, never
actual charges. This SDK neither computes prices nor performs billing.

## Lifecycle

`async with AgentSDK(config, ...) as sdk` checks the SQL schema, validates the
Qdrant profile/collection, and starts configured embedding workers. It does not
start PostgreSQL, Qdrant, a model server, an editor, or a sandbox. Use Compose for
the storage services and integrate the SDK into your own process.

Constructor injection points: `run_command`, `execute_skill`,
`idempotent_executors`, `on_event`, `generation_hooks`, `tool_hooks` (a list of `ToolHook`), `authorize_completion`,
`hook_metadata`, `lifecycle_hooks`,
`token_counter`, `model`, `embedder`, and `index`.
Injected model/embedder/index clients remain caller-owned. SDK-created clients
are closed on exit. Tool and skill adapters follow the same rule: an injected
adapter is caller-owned and is **not** closed by `AgentSDK.close()` unless the
registration sets `own_adapter=True`, which transfers ownership and closes it
exactly once. Caller-owned adapters may be shared. An adapter transferred to one
SDK must not be shared with another independent lifetime.
Share one instance on one asyncio event loop; create distinct
instances per application process. Do not share it across independent event loops.

Cancellation is never swallowed. When a run, resume, or shutdown cancels work, the
conversation lease is still released before `close()` disposes the store — an unreleased
lease would keep the conversation reserved for its whole TTL and make the next owner's
call fail with `ConversationBusy`. The cancellation is only *deferred* while that bounded
cleanup runs, and is then re-raised, so `task.cancelled()` and `wait_for()` timeouts
still report what actually happened. `perennial_agent.leases.CLEANUP_SECONDS` is the
budget that bounds the deferral: the drain of detached tasks plus the release write.
Cleanup trouble is reported as structured metadata (`lease_cleanup_failed`,
`lease_cleanup_incomplete`, `lease_release_unobserved`) rather than raised, because it
must not replace the error the caller is already unwinding with.

Registry identity mismatches raise `ExecutionIdentityError` and leave the original
pending execution intact. The run enters `needs_recovery`; restore its original
tool/skill version and argument contract, then call `resume()`. Never-started jobs
remain queued with a refusal diagnostic. Already-started mismatches remain uncertain
and require host reconciliation. Every execution record carries the immutable identity
digest; a row without one is from an unsupported schema and is refused, never relabelled.

## Agent methods

- `await run(conversation_id, user_message, request_id=None, history_search=None, correlation_id=None, identity=None) -> RunResult`
- `await resume(conversation_id) -> RunResult`
- `await answer(conversation_id, position, request_id=None) -> RunResult`: run the agent on a user
  beat the host wrote (see [host runs](host-runs.md))
- `await reconfigure_history_search(conversation_id, enabled) -> dict`
- `await resolve_tool(conversation_id, execution_key, result) -> int` (uncertain outcomes only)
- `await status(conversation_id) -> dict` (adds `run_state`, `pending_signals`, `identity`)
- `events(conversation_id, after=0, follow=True) -> AsyncIterator[Event]`

Orchestration (see [orchestration](orchestration.md)):

- `await create_conversation(conversation_id, identity=None, history_search=None) -> dict`,
  `await reconfigure_identity(conversation_id, identity) -> dict`
- `await enqueue(conversation_id, user_message, request_id=None, ...) -> RunResult` (`status="queued"`)
- `await suspend(conversation_id, reason=None) -> SuspendReceipt`,
  `await cancel(conversation_id, reason=None) -> CancelReceipt`
- `await submit_tool_result(conversation_id, *, execution_key, result, executor_ref=None, external_job_id=None, completed_by=None) -> ToolResultReceipt`
- `await resolve_authorization(conversation_id, request_id, "allow"|"deny", *, decided_by=None, reason=None) -> AuthorizationReceipt`
- `await submit_signal(conversation_id, signal) -> SignalReceipt`,
  `await pending_signals(conversation_id) -> list[dict]`
- `await pending_work(conversation_id) -> PendingWork`, `await list_runnable() -> list[RunnableConversation]`,
  `await list_pending_tools(...)`, `await list_pending_authorizations(...)`
- `await read_events(conversation_id, after=0) -> EventPage`, `await get_run_result(conversation_id, run_id) -> RunResult`
- `await event_publication_status(conversation_id) -> EventPublicationStatus`,
  `await flush_events(conversation_id, timeout_seconds=5.0, max_batches=10) -> EventPublicationStatus`
  (see [events](events.md#publication-boundary))
- `await reconcile_pending_tools() -> int`, `await prune_orchestration_records(older_than_seconds=...) -> dict`

`RunResult` has conversation ID, run ID, status (`completed`, `paused`, `queued`, `suspended`,
`waiting_tool`, `waiting_authorization` or `cancelled`), final content, final message ID,
cumulative generation steps, an optional reason, and `waiting_on` (the execution keys or
authorization request IDs a waiting run needs).
A `max_steps` limit pauses rather than silently ending the task; the next resume
has a fresh per-invocation step allowance. Operational failures raise typed errors
and persist the run's state.

A model that keeps returning nothing usable also pauses instead of being re-prompted
forever, and the reason names the cause:

| Pause reason | Cause | What the host should do |
| --- | --- | --- |
| `model_stalled` | `max_stalled_responses` consecutive unusable responses; the `model_stalled` event's `cause` names which: `empty` (an empty `stop`, or `tool_calls` with no calls), `truncated`, `unsupported_finish_reason` (e.g. `content_filter`; the event also carries `finish_reason`), or `tool_round_over_limit` (more than `max_tool_calls_per_response` calls) | inspect the endpoint; a hosted glitch usually clears on retry, a content filter needs a different prompt |
| `output_budget_exhausted` | `max_truncated_responses` consecutive `length` finishes that reported spending the whole output budget with no content and no tool calls | raise `max_output_tokens` (or lower the model's reasoning effort); retrying the same budget cannot succeed |
| `context_configuration_required` | no projection fits even after compaction, preview reduction and summary refinement | raise the window, shorten the system prompt, or reduce `max_tool_context_chars`; the event names the limiting component |

### Context overflow recovery

The configured `context_window` is a claim. When the endpoint rejects a request, the SDK
learns a smaller effective target for that **endpoint profile** (base URL, model,
tokenizer, chat template) and for that **request kind** (agent or summary), then retries
a materially smaller projection, counting both input and reserved output. Attempts are
bounded and floored. Successful small requests preserve the learned ceiling and preview;
they do not prove that a larger request will fit. The learning expires after the configured
memory interval. The initial request retains its configured output reservation.

| Behaviour | Guarantee |
| --- | --- |
| provider error shapes | `code`, `type`, a nested detail code, and a narrow context-length message pattern all enter the same path; other 4xx keep their own handling and no response body is echoed |
| summary requests | budgeted independently, so a summary that overflows shrinks without resizing the agent request |
| refinement | after a proactive compaction the summary can be rebuilt at the same boundary under a smaller budget, compare-and-swap checked against the current summary identity |
| rejected requests | consume nothing: no result acknowledgement is ever committed for a prompt the model did not see |
| tool effects | never re-executed by recovery |
| pause | `context_configuration_required`, with the measured `component_tokens`, the effective window and the recovery state |

A learned target is persisted per conversation in `context_checkpoints` and is ignored
once its last overflow observation is older than `context_recovery_memory_seconds`
(default one hour), including in a long-lived SDK instance. Capacity is deployment state
that can be corrected on the server. Custom token counters may expose a stable
`context_profile` string identifying their tokenizer and template configuration; the
bundled Hugging Face counter provides one automatically.

A host call made while this instance's own background scheduler is driving the same
conversation waits for that automatic resume instead of raising — but only for
`resume()`, which is the same request. `run(conversation, new_message)` is a
*different* request: it raises `ConversationBusy` rather than returning another
request's result. Two host calls remain mutually exclusive, and so does a separate
process holding the lease.

### Per-conversation history search

Retrieval over a conversation's own history — chunking, BM25 indexing and embedding
jobs — is the most expensive part of compaction. A conversation can opt out:

```python
await sdk.as_owner(owner_id).run("batch-job-42", task, history_search=False)
```

When disabled for a conversation, three things follow from one decision:

| Effect | Why |
| --- | --- |
| `search_history` and `read_history` are **not** in that conversation's tool list | the model is never offered a tool whose index nobody builds |
| the system prompt states no history tools exist | instructing an unavailable call invites invented citations |
| compaction skips chunking, BM25, and embedding enqueueing | the cost is avoided, not merely hidden |
| the summary handoff does not tell the model to search | same reason as the prompt |

The setting is durable, because the persisted system prompt and the tool list must
agree. `history_search=None` (the default) uses `config.memory.history_search` for a
new conversation and the stored value for an existing one. Passing a *different*
value for an existing conversation raises `ConfigurationError` instead of drifting;
change it deliberately with:

```python
await sdk.as_owner(owner_id).reconfigure_history_search("batch-job-42", True)
```

A runtime allowlist enforces the same surface: if history is off and a model still
emits a `search_history` call, it is answered with a normal "not available" tool
result and nothing is indexed or read.

Two guarantees are separate and the SDK keeps them separate in its wording:

* **Permanent retention.** Every message row stays in the SQL transcript, whether or not
  the conversation indexes it. Disabling search never deletes, truncates, or evicts
  original content, and `read_history`-style pointers in prompts name the permanent row.
* **Model-side retrieval.** Only an *enabled* conversation is offered the tools that can
  reach it. A truncated preview in a disabled conversation therefore says the row is
  retained by the host and suggests re-running the command, instead of instructing the
  model to call a tool it does not have.

Tool callbacks have the signature:

```python
async def callback(arguments: dict, context: ToolContext) -> ToolResult | str | dict:
    ...
```

`ToolContext` includes conversation ID, run ID, assistant message ID, tool-call ID,
and a stable idempotency key. It is deliberately **plain data**: hosts log and
serialize it, so nothing live is ever placed inside it.

A callback that wants progress reporting or cancellation observation declares an
**optional third parameter** and receives the execution controller:

```python
async def callback(arguments, context, controller) -> ToolResult | str | dict:
    await controller.report_progress(message="half", fraction=0.5)
    controller.raise_if_cancelled()
    ...
```

A dict is serialized as JSON; use `ToolResult(text, is_error=True)` for a **known,
completed** command/skill failure. Raise an exception for an unknown outcome; the SDK
conservatively marks external execution uncertain. Do not hide an unknown remote side
effect as a normal error result merely to keep the loop running.

## Model-facing tools

Five built-in schemas are in `perennial_agent.TOOL_SCHEMAS` and `tool-schemas.json`.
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

Every external call goes through one supervised lifecycle: durable registration, a
bounded wait, a terminal outcome, and fencing. The tool contract always carries one
reserved argument:

```json
{"execution_mode": "foreground" | "detached"}
```

The model is offered `AsyncToolConfig.model_modes` (`ASYNC_MODEL_MODES`), by default
`foreground` and `detached`: wait now, or get a handle and decide later. A detached
call covers both "do not wait" and "collect before answering" (call
`background_jobs` with `action="wait"`). `background` (the turn cannot end until the result arrives)
is offered only when an application adds it: in live tests models chose it whenever the
user said "do not wait", because the word reads that way. A mode that is not offered is
refused with a normal tool error before any side effect.

Background execution is on by default (`SDKConfig.async_tools.enabled`,
`ASYNC_TOOLS_ENABLED`, default `true`), so any agent built on the SDK hands slow calls
off without configuration. An async handler runs as a task and a sync handler in a
worker thread, so a blocking tool never holds the agent. When it is off
(`ASYNC_TOOLS_ENABLED=false`), a `background` request is
rejected before any side effect and the same lifecycle runs the call in the foreground.
The foreground budget is `agent.tool_timeout_seconds` when background execution is off,
and `async_tools.execution_timeout_seconds` when it is on. A callback that suppresses
cancellation cannot extend the SDK's wait: the wrapper records the outcome as uncertain
and never applies a late result.

| Mode | Behaviour |
| --- | --- |
| omitted / `foreground` | Wait up to `foreground_yield_after_seconds` (default 30). A fast call returns its result in the normal tool reply. |
| same, but slow (background enabled) | At the threshold the call is answered with a **job envelope**; the execution keeps running. It becomes a `detached` job by default (`async_tools.handoff_mode`, `ASYNC_HANDOFF_MODE`): the agent may answer at once, or wait for it (`background_jobs`, `action="wait"`) when it needs the result first. With `handoff_mode="background"` the run instead waits for it before completing. |
| same, but slow (background disabled) | The call stays synchronous up to its execution timeout, then settles uncertain. |
| `background` | Answer with a job envelope immediately, after durable registration. The run does not complete while the job runs: it pauses (`awaiting_background_jobs`) and resumes with the result. |
| `detached` | Answer with a job envelope immediately, like `background`, but the run may complete without it. When the job finishes, the result is delivered at the next boundary of a running turn or, if the conversation is idle, by a **wake run** of its own (below). |

**Detached work and wake runs (revision 27).** Detached jobs belong to the conversation,
not to the run that started them. A failed run keeps them: it can be resumed later (for
example once provider credit is restored) and receives their results then; no wake run
starts while a run is unfinished. Cancelling a run leaves detached jobs running (they
stop only through `background_jobs` with `action="cancel"` or a host job cancel). When a detached job finishes
and the conversation has no active run, the scheduler starts a wake run: its input is an
SDK notice (`raw.sdk_generated = "background_wake"`, not a user turn and not a beat), the
result is delivered as usual, and the model answers. Its `request_id` is
`wake-<digest of the delivered jobs>`, so a repeated wakeup starts nothing. The event
`background_wakeup` is emitted. Manual delivery mode never wakes a conversation.

**Forks and detached results.** A conversation forked after a detached call was made
holds that call in its history. Where the result goes is the tool's choice:
`ToolSpec(fork_delivery="origin" | "follow")` / `SkillSpec(...)`, defaulting to
`AsyncToolConfig.fork_delivery` (`ASYNC_FORK_DELIVERY`, default `origin`).

- `origin`: only the conversation that made the call receives the result.
- `follow`: every fork whose history holds the call (forked at or after the call's tool
  reply) also receives it, as its own delivery, and is woken when idle. A follower reads
  the job with `background_jobs` (`status` or `wait`), by the code the call returned. The job cannot be
  archived (`followers_pending`) until each follower has received it. Forks created after
  the job finished do not receive it.

The threshold is application configuration, never a model argument, and crossing it
never cancels or restarts the work. Every `ToolSpec`, and every skill with a handler or
adapter, can be handed off unless registered with `background_supported=False` (a tool
whose answer must arrive in the same turn); such a foreground-only capability refuses
`background`/`detached` with a normal validation error and no side effects. `TOOL_SCHEMAS` and `tool-schemas.json` are the single current surface;
`sdk.tool_schemas` is the registry actually used for inference and token counting.

**Reasoning models that reject function tools on `/chat/completions`.** The SDK always
sends the function-tool registry. Some reasoning models refuse it there (for example
`"Function tools with reasoning_effort are not supported"`), while their `/responses`
endpoint accepts tools together with a reasoning effort. Two configurations are
supported:

```python
# Chat Completions, with reasoning disabled.
EndpointConfig(extra_body={"reasoning_effort": "none"})

# Responses API, keeping reasoning (low | medium | high | ...).
EndpointConfig(api_style="responses", extra_body={"reasoning": {"effort": "low"}})
```

`api_style` selects the adapter: `"chat"` (default) is `POST /chat/completions`,
`"responses"` is `POST /responses` via `OpenAIResponses`. `MODEL_API_STYLE` sets it from
the environment. The Responses adapter translates the SDK's chat transcript into
Responses input items (`function_call` / `function_call_output` for tool rounds, and
`input_text` / `input_image` / `input_file` for attachments), parses output items back
into the same `Completion`, and sends `store: false`. It is **non-streaming**: `stream`
is ignored and `timeout_seconds` bounds the whole generation, so raise it for a slow
high-effort model. Error classification, retries, admission feedback and context-overflow
recovery are shared with the chat adapter. `OpenAIResponses` and `build_chat_model` are
public, so a host can also use them directly or inject its own `ChatModel`.

**Capacity.** `async_tools.max_running_jobs_per_conversation` (default 16) bounds live
executions for one conversation, and `agent.max_tool_calls_per_response` (default 16)
bounds one model response. The per-conversation bound is validated to be at least the
per-response bound so a full round can always run. There is **no** process-wide or
database-wide running cap; the former `AsyncToolConfig.max_running_jobs` and
`ASYNC_MAX_RUNNING_JOBS` are gone. Calls beyond the free per-conversation capacity wait
inside their round rather than being refused. `max_queued_jobs` and the retained-storage
refusals are unchanged.

**Parallel tool rounds.** `ToolSpec(parallel_safe=True)`, `SkillSpec(parallel_safe=True)`
and `AgentSDK(..., parallel_safe_callbacks=frozenset({"run_command"}))` opt a tool into
concurrent execution with its neighbours in the same response. Consecutive parallel-safe
calls form one batch; everything else runs alone. Durability, call order, authorization
and per-call lifecycle are unchanged. See `docs/tools.md`.

**Files.** `SDKConfig.attachments: AttachmentConfig` controls uploaded files of any
kind. `run()` and `enqueue()` accept `attachments: Sequence[Attachment | FileRef]`.
`as_owner(o)` exposes `upload_file`, `get_file`, `list_files` and `read_file`; every
read is owner-scoped. `EndpointConfig.input_modalities` declares which content an
endpoint accepts; anything else becomes the default notice or the handler note. The SDK
never fetches a URL, and file bytes never reach the token counter. Storage is selected
only by the process environment (`PERENNIAL_ATTACHMENTS_BACKEND=local|s3`), never by a
constructor argument. See [attachments](attachments.md).

```python
from perennial_agent import AgentSDK, ToolSpec, SkillSpec
from perennial_agent.tools import Arguments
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
                    handler=fetch_report)],
    skills=[SkillSpec(name="research", handler=research)],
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

### The job tool (only when enabled)

One tool, `background_jobs`, with an `action` (schema revision 28):

| `action` | Arguments | Returns |
| --- | --- | --- |
| `list` | `state?` (default `active`), `cursor?`, `limit<=100`; no ids | a page of this conversation's jobs |
| `status` | `ids` (1 to 10); `view="logs"` with exactly one id, `cursor?`, `tail_lines<=200` | each job's state and result (or a log tail) |
| `wait` | `ids` (1 to 10), `timeout_seconds<=60`: one budget for all of them | each job's state and result once all finish or the time is up |
| `cancel` | `ids` (1 to 10), `reason?` | each job's cancellation outcome |

Replies are `{"jobs": [...]}`, one entry per id in order. An unknown id gets an entry with
an `error` and does not fail the others; the reply is an error only when every entry is.
Cancel can be withheld with `allow_model_cancel`: `cancel` then leaves the schema.

**Job codes.** The model never sees a job's UUID. Each job gets a short code, unique in
its conversation: `aaa`, `aab`, ... `zzz`, then `aaaa`; codes are never reused. A fork
continues its source's sequence, so a code names one job across the lineage
(`background_jobs` looks in the conversation first, then its ancestors, nearest first).
Envelopes, deliveries and notices give the code as `job_id`. Host APIs (`jobs`,
`get_job`, `wait_for_job`, `cancel_job`, ...) keep the UUID as `job_id` and add `code`.
The SDK always exposes `read_tool_result` for stored application output. Cleanup belongs
to automatic retention and trusted host/operator APIs.

### Completion, retrieval, and continuation

A completion atomically commits its outcome, durable outbox event and pending-work
revision. The scheduler wakes an idle conversation. A final answer while required work
is in flight remains a draft and pauses with `awaiting_background_jobs`; uncertain work
pauses for host reconciliation. Unread required results receive bounded reminders.

| Mode | Model input | Retrieval |
| --- | --- | --- |
| automatic | SDK-generated assistant `background_jobs` (`status`) calls plus exact tool outputs, up to four per batch, once per revision | Acknowledged when the model response commits |
| manual | Nothing is pushed; the model calls `background_jobs` (`status` or `wait`) | Acknowledged when the response using that result commits |

Delivery happens only at safe boundaries after every model call has an output. Synthetic
messages create no executions, steps, usage or tool hooks. Stored output is represented
by a reference envelope; `read_tool_result` retrieves pages or searches it with RE2.
Result text and summaries never appear in a user-role message. An endpoint configured
with `synthetic_tool_calls="never"` receives availability notices without output text.
`auto` retries once in notice form after a qualifying HTTP 400 and caches successful
fallback per endpoint. `always` propagates the rejection. Authentication, rate limits,
server failures, transport failures and context overflow never trigger this fallback.
Notice delivery alone does not count as retrieval.

### Reading results

`background_jobs` `status` and `wait` return, per job, its state plus the entire
inline result or its stored-result envelope. `read_tool_result(result_id, mode="read")`
returns UTF-8 pages; `mode="regex"` searches with RE2. See [tools](tools.md#large-tool-results).
The host `get_job` API retains pagination of the operational inline text or envelope.
Host-only consumers can explicitly acknowledge a read with `acknowledge_job_result`.
While the job record is retained, list, get, and wait include `elapsed_seconds`.
It is zero before execution starts, excludes queue time, and stops at `finished_at`.

### Live job logs

`background_jobs(action="status", ids=[code], view="logs", tail_lines=100)` returns the job state and a
bounded diagnostic tail. Pass `logs.next_cursor` as `cursor` to read from that position.
The logs view leaves final-result acknowledgement to the existing result view. Pages
from the log reader enter the conversation as untrusted tool output on request.

| `logs.status` | Meaning |
| --- | --- |
| `ok` | A page of diagnostic output is available. |
| `empty` | The reader has no bytes to show at this position yet. |
| `unavailable` | The executor has no reader, no accessible output for the job, or the job record expired. |
| `read_failed` | Lookup failed, exceeded the five-second budget, or returned an invalid page. The job state is still available. |
| `invalid_cursor` | Request a fresh tail or use the cursor returned for this job. |

For a successful page, `stream_closed` indicates that the executor expects no more output.
`truncated` indicates that output before the returned page was lost or evicted.
A closed stream can still have more pages. Keep reading while the cursor advances.

**Tool author integration.** An execution adapter may implement the following optional method.
For a callback or registered tool handler, register an async function with the same signature
under its tool name using `AgentSDK(..., job_log_readers={"run_command": read_logs})`.

```python
from perennial_agent import JobLogPage, RemoteOperation

async def read_logs(operation: RemoteOperation | None, *, job_id: str,
                    cursor: str | None, tail_lines: int, max_chars: int) -> JobLogPage | None:
    if operation is None:
        return None
    page = await backend.read_output(operation.operation_id, cursor=cursor,
                                     tail_lines=tail_lines, max_chars=max_chars)
    if page is None:
        return None
    return JobLogPage(page.text, next_cursor=page.cursor,
                      stream_closed=page.closed, truncated=page.evicted)
```

- For a VM or service with retained logs, look up the operation ID returned by
  `ExecutionAdapter.start` or `ToolPending.external_job_id`. The SDK supplies it from
  the authorized job record. Use operation IDs that uniquely identify one execution
  within the reader's backend.
- For streaming output, collect it into a bounded, per-job buffer or log store as it
  arrives. An in-process handler can use `AsyncJobController.job_id` as its buffer key
  and the reader can look up that key directly. Use shared retention when readers on
  other SDK workers or after a restart need access. The SDK delegates log storage
  to the integration. [Subprocess adapter example](../examples/subprocess_adapter.py)
- For output that is available only at completion, keep returning it in `ToolResult`.
  The job remains usable when log lookup is unavailable.

Apply `tail_lines` on the initial read and `max_chars` on every page. Return
`JobLogPage("", next_cursor=...)` when capture is available and the page is empty, or
`None` when capture is unavailable. Use a nonempty, printable ASCII cursor of at most
512 characters that can safely appear in model history. Scope cursor lookup to the
supplied execution, advance it only past output returned or explicitly evicted,
and filter secrets before returning log text.

### Backends that need hard termination

Thread execution supports cooperative cancellation only. An application that must
actually stop work supplies an `ExecutionAdapter` with `start`/`status`/`cancel` and
an optional `reconnect`.

A cancellation is honest only when it is observed:

* `sdk.as_owner(owner_id).cancel_job()` / `background_jobs` (`action="cancel"`) write a durable request **and** call
  `adapter.cancel(operation)`.
* The job becomes `cancelled` only after the backend reports termination.
* An adapter with no `cancel` capability, or one that cannot confirm termination,
  yields `uncertain` — never a false confirmation that external work stopped.
* The backend handle is persisted (`remote_operation_id`) before polling, so recovery
  can reattach instead of guessing.

A backend that finished before the cancellation landed reports its real outcome; the
cancellation does not rewrite it.

`examples/subprocess_adapter.py` is a complete reference implementation (argv-only,
no shell, drains output concurrently so a chatty child cannot deadlock on its pipe,
reaps the process tree, `taskkill /T` on Windows / `killpg` elsewhere). It lives in
`examples/` on purpose: importing `perennial_agent` must never spawn a process, and
`tests/test_distribution.py` enforces that.

### Host APIs and states

```python
await sdk.as_owner(owner_id).jobs(conversation_id, view="active")     # keyset paginated
await sdk.as_owner(owner_id).get_job(conversation_id, job_id)
await sdk.as_owner(owner_id).wait_for_job(conversation_id, job_id, timeout_seconds=30)
await sdk.as_owner(owner_id).cancel_job(conversation_id, job_id, reason="done")
await sdk.as_owner(owner_id).cleanup_jobs(conversation_id, [job_id])
await sdk.as_owner(owner_id).resolve_async_job(conversation_id, job_id, "verified by backend")
await sdk.as_owner(owner_id).acknowledge_job_result(conversation_id, job_id)
```

Every job operation is conversation-scoped; a job ID is not an access capability.
`resolve_async_job` is for background-visible work, whose response channel is already
committed. A foreground execution must be resolved with `resolve_tool`: that call
commits the job and the pending tool reply in one transaction, so a completed run can
never sit beside an `uncertain` job carrying its old failure. Calling
`resolve_async_job` for a foreground execution raises `ProtocolError` instead of
leaving that contradictory pair.

`resolve_tool` enforces three rules transactionally:

| Stored state | Behaviour |
| --- | --- |
| `uncertain` | Accepted; the job and tool journal commit together. |
| `running`/`queued` with a live lease | Rejected with `ProtocolError`: a host answer must not race the current owner's own write. |
| `running`/`queued` with an expired claim | Accepted after fencing the old claim (a new `claim_generation`), so that owner's late settlement can no longer overwrite it. |
| already terminal, same outcome | Idempotent no-op. |
| already terminal, different outcome | Rejected with `ProtocolError`; two answers for one execution must not be invented into history. |

If the tool journal already answered (a foreground failure that was committed as
`uncertain`), the confirmed outcome is appended as a separate immutable
`host_reconciliation` record and the job is anchored to *that* message and revision.
The earlier reply is never rewritten, and `archive_revision` always names a revision
the transcript actually contains.

That record is model visible and carries result spans, so resuming the run:

* shows the confirmed outcome to the model instead of pausing again at
  `awaiting_result_read` with the result unseen;
* acknowledges exactly the characters the request carried, which is what lets the job
  report `retrieved_at` and become archive- and purge-eligible.

A resolved execution that was still pending is answered by its own tool reply, which
carries result spans for the same reason.
`status()` additionally reports `jobs.by_state`, `unretrieved`, `retained_jobs`
(physical: `active_jobs` + `archived_jobs`, both until purge), `retained_result_bytes`,
`oldest_running_age_seconds`, `local_running`, and the run's
`waiting_reason` / `draft_message_id`.

States: `queued → running → completed | failed | cancelled | uncertain`, plus
`running → awaiting_external`. `cancel_requested_at` is orthogonal to state until
termination is confirmed. `uncertain` means the external effect may have happened: it
is never cleanup-eligible and is never resumed automatically.

`cleanup` archives only terminal, fully retrieved results with a complete immutable
transcript copy. That copy is hidden from ordinary model context and remains readable
through history; its digest/pointer are anchored in the permanent execution journal.
Purged IDs resolve to an `expired` record with `history_message_id`. Model retrieval
discharges run dependencies atomically. A completion-won cancellation request does
not falsely confirm termination or prevent cleanup forever.

### Schema initialization

`manage migrate` creates revision 24 on an empty database, validates an existing
current schema, and upgrades revisions 22 and 23 in place in one transaction. After an
upgrade, `as_system().adopt_conversation(id, expected_partition=...)` attests each
conversation's original registration before it can run again. Newer, unversioned,
partial and unsupported older databases are refused without modification.
See [schema setup](sdk-upgrades.md#schema-setup-and-deployment). Event replay starts
with complete coverage; epoch rotation remains available for backup recovery.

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

The included adapter streams `/chat/completions` by default and uses JSON `/embeddings`,
`max_completion_tokens`, and native function-call message shapes. Summary requests
use temperature 0 and `tool_choice="none"` when schemas are present. The current
SDK streams **status events**, not partial model tokens. Provider extensions can
be supplied in `EndpointConfig.extra_body`, except SDK-controlled fields.

## Durable states and events

Conversation states mirror the active run (see [lifecycle](lifecycle.md) for the run state
machine: `queued`, `running`, `waiting_tool`, `waiting_authorization`, `suspended`, `paused`,
`needs_recovery`, `failed`, `interrupted`, `completed`, `cancelled`) and add `idle`,
`model_call`, `tool_call` and `compacting` while work is in progress.
`runner_live` and `requires_resume` distinguish a live operation from a stale state
left by a killed process. A just-killed runner remains leased until its TTL expires.

Event kinds are the versioned contract in [events](events.md): `agent.run.*`, `tool.*`,
`model.generation.*`, `model.usage.recorded` and `signal.*`, plus operational events such as
`compaction_started`,
`history_indexing`, `history_lexical_ready`, `summarization_request`,
`summarization_attempt_failed`, `compaction_completed`, `compaction_failed`,
`embedding_started`, `embedding_ready`, `embedding_retry_or_dead_letter`,
`history_search_degraded`, `history_reconciled`, and terminal state events.

The orchestration surface (`enqueue`, `suspend`, `cancel`, `submit_tool_result`,
`resolve_authorization`, `submit_signal`, `list_runnable`, `pending_work`, `read_events`) is
documented in [orchestration](orchestration.md), [tools](tools.md) and [events](events.md).

Callbacks are awaited with a timeout. Their errors are logged but do not undo
committed work. Event rows are authoritative; a process can die between saving an
event and delivering it to an observer. Poll with a saved cursor for recovery.


### Registration and backend capabilities

`ToolSpec.arguments` supports a Pydantic model or a validated object JSON Schema.
`execution_mode` is reserved, including serialized aliases. Tool/skill time limits
must be finite. Adapter-only tools use `handler=None`. A registered `version` and
adapter `name` identify recovery targets; change the version when execution semantics
change. Missing/mismatched targets remain unstarted rather than being blindly invoked.

`ExecutionAdapter` requires `name`, `start`, and `status`. Optional capability protocols
`CancellableExecutionAdapter` and `ReconnectableExecutionAdapter` add `cancel` and
`reconnect`. An expired remote attempt can reattach to its persisted operation ID;
reconnection never calls `start` again. Reconciliation does not adopt a queued record
while its originating run lease is live. SDK callbacks can accept an optional third
controller parameter; `ToolContext` remains plain serializable data.

Shutdown uses a total wait budget. Uncooperative external work may remain uncertain;
a local timeout does not prove it stopped. A closed store rejects new calls, and
already-running database transactions are drained before connection disposal.


### Provider streaming and retries

`EndpointConfig.stream=True` requests SSE with usage reporting. The SDK accumulates
content, reasoning, and indexed tool-call fragments into one validated `Completion`.
It exposes no partial tokens. Endpoints without tool-call streaming can use
`stream=False`; embedding requests ignore these streaming settings.

`first_token_timeout_seconds` defaults to `None`: the wait for the first data event is
then bounded by `timeout_seconds`. A local model can spend longer than a minute
evaluating a large prompt, so set a positive value only to fail faster.
`stream_idle_timeout_seconds=30` bounds gaps between events. For a streamed request
`timeout_seconds` is **not** a total budget: it bounds only the wait for the response
headers and the first chunk, after which only the idle timeout applies, so a long
generation by a slow model is not cut off mid-stream. Set
`max_generation_seconds` to impose an optional total cap on a streamed generation;
`None` (default) means liveness alone bounds it. Non-streamed requests (`stream=False`)
and embeddings keep `timeout_seconds` as the total per attempt. A stream without DONE
or a finish reason, an idle gap, or an expired total cap is an ambiguous transport
failure and its partial output is discarded.
Connect errors and connect timeouts always retry. Read failures, stalls, and dropped
streams retry only with `retry_ambiguous_transport=True`; connect exhaustion raises
`ProviderConnectionError`, while ambiguous failures raise `ProviderError`.


### Admission

`SDKConfig.admission: AdmissionConfig` defaults to disabled (`redis_url=None`).
Configure the Redis URL as a `SecretStr`, `namespace`, `busy_threshold_seconds=120`,
and `rate_limit_requeues=3`, or inject `AgentSDK(admission_gate=...)` for a custom gate.
`EndpointConfig` accepts `rpm`, `tpm`, `rpd`, and `queue_key`; unset limits select
adaptive mode. Endpoint queues cover chat, summaries, and embeddings.

`AgentSDK.queue_stats()` returns one snapshot per configured queue key, including
lane depths, running count, new-arrival ETA, cumulative admissions, target/effective
rpm, cooldown and backoff. `scope.status(conversation_id)["queue"]` contains live
position while a generation waits. `on_queue_update(snapshot)` is an optional async
observer, throttled to changed positions at most once per second per waiter.

`AdmissionGate.acquire(request, on_wait)` returns an `AdmissionLease`; each lease
is completed with `AdmissionOutcome` for success, rate limiting, error, or release.
Injected gates remain host-owned; SDK-created Redis gates close with the SDK.
See [admission](admission.md) for operation and sizing.


### Endpoint failover

`SDKConfig.model_fallbacks: tuple[EndpointConfig, ...]` defaults to empty. When
configured, endpoints are tried in order after connect-phase failure, exhausted
retryable HTTP statuses, long admission waits, or exhausted 429 requeues. Ambiguous
transport failures, protocol errors, context overflow and non-retryable rejections
do not move to a different endpoint.

`AgentConfig.failover_trip_failures=3` and `failover_cooldown_seconds=30` control
in-process circuits. An open endpoint is skipped until its cooldown elapses; after
that every request may use it again, and one qualifying failure re-opens the circuit.
When every tried endpoint was only saturated (busy or rate limited), the deferred
reason is `provider_busy` or `provider_rate_limited` and the queue ETA drives the
retry; `no_endpoint_available` means at least one endpoint was broken or its circuit
was open. Circuit state is process-local.

`EndpointConfig.context_window` optionally overrides the agent's configured window.
The SDK renders again for the endpoint it uses, caps output reservations to fit its
window, and loads context checkpoints only for that endpoint/model profile. Summary
requests follow the same routing rules. Usage records and committed generation
events contain the normalized serving endpoint; `model.endpoint.failover` records
normalized `from`, `to`, and machine `cause` fields.


## Delete and branch

`await scope.delete_conversation(conversation_id)` requires all runs and jobs to be
terminal and no live runner. Cancel unfinished work first. It refuses with
`ConversationHasBranches` while another conversation names this one as `parent_id`.
It records durable intent, deletes Qdrant points, removes SQL children in dependency
order, removes file links and now-unreferenced file rows/blobs, and deletes unshared
archive blobs. Returns SQL row, point and blob counts. Interrupted deletion retries on
the next call or maintenance cycle; a deleting conversation cannot start or resume work.

`await scope.fork_conversation(source_id, new_id, through_message_id=None)` creates a
**shared-history branch**; it copies no messages, chunks, manifests or summary text. The
new conversation points at the ancestor that owns the branch-point message
(`parent_id`, `parent_until`) and starts at `next_message_id = parent_until + 1`. Reads
resolve inherited history through the lineage; inherited rows carry no run ID and the
branch's events start at 1. The boundary must include every reply to a copied tool call
and exclude unfinished runs; an invalid boundary reports the nearest valid one. A branch
references the parent's newest summary at or before the branch point, copies only small
context checkpoints, and starts its own `archived_until` at the branch point. Creation
takes no parent run lease: a parent with a run in progress is still branchable from an
earlier completed point. Validation is bounded: it walks hot rows back to the start of
the open tool round and never loads cold segments, so branching a long archived
conversation does not read its history. The parent row is locked, and a branch cannot be
attached to a conversation that is being deleted. Depth is bounded by
`AgentConfig.max_branch_depth` (default 256). A branch always belongs to its parent's
owner; `SystemScope.fork_conversation` accepts no owner override. Creating a branch from
an inherited message attaches it to the ancestor that owns that message.


## Multi-profile and queued-turn contracts

See [Durable multi-profile SDK upgrades](sdk-upgrades.md) for the new public surface,
maintenance sequence and breaking changes. Tool/skill context uses explicit
`pass_context=True`; forks accept an atomic identity; queued requests are accepted
without taking a live runner's lease; control retries can pin `run_id`; and the global
feed survives conversation archival/deletion. Partitions isolate execution profiles,
while the host remains responsible for agent-level resource authorisation.


## Timelines, derivations and realtime calls

The design and its storage are described in
[multimodal conversations](multimodal-conversations.md). The surface:

| Object | Methods |
| --- | --- |
| `Timelines(store, lease_seconds=120, max_attempts=5, retry_base_seconds=5)` | `as_owner(owner_id)`; worker side: `claim`, `complete`, `fail`, `read_for_worker`, `sessions_of`; host sweep: `stale_pending(older_than=, limit=)` |
| `OwnerTimelines` | `create`, `get`, `list_timelines`, `configure`, `delete`, `append(..., pending=)`, `complete_beat`, `fail_beat`, `retry(timeline_id, seq)`, `lineage`, `by_client_ref`, `beat`, `beats`, `open_session`, `close`, `derivations`, `transcript`, `request`, `put_derivation`, `fail_derivation`, `changes`, `search`, `window`; reads take `follow_head=` where a single timeline may be wanted |
| `DerivationWorker(timelines, producers, files=, worker_id=, timeout_seconds=, on_complete=, on_failed=)` | `run_once(limit)`, `run_forever(stop)` |
| Producers | `ChatSummarizer(model)`, `ChatDescriber(model)`, `OpenAITranscriber(base_url, model=)`; any object with `name`, `version` and `async __call__(job) -> Produced` |
| `FileStore` | `read(owner_id, ref)`, `upload(owner_id, data, media_type=, filename=)`; `sdk.files` or `Files.open(store, config)` implements it for SDK files |
| `Files(store, blobs, attachment_config, validator=)` / `Files.open(store, config)` | `as_owner(owner_id)` → `upload(data or path=, media_type=, filename=)`, `adopt(data, file_id=, media_type=, filename=, created_at=)` (keeps an existing id when a record moves in), `get`, `read`, `stream(file_id, start=)`, `list`; `owner_of(file_id)` for a host that authorizes by itself; `sweep_stale_uploads` |
| `record_archive` | `export_record(store, files, write, owner_id=)`, `import_record(store, files, read, names)` |
| `sealing` | `seal_blobs(store, attachments=, archive=, accept_missing=)`, `blobs_sealed`, `require_sealed`; CLI `perennial-agent manage seal-blobs [--accept-missing]` |
| Projection | `ModelCard`, `ModelRegistry`, `project(...)`, `render_text(...)`, `to_chat_messages(...)` |
| Realtime | `OpenAIRealtimeSession`, `RealtimeCall`, `ConversationDelegate` |

Errors: `UnknownTimeline` for a timeline the owner cannot see, `TimelineClosed` for an
append to a closed one, and `BeatStateError` for a state change a beat does not allow
(finishing a final beat, retrying a beat that is not the failed last one, writing to a
branch a retry replaced). `ValueError` reports invalid parts, ids and limits.

