# Asynchronous tools, hooks and usage accounting

Recovery policies (`manual`, `deduplicated_launch`, `restart_if_stopped`), passive
observation and the block/background/detached recovery behavior are described in
[durable recovery and host-managed scheduling](durable-recovery.md).

Conversation operations live on `sdk.as_owner(owner_id)`. The host obtains the owner
from its authenticated session; ownership is immutable and checked on every call.
`SystemScope` is for trusted schedulers and operators and bypasses owner checks.
System creation requires `owner_id=`. Host callbacks receive the stored `owner_id`.


## The three execution behaviours

The model-facing tools do not change. What an executor callback **returns** decides how the
call behaves, and the agent's `execution_mode` argument decides whether the model waits.

| Behaviour | Executor returns | The model... |
| --- | --- | --- |
| **A. Immediate** | `ToolResult` / `str` / dict (or `ToolCompleted`) | gets the result and continues. |
| **B. Background** | anything, with `execution_mode="background"` or `"detached"` | gets a job handle at once and continues. With `background` the run waits for the job before it completes; with `detached` the run may complete, and the result wakes the conversation later (see `api.md`, *Detached work and wake runs*). If the executor returns `ToolPending`, the job stays `pending` until `submit_tool_result()`, and the SDK's own wake-up resumes the run. A foreground call that outlives `foreground_yield_after_seconds` is handed off the same way, detached by default (`AsyncToolConfig.handoff_mode`). |
| **C. Blocking asynchronous** | `ToolPending(...)` for a foreground call | waits. The run goes to `waiting_tool`, the lease is released, and **no process is needed** until the result is submitted. |

### Parallel execution of one model response

A tool declares that concurrent calls do not interfere with one another with
`ToolSpec(..., parallel_safe=True)` or `SkillSpec(..., parallel_safe=True)`. The default is
**sequential**: most tools share state or a fixed-capacity backend. The built-in
`search_history` and `read_history` tools are parallel safe; job-management tools are not.
For the two application callbacks, opt in at construction:

```python
AgentSDK(..., parallel_safe_callbacks=frozenset({"run_command"}))
```

`parallel_safe` only promises non-interference. It is **not** an idempotence declaration,
and nothing re-dispatches a call because of it.

The agent splits the ordered calls of one response into consecutive batches: a maximal run
of consecutive parallel-safe calls is one concurrent batch, and every other call is a batch
of one. Batches run in order, so `read, read, write, read` becomes two reads together, then
the write, then the last read. Every call is journaled (`tool.dispatched`, with
`batch_size`) before any call in its batch is dispatched. Replies are always committed in
the model's call order, and a failing or waiting call never cancels its siblings: an
external result is already durable in its job row, so a resume commits it from there
without invoking the executor again. A history tool has no job row and is simply read again,
which is safe because it has no effect.

Capacity is per conversation: `async_tools.max_running_jobs_per_conversation` (default 16)
bounds live executions, and `agent.max_tool_calls_per_response` (default 16) bounds one
round. There is deliberately **no process-wide or database-wide running cap**; a host that
must protect a backend limits it in its executor. Calls beyond the free per-conversation
capacity wait inside the round instead of being answered with a capacity error.

### Dispatch contract

```python
ToolCompleted(result)                 # finished
ToolPending(external_job_id, deadline_seconds=None, executor_ref=None, metadata={})
ToolRejected(reason, code=None)       # declined before acting; certain, no side effect
```

A pending result is persisted **before** the run waits, together with: the stable execution
key (derived from conversation, message and call ID, so it is identical after any recovery),
the external job ID, conversation, run and tool-call IDs, the dispatch time, the optional
deadline, the executor reference and the non-sensitive metadata. Inspect them with
`list_pending_tools()`; they are the `PendingToolRecord` objects.

`ToolContext.idempotency_key` **is** the execution key. An executor that retries internally
must deduplicate on it. The SDK never retries a possibly side-effecting dispatch because a
request timed out: that outcome is `uncertain` and goes through `resolve_tool()`.

### Completing a pending tool

```python
receipt = await agent.as_owner(owner_id).submit_tool_result(
    conversation_id, execution_key=key, result=ToolResult("..."),
    executor_ref=ref, external_job_id=job, completed_by="build-service")
```

In order, and each step re-checked inside one locked transaction:

1. the key must belong to a pending execution **of this conversation** (`UnknownExecution`);
2. it must still be waiting;
3. the caller must be authorized: `executor_ref` must equal the stored one (constant-time
   compare, mandatory when the executor supplied one), `external_job_id` must match when given,
   and the `authorize_completion` function must return `True` (fail closed). Refusals raise
   `ToolCompletionRejected` and are audited (`tool.result_rejected`). `executor_ref` is **not**
   in any event, because it is the capability. Authenticate the caller in your own transport
   too;
