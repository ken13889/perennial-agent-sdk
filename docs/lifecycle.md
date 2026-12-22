# Run lifecycle and state machine

Three states live at three levels and are never conflated.

| Level | Column | Meaning |
| --- | --- | --- |
| Conversation | `conversations.status` | A display mirror of the active run (plus `model_call` / `tool_call` while working). |
| **Run** | `runs.status` | **The authority.** The state machine below. |
| Tool execution | `tool_executions.status` | Per call: `prepared → running → completed`; also `waiting`, `background`, `uncertain`. |

`status()["run_state"]` is the run state. `RunResult.status` is the run state when the call
returned (`paused` stands for the SDK-initiated pauses listed below).

## Run states

| State | Means | Who moves it on |
| --- | --- | --- |
| `queued` | Accepted and runnable; no runner holds it. Also the state after a result or decision arrives. | A worker calls `resume()` (or `run()` for a new request). |
| `running` | A runner holds the conversation lease. | The runner. |
| `waiting_tool` | An external executor **accepted** a job and the SDK is waiting for its result. This is ordinary, not uncertain. | `submit_tool_result()` → `queued`. |
| `waiting_authorization` | A `ToolHook.before` hook **deferred** the call before any side effect. | `resolve_authorization()` → `queued`. |
| `suspended` | Paused on purpose, at a safe boundary, because someone asked. | `resume()`. |
| `paused` | The SDK paused with a reason (`step_limit`, `context_configuration_required`, `awaiting_background_jobs`, `model_stalled`, ...). | The host (or the SDK's own wake-up for `awaiting_background_jobs`). |
| `needs_recovery` | An effect **might** have happened and nobody knows the outcome. | `resolve_tool()` then `resume()`. |
| `failed` | A model or SDK error stopped the run. Resumable. | `resume()`. |
| `interrupted` | The host's task was cancelled mid-run. Resumable. | `resume()`. |
| `completed` | Terminal. Frees the conversation for a new request. | — |
| `cancelled` | Terminal. Frees the conversation for a new request. | — |

An ordinary pending job is **not** an uncertain side effect: `waiting_tool` never needs
`resolve_tool`. `needs_recovery` is what a *lost* answer looks like.

```mermaid
stateDiagram-v2
    [*] --> queued: enqueue()
    [*] --> running: run()
    queued --> running: resume()
    running --> completed: final answer
    running --> waiting_tool: executor accepted a job
    running --> waiting_authorization: ToolHook.before deferred
    running --> suspended: suspend() at a safe boundary
    running --> paused: step limit / context / background jobs
    running --> needs_recovery: outcome unknown
    running --> failed: model error
    running --> interrupted: host task cancelled
    waiting_tool --> queued: submit_tool_result()
    waiting_tool --> needs_recovery: deadline passed
    waiting_authorization --> queued: resolve_authorization()
    waiting_tool --> suspended: suspend()
    waiting_authorization --> suspended: suspend()
    suspended --> running: resume()
    paused --> running: resume()
    needs_recovery --> running: resume() after resolve_tool()
    failed --> running: resume()
    interrupted --> running: resume()
    queued --> cancelled: cancel()
    running --> cancelled: cancel() at a safe boundary
    waiting_tool --> cancelled: cancel()
    suspended --> cancelled: cancel()
    completed --> [*]
    cancelled --> [*]
```

The full table is `perennial_agent.RUN_TRANSITIONS`. It is enforced where the state is
written (`Store.set_run_status` and the control transactions raise `RunStateError` for an
undefined move), and a test replays a busy conversation's event log through it. Re-asserting
the current state is allowed; `completed` and `cancelled` are final.

## Suspension

`await sdk.suspend(conversation_id, reason=...)`:

1. **Persist the request** (`runs.suspend_requested_at`, event `agent.run.suspend_requested`).
2. A run that is not executing — queued, waiting, recovering, or abandoned by a dead worker —
   becomes `suspended` immediately. A live runner finishes what is in flight, then:
3. at the next **safe boundary** (after a model response is recorded, after a tool's reply is
   committed, between two calls of one round, or when it is about to wait) it records the
   continuation state, sets `suspended`, and
4. **releases the lease**; `run()` / `resume()` returns `RunResult(status="suspended")`.

An in-flight model request or tool call is never discarded: the request is applied after
it completes. A run whose final answer is already committed completes instead of
suspending. `resume()` clears the request and continues from the exact stored position:

* a tool call the model already produced is **not regenerated**;
* a tool with an uncertain outcome is **not redispatched** (`resume()` raises
  `RecoveryRequired` again until `resolve_tool()`);
* a committed model response is **not requested again**;
* a pending tool reference is **kept**; if the result has not arrived the run goes straight
  back to `waiting_tool` without a model call;
* a tool result is **applied at most once**.

A `suspend()` that arrives while the run is waiting converges: the run rests in `suspended`
instead of `waiting_tool`, and a result submitted meanwhile is stored but does not wake it.

## Cancellation

`await sdk.cancel(conversation_id, reason=...)` has three durable stages, reported by
`CancelReceipt.state`:

| Stage | Meaning |
| --- | --- |
| `requested` | Recorded (`agent.run.cancel_requested`). A live runner will act at its next safe boundary. Executions it waits on are asked to stop now. |
| `acknowledged` | A runner saw it and is winding down (`agent.run.cancel_acknowledged`). |
| `cancelled` | Terminal (`agent.run.cancelled`). No further work is scheduled; the conversation can start a new run. |

With no live runner `cancel()` performs all three. The finalization is idempotent and
crash-safe: the run only becomes `cancelled` in its last transaction, so a crash in between
leaves a recorded request that `resume()` (or another `cancel()`) finishes.

**Cancellation does not roll anything back.** Pending jobs become `uncertain`
(`CancelledByHost`) — the executor may have done the work — every unanswered tool call gets
an error reply saying so (the transcript stays valid for the next run), and a result that
arrives afterwards is recorded as *late* and never applied (`late_ignored`).

## Waiting for a tool (blocking asynchronous execution)

```mermaid
sequenceDiagram
    participant W as Worker A
    participant S as SDK / database
    participant X as External executor
    participant P as Platform / scheduler
    participant B as Worker B
    W->>S: model asks for run_command
    W->>S: ToolHook.before (optional) -> allow
    W->>X: dispatch (idempotency key = execution key)
    X-->>W: ToolPending(job id, deadline, executor_ref)
    W->>S: ONE transaction: continuation row, job=pending, tool=waiting, event
    W->>S: run -> waiting_tool, release lease
    Note over W: Worker A may now exit. No process polls anything.
    X-->>P: build finished
    P->>S: submit_tool_result(key, result)  [any process]
    S->>S: store result once, settle job, run -> queued, event
    P->>B: schedule resume
    B->>S: resume(): apply result once, continue the model loop
```

## Waiting for an authorization

```mermaid
sequenceDiagram
    participant R as Runner
    participant H as before hook
    participant S as SDK / database
    participant A as Approver (your app)
    R->>H: ToolRequest (validated args, identity, keys)
    H-->>R: defer(reason)
    R->>S: authorization row (stable request id) + run -> waiting_authorization
    Note over R: runner released; nothing is dispatched
    A->>S: resolve_authorization(request id, allow | deny)
    S->>S: decision stored once, run -> queued
    R->>S: resume(): allow -> dispatch once; deny -> structured error reply, never dispatched
```


Generation gates pause runs with `awaiting_generation_gate`. The pause and retry
wakeup commit atomically, including for summary requests and foreground-only
configurations. No model invocation or step is charged to a refusing hook. Manual
`scope.resume(conversation_id)` retries immediately. The Responses adapter keeps the
response non-terminal and exposes `incomplete_details.reason` while the gate is closed.
A model plan's usage limit is the same kind of pause with its own reason,
`awaiting_usage_limit` (see [Claude Code](claude-code.md#when-the-plans-limit-is-reached)).

## After a restart or crash

All run state is in the database. Without any call, the scheduler still resumes paused
runs that have a pending wake-up (generation gates, usage limits, background results).
Runs that were executing are not restarted on their own: call
`await sdk.as_system().resume_unfinished()` once the SDK has started.

| Reported `reason` | `action` |
| --- | --- |
| `queued`, `interrupted`, `runner_lost`, `cancel_pending` | `resuming` in the background, `max_concurrent_resumes` at a time |
| `leased` (still `running` under an unexpired lease) | `resuming_after_lease`: retried until the lease expires; a live runner keeps it |
| `awaiting_usage_limit` | `resuming`: the usage-limit hold is removed |
| `needs_recovery`, `failed` | `needs_attention`: not resumed |

Suspended runs and runs waiting for a tool result or an authorization stay as they are.
Nothing committed is repeated; a tool call whose outcome is unknown is never redispatched.
A host with its own workers should use `list_runnable()` instead.
