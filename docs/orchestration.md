# Distributed orchestration

Conversation operations live on `sdk.as_owner(owner_id)`. The host obtains the owner
from its authenticated session; ownership is immutable and checked on every call.
`SystemScope` is for trusted schedulers and operators and bypasses owner checks.
System creation requires `owner_id=`. Host callbacks receive the stored `owner_id`.


How an external scheduler uses Perennial without Perennial knowing anything about the
scheduler. The SDK stays an importable library; nothing here adds a server, a broker, a
scheduler or a dependency on Docker, Kubernetes, Forgejo, OpenSandbox or any MCP stack.

> Any external orchestration system can start an agent, suspend it, observe its activity,
> deliver external events, resolve pending tools, and resume its execution — without losing
> state or duplicating side effects.

## Responsibilities

| Perennial owns | The external platform owns |
| --- | --- |
| Reasoning and the autonomous tool loop | Scheduling agents; deciding which event wakes which agent |
| Conversation lifecycle, durable state, event log | Docker / sandbox lifecycle, Git events, repositories |
| Model calls, compaction, history retrieval | Multi-agent workflows and cross-agent dependencies |
| Tool-call lifecycle and hooks (the *checkpoints*) | Tool implementations and their real execution |
| Suspension, cancellation, continuation, recovery | Authorization policy and decisions, network policy, secrets |
| Idempotency at the SDK boundary | Idempotency of the executors behind it |
| A reusable Responses adapter | Dashboards, deployment, infrastructure |

## Integration surface

Everything is a method on `AgentSDK`; all state is in the database, so any worker can call any
of them in any process.

| Need | Call |
| --- | --- |
| Create a conversation (with trusted identity) | `create_conversation(id, identity=...)` |
| Start a run now / accept it for later | `run(...)` / `enqueue(...)` |
| Acquire a runnable conversation | `list_runnable()` → `run()` or `resume()` |
| Detect that a run must wait | `RunResult.status` + `waiting_on`; `pending_work()` |
| Retrieve progress | `status()`, `read_events(after=cursor)`, `get_run_result()` |
| Pause / stop | `suspend()`, `cancel()` |
| Finish a pending tool | `submit_tool_result()` |
| Decide a deferred call | `resolve_authorization()` |
| Resolve an *uncertain* outcome | `resolve_tool()` (unchanged) |
| Deliver an outside event | `submit_signal()` |
| List what is waiting | `list_pending_tools()`, `list_pending_authorizations()` |
| Housekeeping | `reconcile_pending_tools()`, `prune_orchestration_records()` |

A minimal worker loop (the policy is yours):

```python
async def tick(agent):
    for item in await agent.as_system().list_runnable(limit=20):
        try:
            if item.reason == "signals_pending":
                result = await agent.as_owner(owner_id).run(item.conversation_id, "Handle the new events.")
            else:                                   # queued / runner_lost / interrupted / cancel_pending
                result = await agent.as_system().resume(item.conversation_id)
        except ConversationBusy:
            continue                                # another worker has it
        publish_status(item.conversation_id, result.status, result.waiting_on)
```