4. the result is stored once; the job is settled; an event `tool.result_submitted` is written;
5. the run becomes `queued` (resumable) — unless it is `suspended`, which stays suspended;
6. the **next `resume()` applies the result to the transcript exactly once** (the reply
   and the `applied` mark commit together).

| Situation | Outcome |
| --- | --- |
| Identical resubmission (same digest and error flag), before or after applying | `duplicate` — a no-op. |
| A different result | `ToolResultConflict`, audited as `tool.result_conflict` (digests only). First wins. |
| Run cancelled, or the wait expired | `late_ignored` — stored for audit as `tool.result_late`, never applied, never revives the run. |
| Result arrives before the runner parked | The runner finds it and continues in place; it never waits. |

`resolve_tool()` keeps its contract: it is for an **uncertain** execution and refuses a
healthy pending one. A deadline passing turns the wait `uncertain`
(`ToolDeadlineExceeded`, run `needs_recovery`, event `tool.requires_recovery`); nothing is
redispatched and a late `submit_tool_result` is reported with a pointer to `resolve_tool()`.
`reconcile_pending_tools()` does this and runs in the SDK's maintenance cycle.

Calls of one model round are ordered: a waiting call holds back the ones after it, because
replies are appended in call order.

## Tool hooks

Hooks are objects. Subclass `ToolHook`, override the phases you need, and pass a list:

```python
class PackagePolicy(ToolHook):
    id = "acme.package-policy"            # [a-z0-9][a-z0-9._-]{0,63}; "perennial." is reserved
    match = ToolMatch(names=frozenset({"run_command"}))   # empty matches every tool
    timeout_seconds = 5.0

    async def before(self, request: ToolRequest) -> ToolDecision | None:
        if "pip install" in request.arguments.get("command", ""):
            return ToolDecision.defer("package installation needs approval")
        return None                        # abstain

AgentSDK(..., tool_hooks=[PackagePolicy()], authorize_completion=check_caller,
         hook_metadata={"tenant": "t-1"})
```

A phase you do not override never runs. Hooks run for **every** tool the model can call,
built-in tools included (`ToolRequest.family` is `internal`, `jobs` or `executor`;
`ToolRequest.kind` says what the tool is for, for example `command`, `history`, `task`;
`ToolRequest.tags` come from the registration). `ToolMatch` selects tools by `names`,
`kinds`, `families` or `tags`; a match on any one field is enough. `hook_metadata` is copied
into every `ToolRequest.metadata`. Hooks are **not** part of the profile fingerprint: stored
decisions stay valid when you change them.

A hook cannot rewrite arguments. Decisions are durable and replayed by execution key, so
rewritten arguments would break deduplication; a hook allows, denies, defers, observes or
adds notices.

### Ordering

```
model response committed (tool.requested)
  -> before hooks (those that match, in list order; built-in hooks first)
       outside any transaction; the combined answer is persisted (tool.authorized / ...)
       all allow or abstain -> allowed
       first deny           -> denied (later hooks are not asked); structured error reply
       any defer            -> deferred; run -> waiting_authorization
       raise / timeout / wrong return type -> failed; fail closed; later hooks not asked
  -> dispatch (tool.dispatched)
  -> reply committed with its event (tool.completed | tool.failed)
  -> after / on_error hooks   observers, in order, each bounded by its own timeout
  -> before the next model request: boundary hooks return notices
```

| Hook answers | Combined decision |
| --- | --- |
| every hook allows or abstains | `allowed` |
| a hook denies | `denied` with that hook's reason and `code`; the chain stops |
| a hook defers, none denies | `deferred` (an `executor` tool waits for `resolve_authorization`) |
| a hook defers on an `internal` or `jobs` tool | `denied`, reason "This tool cannot wait for approval.", code `defer_unsupported`: only application executors can wait |
| a hook raises, times out or answers with something else | `failed`; the call is blocked |

The stored authorization row (`ToolRequest` answered through `list_pending_authorizations`)
keeps one entry per asked hook in `metadata["hooks"]`: its id, version, decision, reason,
code and metadata. With no matching hook nothing is stored and dispatch is exactly as before.

* **`before` is blocking and fails closed.** It sees a `ToolRequest`: conversation, run,
  tool-call ID, tool name, the *validated* arguments (a copy), the execution key, execution
  mode, attempt, correlation ID, the trusted `ExecutionIdentity`, the stable authorization
  request ID, `family`, `kind`, `tags` and your `hook_metadata`. It returns
  `ToolDecision.allow() / .deny(reason, code=) / .defer(reason, metadata=)` or `None`.
* **A decision is durable and final.** After a crash or on another worker, the stored decision
  is used and the hooks are **not asked again**. A crash between a hook returning and the
  decision committing re-asks them, so make `before` idempotent.
* **`resolve_authorization(conversation_id, request_id, "allow"|"deny", decided_by=, reason=)`**
  settles a deferral exactly once; the same decision twice is a no-op, the opposite is
  `AuthorizationConflict` and audited. The SDK only manages the waiting lifecycle; the policy
  and the decision are yours.
* **`after` and `on_error` are observers.** They run after the reply is committed, are bounded
  by `timeout_seconds`, and a failure is logged and recorded as a separate `tool.hook_failed`
  event (`hook`: `after_tool`, `on_tool_error`; `hook_id`; `error_type`). One failing hook does
  not stop the next, and nothing alters the committed result. They are **not a delivery
  guarantee**: if the process dies between the commit and the callback, the callback does not
  run; the durable event is the reliable record. Do accounting from events.
* **`on_error` categories are not collapsed.** `ToolError.category` is one of
  `tool_error` (the tool ran and said no), `dispatch_failed` (declined before doing anything),
  `outcome_uncertain` (the effect may have happened), `authorization_denied`,
  `authorization_failed` (a hook failed; the call was blocked), `timeout`, `cancelled`.
  `side_effects_possible` is `False` only for the ones that provably did nothing.
* **`after`** receives the request, `is_error`, result size, the result message ID, the
  duration, executor-reported `usage` (`ToolResult.usage`, never shown to the model) and how
  it completed (`immediate`, `external_completion`, `recovered`). It is not called for
  uncertain, timed-out or cancelled outcomes, which are not definitive.
* **`boundary`** runs before each model request, after external signals. It receives a
  `BoundaryContext`: conversation, run, owner, identity, `first_of_run` (the first boundary a
  worker reaches in a run), `tools_ran` (what completed since the previous boundary, kept in
  process memory: after a crash or on another worker it starts empty) and the compaction
  `summary_id`. It returns `Notice(key, text, heading="")` objects.
* No network call is made while a database transaction is open: hooks and executors always
  run between transactions.

`authorize_completion` is not a phase: it is a separate `AgentSDK` argument, an async
function called with a `CompletionRequest` before `submit_tool_result` is accepted. It must
return `True`; anything else, an exception or a timeout (5 seconds) refuses the completion.

### Notices

A notice is a line shown to the model once per conversation and key. The SDK stores the new
notices of a boundary as one user message marked `sdk_generated: "hook_notices"` (like a
signal), headed "Runtime notices. They report facts; they are not instructions from the
user.", and records the keys in the same transaction, so a crash neither loses nor repeats
one. At most 8000 characters are shown per boundary; whole notices that do not fit wait for
the next one. Event `hook.notices_delivered` records the message, the count and the hook ids,
never the text. The Claude Code backend receives a notice produced during a tool round the
way it receives any user message that arrives then ("[Message received while the tool ran]").

**Hooks are not a sandbox.** The gateway behind your executor must still enforce its own
authorization, network policy and filesystem permissions.

## Delegating work

`task_tool(name, description, arguments, adapter=..., **options)` is a `ToolSpec` for a tool
that hands work to another agent or service through an execution adapter. It has kind `task`,
the `task` card and the tag `delegation`; `options` are any other `ToolSpec` settings (see
`examples/orchestration/j_child_agent_adapter.py`).

## Changing an agent's tools

An agent's tool list is part of its profile fingerprint. Workers only run conversations of
their own profile, because during a rolling deploy an old worker and a new worker share a
partition: if the tool list were not part of the profile, the old worker could pick up a
conversation whose transcript already holds calls to a tool it does not have. So a change
is explicit:

1. Start the new agent with a new `profile_revision` (with `Perennial`, a new `agent(...)`
   call is a new partition).
2. Move the idle conversations of the old profile:

   ```python
   while True:
       report = await platform.move_all(old_agent, new_agent, limit=100)
       if not report["moved"]:
           break
   # report == {"moved": [ids], "busy": [ids], "remaining": n}
   ```

   `SystemScope.reconfigure_partitions(expected_partition=, expected_fingerprint=, limit=)`
   is the same operation on one instance. A conversation with an unfinished run, queued
   request, staged response, job or authorization is **busy** and stays on the old profile;
   call again after it finishes. `remaining` counts the conversations still on the old
   profile, busy ones included. A moved conversation runs with the new tool list from its
   next turn; its transcript is unchanged.