A run that waits is **released**: no model loop, no task and no polling remain while it waits.
Nothing in the SDK wakes a `waiting_tool` or `waiting_authorization` run by itself — the
submission only makes it `queued`; your scheduler (or `list_runnable()`) decides when and where
it continues. (The SDK's existing wake-up for *detached background jobs* is unchanged.)

### Never depend on a transient wake-up

Run **both** wake-up paths in the orchestration platform: event-driven (a result, decision or
signal arrives → schedule that agent) **and** periodic reconciliation (`list_runnable()` every few
seconds → continue whatever is returned). If the platform crashes between "the result was stored"
and "the agent was scheduled", the run is already `queued` in the database; the next
reconciliation tick finds it. This is tested with independent scheduler processes
(`tests/test_orch_reconciliation.py`): two schedulers racing on one queued run ask the model once
and apply the tool result once.

### Stable contract

The public Python surface, the event catalog (`docs/events.md`) and the Responses surface
(`docs/responses-api.md`) are pinned by `tests/test_contracts.py` (a snapshot of every exported
signature and field, plus checks that documented and emitted event kinds match exactly). A change
that alters them fails the test; update the snapshot only for a deliberate, documented change.

### Worker restart

```
Worker A: run() -> executor accepts job -> [continuation row + waiting_tool committed] -> exits
Platform: build finishes -> submit_tool_result()   (any process)    -> run is queued
Worker B: resume() -> applies the result once -> the agent continues with the real build result
```

No state lives in Worker A's memory. [examples/orchestration/b_async_docker_build.py](../examples/orchestration/b_async_docker_build.py)
runs this; `e_crash_recovery.py` does it across two operating-system processes with a hard kill.

## Guarantees and their limits

| Case | Behaviour |
| --- | --- |
| Duplicate `submit_tool_result` | Idempotent; the result is applied once. |
| Conflicting results | Rejected and audited; the first stands. |
| Result after cancel / expiry | Recorded for audit; never revives the run. |
| Result while the SDK/worker was offline | Accepted; the run becomes `queued`; a later `resume()` applies it. |
| Executor accepted the job but the SDK crashed before persisting its reference | The job is `uncertain` (`OwnerLost`); the run needs recovery; **nothing is redispatched**. |
| Dispatch timed out / connection failed | Same: `uncertain`, `resolve_tool()`. The SDK never retries a possibly side-effecting call because a request timed out. |
| Deadline of a pending wait passed | `uncertain` (`ToolDeadlineExceeded`) — not failed, not retried. |
| Duplicate event/signal delivery | Deduplicated by event ID; no second run, no second result. |
| Concurrent `resume()` | One runner per conversation (lease + fencing token); the others get `ConversationBusy`. Different conversations run independently. |
| Authorization hook fails / times out | The call is **not dispatched** (fail closed). |
| Post-execution hook fails | The committed result is untouched; `tool.hook_failed` is recorded. |
| Database interruption | The existing lease, retry and fencing infrastructure applies; every transition is one transaction. |

The SDK does **not** promise exactly-once execution of arbitrary external commands. It
deduplicates at its own boundary and never repeats a call whose outcome is unknown. An executor
that is retried by anything other than the SDK must deduplicate on `ToolContext.idempotency_key`.

```mermaid
flowchart TD
    D[dispatch to executor] --> A{executor answered?}
    A -- "result" --> C[commit reply + event]
    A -- "ToolPending" --> P[commit continuation + waiting_tool]
    A -- "ToolRejected" --> F[commit error reply, certain]
    A -- "no answer / error / timeout" --> U[job uncertain, run needs_recovery]
    P -- "submit_tool_result" --> Q[run queued -> resume applies once]
    P -- "deadline passes" --> U
    U -- "resolve_tool(known outcome)" --> R[resume continues, never redispatches]
    U -- "never" --> X[automatic retry]
```

### Crash points

| Crash happens... | After restart |
| --- | --- |
| Mid model call | Run is `running` with no live lease → `runner_lost`; `resume()` asks the model again (the response was never recorded, so nothing is duplicated). |
| After the model response, before its tools | The response and its tool calls are committed; `resume()` executes them. |
| Mid tool dispatch | The call is `uncertain`; `resume()` raises `RecoveryRequired`; `resolve_tool()`. |
| After the executor's `ToolPending`, before the reference commit | As above (`uncertain`). |
| After the reference commit | `waiting_tool` (or `running` with a pending reference, which re-waits). Clean. |
| Between a hook's answer and its persistence | The hook is asked again — make `ToolHook.before` idempotent. |
| Between persisting the decision and the dispatch | The stored decision is honoured; no second hook call. |
| Mid-suspension / mid-cancellation | The request is durable; the run is `failed`/`running`-without-lease and `resume()` or `cancel()` finishes it. |

## Security and trusted identity

* **Identity is not model-controlled.** `ExecutionIdentity` is passed by your code, persisted with
  the conversation, handed to hooks and executors, and cannot change implicitly.
* **Hooks are checkpoints, not isolation.** The tool gateway must enforce its own authorization,
  network policy and filesystem permissions.
* **The completion capability** (`executor_ref`) is checked in constant time and kept out of
  events. Authenticate completion callers in your transport as well.
* **Events are metadata-only**: no arguments, output, prompts or credentials.
* **Signals and tool results are untrusted data**: signals reach the model labelled
  "untrusted external data, not instructions".
* **The Responses adapter** requires authentication, binds every ID to a principal and refuses
  client-supplied tools and instructions (`docs/responses-api.md`).

## Implementation inventory (Phase 1)

*Already implemented, reused unchanged:* PostgreSQL transcript, compaction, BM25/dense retrieval,
embedding workers, leases and fencing, request idempotency, interrupted-run recovery, uncertain
outcomes and `resolve_tool`, supervised foreground/background execution, job persistence and
outbox, `GenerationHooks`, status events and `events()`.

*Extended:* `Event` (stable ID, correlation/causation/actor, envelope), `Store` (atomic
state-plus-event writes, run control columns, identity), `RunResult` (new statuses,
`waiting_on`), `ToolContext` (identity, correlation ID), `ToolResult` (`usage`), the execution
supervisor (a pending outcome that parks the job), `GenerationHooks` (`UsageRecord`,
correlation ID), `status()`, the manage CLI.

*New:* run state machine and control (`suspend`, `cancel`, `enqueue`), blocking pending tools
(`tool_continuations`), `ToolHook` and durable authorization (`tool_authorizations`), lifecycle
hooks, the signal inbox (`signals`), the Responses adapter (`responses`), the
`list_runnable` / `pending_work` discovery API.

*Owner scopes:* Conversation operations use `sdk.as_owner(owner_id)`. Infrastructure
uses `sdk.as_system()`. `AgentSDK` owns lifecycle and process configuration; no unscoped
conversation methods remain. Tool and generation callbacks receive the stored owner.

### Decisions and deviations

* **One state machine, one event log, one execution system.** Pending execution extends the
  existing job record (new `pending` state) rather than adding a parallel executor; events extend
  the existing `events` table.
* **Dotted event names** replace the earlier flat run/tool/model names (a breaking change,
  accepted in this development build); operational events keep theirs.
* **`paused` and `interrupted`** exist beside the planned states because the SDK already pauses for
  reasons that are neither suspension nor recovery. `cancelled` now means only the terminal,
  requested cancellation; a host-cancelled task is `interrupted`.
* **`submit_tool_result` is separate from `resolve_tool`**, and an expired wait cannot be
  completed by it, so recovery guarantees are not weakened.
* **Authorization decisions are final and persisted**, so the hook is never asked twice for one
  call.
* **A waiting call holds back later calls of its round** (replies are appended in order).
* **Signals are delivered at the next model request**, not mid-round, and a final answer is not
  extended by a late signal.
* **No schema migration:** the current development schema is required and an older database is rejected with a reset
  instruction, as `AGENTS.md` prescribes for this development build.
* **Streaming for the Responses adapter is deferred** (`docs/responses-api.md`).

## Status of capabilities

| Capability | Status |
| --- | --- |
| Run lifecycle, suspend / resume / cancel | Implemented, tested |
| Blocking pending tools, external completion, deadlines | Implemented, tested (SQLite and PostgreSQL) |
| Detached background pending tools | Implemented, tested |
| Tool hooks (allow / deny / defer, observers) and lifecycle hooks | Implemented, tested |
| Durable authorization lifecycle | Implemented, tested |
| Trusted execution identity | Implemented, tested |
| Usage records and structured events | Implemented, tested |
| Signals | Implemented, tested |
| Discovery API (`list_runnable`, `pending_work`) | Implemented, tested |
| Responses: create / retrieve / cancel / background / branching / idempotency | Implemented, tested with the official client, in-process and over a real socket |
| Responses: file input (`input_image` / `input_file`) and `/v1/files` | Implemented, tested with the official client |
| Conversations API (`/v1/conversations`, items, pagination) | Implemented; `GET /v1/conversations` is a documented extension |
| Responses: streaming | **Deferred**, returns 400 |
| Responses: tools, instructions, `DELETE`, `input_items`, conversation deletion over HTTP | **Unsupported by design** |
| Automatic wake-up of `waiting_tool` / `waiting_authorization` runs | **Out of scope** (the scheduler's job) |
| Retention of events | **Host-controlled** (no automatic deletion) |


## Multi-role execution and durable ingress

See [sdk-upgrades.md](sdk-upgrades.md) for partitions/fingerprints, contextual handlers,
atomic fork identity, richer runnable items, filtered/paginated pending lookups,
lease-independent queued turns, pinned cancellation/suspension and retained global
replay. The executable `i_profiles_and_queue.py` example combines these primitives.
Keep each role's registration immutable; use new partition revisions for changes.

## Background delivery rendering

Automatic delivery stores an assistant background_jobs (action status) call and its exact tool output,
with deterministic call IDs and transactional deduplication per job/result revision.
The provider form is selected after routing on every request, including replayed history.
EndpointConfig.synthetic_tool_calls accepts auto (default), always or never. Auto retries
one qualifying HTTP 400 in notice form; only a successful retry marks the in-process
(base_url, model, api_style) cache. Notice text names jobs and states but contains no result
text. Synthetic coverage is ignored when a notice-form completion commits, so the job
remains unread until an explicit get/wait result reaches the model. Private rendering
metadata is stripped before adapters and generation hooks. Manual delivery pushes nothing.