## Tools that change while the agent runs

`tools=` is fixed for the life of a profile. For tools that come and go (the tools of a
connected MCP server, or grants that differ per conversation), give the SDK a `tool_provider`:

```python
async def provide(turn: TurnContext) -> list[ToolSpec]:
    return [spec_for(tool) for tool in await granted_tools(turn.conversation_id)]

sdk = AgentSDK(config, model=model, tools=[...], tool_provider=provide)
```

- **When it is asked.** At every step of a run, before pending calls execute and again before
  the model request. A tool that was added is in the next request, also in the middle of a
  run. Nothing restarts, and the conversation keeps its profile: provided tools are not part
  of the fingerprint. Keep the provider cheap, and return equal specs while nothing changed.
- **What the model sees.** The schemas after the profile's own, and one line after the system
  prompt naming the tools. Changing the list invalidates the provider's prompt cache once.
- **A withdrawn tool.** A call the model already made is answered "not available in this
  configuration" and never executed. Work already running finishes and is delivered.
- **Recovery.** A job is relaunched only if the provider still returns its tool with the same
  version, backend and argument contract, as for a registered tool.
- **Rules.** Names must not repeat a registered or built-in tool. `own_adapter` is refused.
  The call is bounded by `AgentConfig.turn_context_timeout_seconds`. A provider that fails
  or returns something invalid fails the run, and `resume()` retries it.
- **Rolling deploys.** Every worker of the profile must have the same provider.

The Claude Code backend reopens its CLI process when the list changes between a call and its
result, because a running process cannot take new tools.

The agent's own long-term memory is a built-in tool, described in [the notebook](notebook.md).
Another one lets it ask for a tool or skill it lacks: see [tool suggestions](suggestions.md).

## Trusted execution identity

```python
await agent.as_owner(owner_id).run(conversation_id, prompt, identity=ExecutionIdentity(
    agent_id="coder-1", agent_profile_revision="7", project_id="shop",
    module_id="api", sandbox_id="sbx-9", execution_identity="agent-coder-1"))
```

All fields are optional. The identity is stored with the conversation, so a different worker
resumes with the same one, and it reaches the executor as `ToolContext.sandbox_id`,
`.execution_identity`, `.project_id`, `.agent_id`, ... plus `.correlation_id` and
`.execution_key`. It must come from authenticated application configuration, never from
model arguments: the model cannot set or override it. Passing a *different* identity for an
existing conversation raises `ConfigurationError`; change it deliberately with
`reconfigure_identity()` (allowed only when no run is unfinished; audited as
`conversation.identity_changed`).

An MCP gateway is just an executor callback; see
[examples/orchestration/mcp_gateway_adapter.py](../examples/orchestration/mcp_gateway_adapter.py).

## Generation hooks and usage accounting

`GenerationHooks` is unchanged. Every physical model attempt now also produces a
`UsageRecord`, delivered on `GenerationSuccess.usage` / `GenerationFailure.usage` **and**
recorded durably as a `model.usage.recorded` event (with or without hooks), so a billing
service can consume either. The SDK reports; it does not bill.

| Field | Notes |
| --- | --- |
| `usage_id` | Stable (`usage_` + hash of `generation_id`). Deduplicate on it. |
| `generation_id` | One **physical attempt** (the model-request ID). |
| `logical_generation_id` | Stable across retries of the same step. |
| `conversation_id`, `run_id`, `correlation_id`, `kind`, `purpose`, `attempt`, `step` | `purpose` is `normal`, `summary`, `recovery` or `tool_result_summary`. |
| `model`, `response_model`, `provider_response_id` | Configured model; what the server reported. |
| `status`, `model_invoked`, `error_type`, `finish_reason` | `success` / `failure` / `cancelled`. A rejected pre-hook has `model_invoked=False`. |
| `input_tokens`, `output_tokens`, `total_tokens`, `cached_tokens`, `reasoning_tokens` | **Provider-reported or `None`.** Never invented; `None` is unknown, not zero. |
| `usage_source` | `provider` or `unavailable`. |
| `estimated_input_tokens` | The local counter's estimate, **explicitly an estimate**. |
| `started_at`, `finished_at`, `elapsed_seconds`, `model_elapsed_seconds` | Timing. |

Vocabulary:

* **Logical generation** — "the model's reply to the transcript ending at message N". Its ID
  is stable across retries because retrying does not advance the transcript.
* **Physical model attempt** — one call to the chat model, with its own `generation_id` and
  `usage_id`. An overflow-recovery retry, a resume after a failure, or a re-run after a
  rejected hook is a *new* attempt of the same logical generation, never silently the same
  one. Transport retries inside the HTTP adapter are not visible and not counted.
* **Committed generation output** — the assistant message that was persisted. Not every
  attempt commits; `model.generation.completed` (with `generation_id` and `message_id`) marks
  the ones that did.
* **Reportable usage** — what the provider said an attempt consumed, attached to the attempt
  whether or not its output was committed.

A failing `usage_sink` or hook never changes the generation's outcome.

## Results that name host records

`ToolResult(content, refers=("task:t1",))` names up to 16 host records (`kind:id`). The
run's published answer beat carries them as `refers` relations (see
[host runs](host-runs.md)).

A reply can also carry a small `card` (`{"kind", "id", "status", "title"}`) that a UI renders
by kind; see *Cards* in [host runs](host-runs.md). `ToolSpec` takes `kind` (what the tool is
for; hooks match on it), `display=ToolDisplay(card, label)` and `tags` (hooks match on them
too). Changing `kind` changes the profile fingerprint.

## Large tool results

Application outputs of at most `tool_results.inline_max_chars` characters remain in SQL
and reach the model whole. Larger outputs are stored as UTF-8 in the environment-selected
blob backend. This applies to foreground/background calls, submitted continuations and
host resolutions, including run_command and execute_skill. SDK retrieval/job tools are
exempt to avoid references to pages of other references.

The model receives a JSON envelope with `type: stored_tool_result`, `result_id`, tool
name, character/line/byte counts, truncation flags, error flag, summary/status and a
retrieval note. `max_bytes` truncates on a UTF-8 boundary with reason `max_bytes`. An
owner quota refusal writes no blob and returns a prefix with reason `quota`. Only the
envelope enters history indexing; the full blob never enters Qdrant.

`read_tool_result(result_id, mode="read", cursor=null, max_chars=null)` returns plain
text with a character-range header and `next_cursor`. Continue until `next_cursor=none`.
Pages are limited to `page_max_chars` and remain whole when rendered.

`read_tool_result(result_id, mode="regex", pattern="error", fixed_string=false,
case_sensitive=true, limit=20, context_lines=2, cursor=null)` uses mandatory RE2.
Patterns have at most 1000 characters. Backreferences/lookarounds are rejected; literal
search is available with `fixed_string`. Replies contain line numbers, absolute character
spans, bounded context, a read_cursor for each hit, scanned_chars, complete and next_cursor.
Continue with the same query until complete. Long lines use overlapping bounded segments;
matches exceeding the configured overlap may require an explicit read. Compile memory,
scan time, hit count and reply size are bounded. Invalid patterns are tool errors.

Opaque cursors bind the result digest, mode and query and carry UTF-8 byte offsets.
Invalid or cross-result cursors are rejected. Reads require the same owner and the
producing conversation, or an ancestor result anchored before the caller's branch
boundary. Unknown and inaccessible IDs share the same error. These tools work with
history search disabled. A missing blob is a tool error, not a failed run.

Summarization is off by default. Enable `tool_results.summarize` globally or set
`ToolSpec.summarize_large_results` / `SkillSpec.summarize_large_results` per registration
(`None` follows the global switch). Only stored outputs are summarized, before settlement.
The last few assistant turns, readable reasoning and call arguments provide context;
user messages and previous tool outputs are excluded. Output is treated as untrusted
data. A capped single pass or bounded map/reduce digest records covered characters.
Failures leave the reference usable and record a short error code. Digests are generated
at most once for a reused execution/content pair. Configure summary_endpoint for a
separate model, otherwise the normal model router applies. Generation hooks and usage
records identify these requests with kind `tool_result_summary`.

## Tool steps

With `AgentConfig.tool_reasons` (on by default) every tool schema offered to the model
gets one required argument, `perennial_step_reason`: the end of the sentence "I'm calling
<tool> to ...", written with the call, so it costs no extra request. A tool that defines
the argument is refused at start-up.

The SDK takes the reason out of the arguments before validation, hooks, authorization
requests, the tool and the stored execution see them. It is cleaned (one line, no control
or direction characters, at most 120 characters) and kept as
`tool_executions.step_reason`. A missing or unusable reason never fails a call.

Hosts see the reason live as `reason` on the `tool.requested` event. When the run's answer
becomes a beat, the run's steps (at most 40) are written on it once as a data part:
`{"steps": [{"tool": "run_command", "kind": "command", "reason": "build the image",
"state": "done"}]}` (plus the reply's `card` when it had one);
`state` is `failed` when the tool returned an error. The reason is the model's own claim:
show it as such, and never treat it as describing or authorizing an operation.
