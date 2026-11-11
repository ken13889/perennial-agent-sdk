# Implementation Task: Extend Continuum Agent SDK for Distributed Agent Orchestration

## 1. Project objective

You are working on **Continuum Agent SDK**, an asynchronous Python agent runtime with durable PostgreSQL conversations, automatic context compaction, Qdrant-based historical retrieval, supervised tool execution, and crash recovery.

We are building a separate **Local Agentic Coding Platform** that will use this SDK as its agent execution engine.

The platform's infrastructure will eventually include:

- OpenSandbox with Kata Containers and Firecracker.
- Kubernetes (K3s) and Docker-based workloads.
- A local Forgejo Git server.
- Independent sandboxes containing code-server and development tools.
- A shared project infrastructure with databases, APIs, and other services.
- Centralized agent scheduling and execution.
- A platform-wide event and trigger engine.
- REST and MCP interfaces for human and AI-driven operations.
- A local OpenAI-compatible Responses endpoint.

Your task is to extend Continuum so it can integrate cleanly into this architecture.

**Important:** You are modifying the SDK, not building the orchestration platform.

The SDK must remain independently usable by other Python applications.

The primary design goal is:

> Any external orchestration system should be able to start an agent, suspend it, observe its activity, deliver external events, resolve pending tools, and resume its execution without losing state or duplicating side effects.

### Fundamental architectural boundary

**Continuum owns:**

- Agent reasoning and autonomous tool loops.
- Conversation lifecycle.
- Durable conversation and execution state.
- Model invocation.
- Context compaction and history retrieval.
- Tool call lifecycle.
- Pre/post/error hooks.
- Execution suspension and continuation.
- Conversation event persistence.
- Idempotency and recovery.
- A reusable Responses API adapter.

**The external orchestration platform owns:**

- Scheduling agents.
- Deciding which external events trigger which agents.
- Docker and sandbox lifecycle.
- Git events and repository management.
- Multi-agent workflows.
- Agent profile and skill distribution.
- Network policy enforcement.
- Tool implementations and their actual execution.
- Cross-agent dependencies and global permissions.
- Dashboard, deployment, and infrastructure management.

Continuum must never depend directly on Forgejo, Docker, Kubernetes, OpenSandbox, or a particular MCP implementation.

Use interfaces and dependency injection.

---

## 2. First inspect the existing codebase

Before making modifications:

1. Read the current README and architecture documentation.
2. Inspect `AgentSDK`, `SDKConfig`, `ToolContext`, `ToolResult`, and `Event`.
3. Inspect the existing generation hooks.
4. Inspect supervised foreground/background tool execution.
5. Inspect job persistence, execution journals, leases, fencing, recovery, and idempotency.
6. Inspect `run()`, `resume()`, `status()`, `events()`, and `resolve_tool()`.
7. Inspect database migrations and test coverage.
8. Identify existing interfaces that can be extended rather than duplicated.

Create a brief implementation inventory identifying:

- Already implemented requirements.
- Requirements requiring extensions.
- Truly new components.
- Existing public APIs that must be preserved.

Do not rewrite working components unnecessarily.

Preserve the SDK's existing context compaction, PostgreSQL transcript, BM25/dense retrieval, embedding workers, and recovery behavior.

---

# 3. Durable agent lifecycle management

Extend the SDK to support external scheduling and event-driven execution.

### Required capabilities

An external application must be able to:

- Create a conversation.
- Start an agent run.
- Inspect the current state.
- Request cooperative suspension.
- Resume a suspended run.
- Cancel a run.
- Add an external signal.
- Determine whether a conversation has pending work.
- Resume an agent after a process or machine restart.
- Identify runs awaiting external tools or authorization.
- Retrieve completed execution results.

### Proposed states

Separate conversation state, run state, and individual tool execution state.

A run should support logical states equivalent to:

```text
queued
running
waiting_tool
waiting_authorization
suspended
needs_recovery
completed
failed
cancelled
```

You may adapt the internal naming to fit the existing state machine.

Do not conflate these states:

- `waiting_tool`: An external executor accepted a job, but the result is not available.
- `waiting_authorization`: A tool is deliberately blocked pending a policy decision.
- `needs_recovery`: An external side effect might already have occurred, and its outcome is uncertain.
- `suspended`: The run was paused intentionally at a safe boundary.

An ordinary pending job is not an uncertain side effect.

### Suspension requirements

Suspension must be cooperative and durable.

When suspension is requested:

1. Persist the request.
2. Reach a safe execution boundary.
3. Record all necessary continuation state.
4. Transition to `suspended`.
5. Release the active runner lease.
6. Return control to the caller.

Never discard an in-flight tool call or model response.

If the model request or external tool cannot be interrupted safely, record the suspension request and apply it at the next safe point.

### Resume requirements

`resume()` must restore the exact logical continuation point.

It must not:

- Regenerate a previously committed tool call.
- Redispatch an external command with uncertain outcome.
- Duplicate previously recorded model output.
- Lose pending tool references.
- Reapply an already committed tool result.

Preserve the existing lease and fencing mechanism.

Only one active runner is permitted per conversation.

Different conversations must remain independently executable.

### Cancellation

Add cooperative cancellation with durable state.

Cancellation means that the SDK will stop scheduling additional work and attempt to cancel active operations when supported.

Do not claim that cancelling a run guarantees rollback of already executed commands.

Document the distinction between cancellation requested, cancellation acknowledged, and terminal cancellation.

---

# 4. Durable asynchronous tool execution

The existing SDK already supports supervised foreground/background execution.

Extend it rather than introducing another incompatible execution system.

We need three behaviors.

### A. Immediate execution

The tool completes and returns its result.

The SDK records the result and continues the model loop.

### B. Detached background execution

The external executor starts a job and returns a job reference.

The model may continue while that job runs.

Preserve the existing supervised background behavior, including job inspection and configurable foreground-to-background handoff.

### C. Blocking asynchronous execution

This is the important new capability.

A tool dispatches a long-running external operation, but the agent cannot continue until the operation finishes.

Example:

```text
Agent requests Docker image build
       |
SDK dispatches tool
       |
Executor returns pending job ID
       |
SDK saves waiting_tool
       |
Agent runner is released
       |
External platform builds image
       |
Completion event arrives
       |
SDK records final tool result
       |
Scheduler resumes agent
       |
Agent continues with actual build result
```

No continuously running agent process should be required while waiting for the external job.

### Tool dispatch contract

Define a typed result representing:

```text
completed
pending
rejected
```

A pending result should include:

- Stable execution key.
- External job ID.
- Conversation ID.
- Run ID.
- Tool call ID.
- Dispatch timestamp.
- Optional deadline.
- Executor reference.
- Optional non-sensitive metadata.

These fields should be persisted before transitioning into the waiting state.

The stable execution key must not change across recovery of the same logical tool operation.

### Tool completion

Provide a public method equivalent to:

```python
await agent.submit_tool_result(
    conversation_id=conversation_id,
    execution_key=execution_key,
    result=tool_result,
)
```

This is a proposed interface. Adapt its name and implementation to the existing SDK.

Retain the current `resolve_tool()` contract for uncertain outcomes. Do not silently overload its meaning if that would weaken recovery guarantees.

The completion method must:

1. Validate the execution key.
2. Verify that the tool is awaiting completion.
3. Verify the authorized caller.
4. Persist the result.
5. Apply the result at most once.
6. Transition the run to a resumable state.
7. Persist an event indicating that the run can continue.

Repeated submissions of the identical result must be idempotent.

Conflicting submissions must be rejected and audited.

A late result must not revive a cancelled or superseded run.

### Important guarantees

Do not promise exactly-once execution of arbitrary external commands.

Provide durable deduplication at the SDK boundary and retain existing uncertain-outcome recovery.

External executors must guarantee their own idempotency if automatic dispatch retries are permitted.

Never retry a potentially side-effecting tool merely because an HTTP request timed out.

---

# 5. Tool execution hooks

The SDK already provides generation hooks.

Add a corresponding tool hook interface.

### Required hooks

```python
ToolHooks(
    before_tool=...,
    after_tool=...,
    on_tool_error=...,
)
```

This is an illustrative interface, not a requirement to use these exact class names.

Hooks must be optional.

Without hooks, existing SDK behavior should remain functional.

### before_tool

Execute before an external operation is dispatched.

Provide:

- Conversation ID.
- Run ID.
- Tool call ID.
- Tool name.
- Validated tool arguments.
- Execution key.
- Agent identity.
- Project/module identity, if supplied.
- Sandbox identity, if supplied.
- Correlation ID.
- Relevant immutable execution context.

Return one of:

```text
allow
deny
defer
```

`allow`: Proceed with dispatch.

`deny`: Record a structured denial and return an appropriate tool failure to the agent.

`defer`: Persist an authorization-waiting state and suspend the run.

A deferred decision must have a stable authorization request ID.

Provide an explicit method to resolve the deferred decision and continue.

The SDK only manages the waiting lifecycle.

The application supplies the actual authorization policy and decision.

Do not implement a permissions dashboard or a separate policy engine.

### after_tool

Execute after a definitive tool result is committed.

Useful for:

- Usage accounting.
- Audit logging.
- Tool metrics.
- External event notification.
- Future orchestration triggers.

The callback should receive the original execution reference, final outcome, duration, and any available usage data.

### on_tool_error

Execute for tool execution failures.

Distinguish:

- Tool returned an ordinary error.
- Dispatch failed before execution.
- External execution may have occurred but outcome is uncertain.
- Authorization was denied.
- Authorization failed.
- Tool timed out.
- Tool was cancelled.

Do not collapse these into one generic exception type.

### Hook correctness

Authorization hooks must run before side effects.

When an authorization hook is configured and fails unexpectedly, external execution must fail closed.

Post-execution observer failures must not retroactively corrupt a committed tool result.

Define and document:

- Hook execution ordering.
- Which hooks are blocking.
- Which hook failures stop execution.
- Whether hooks may be reattempted.
- Idempotency expectations.
- Crash behavior between hook invocation and state persistence.

Do not execute network side effects while holding database transactions open.

The external tool gateway must still enforce its own authorization rules. SDK hooks are not a replacement for sandbox isolation, network restrictions, or filesystem permissions.

---

# 6. Generation hooks and usage accounting

Preserve the existing `GenerationHooks` functionality.

Review its behavior and ensure it is suitable for:

- Authorization checks.
- Token usage accounting.
- Billing events.
- Latency monitoring.
- Error analysis.
- Model usage quotas.

Do not build a billing engine into the SDK.

The SDK should produce reliable structured usage information that an external billing application can consume.

### Required information

Where available:

- Conversation ID.
- Run ID.
- Generation ID.
- Model identifier.
- Generation purpose: normal, summary, recovery, etc.
- Input token usage.
- Output token usage.
- Total token usage.
- Cached token usage, if supplied.
- Reasoning token usage, if supplied.
- Timing.
- Success/failure status.
- Attempt number.
- Correlation ID.

Do not fabricate usage values when a local inference server does not report them.

If token counts are estimates, clearly identify them as estimates rather than provider-reported usage.

Each usage record must have a stable identity to support idempotent downstream accounting.

A retried model generation must not be silently treated as the same physical invocation.

Document the difference between:

- Logical generation.
- Physical model attempt.
- Committed generation output.
- Chargeable or reportable usage.

Reuse the existing generation-hook implementation where possible.

---

# 7. External signals and agent wake-up

We need agents to react to external events without making the SDK an orchestration engine.

Examples:

```text
git.commit.created
git.pull_request.merged
docker.build.completed
service.version.released
tool.execution.completed
agent.review.requested
timer.triggered
```

These event names are illustrative.

### SDK responsibility

Provide a generic API that accepts a durable external signal.

The signal contract must contain:

- Event ID.
- Event type.
- Schema version.
- Source.
- Timestamp.
- Target conversation or agent identity.
- Correlation ID.
- Causation ID.
- Structured payload.
- Optional delivery metadata.

The SDK must not assume anything about the meaning of the event.

### Signal ingestion

Implement a method equivalent to:

```python
await agent.submit_signal(
    conversation_id=conversation_id,
    signal=signal,
)
```

The SDK should:

1. Validate the signal.
2. Persist it.
3. Deduplicate repeated event IDs within their defined scope.
4. Associate it with the intended conversation.
5. Expose pending signals to the orchestrator.
6. Make the signal available to the agent at the appropriate execution boundary.

Signal submission must not implicitly create uncontrolled concurrent runs.

### Signal delivery semantics

Define deterministic behavior for a signal arriving when the conversation is:

- Idle.
- Running.
- Waiting for a tool.
- Waiting for authorization.
- Suspended.
- Recovering.
- Completed.

For example, a signal received during an active run may be queued for a subsequent turn rather than interrupting the current model request.

An unrelated external signal must not be confused with the completion of a pending tool.

If a conversation has unresolved execution state, do not append an event as a new user turn in a way that would overwrite or corrupt that state.

### Wake-up versus scheduling

The SDK persists signals and provides execution-ready state.

The external orchestrator decides:

- Which agent receives the signal.
- When the agent is scheduled.
- Whether the signal should trigger a new run.
- Whether multiple signals should be batched.
- Which worker executes the agent.

Do not embed cron, Git listeners, Docker listeners, or cross-agent routing rules into Continuum.

---

# 8. Durable SDK event contracts

The existing SDK already persists status events.

Extend the current event mechanism instead of creating a second independent event database.

We need a versioned, machine-readable event contract usable by an external orchestration system.

### Suggested event structure

```json
{
  "schema_version": "1.0",
  "event_id": "evt_example",
  "kind": "agent.run.completed",
  "occurred_at": "2026-11-10T12:00:00Z",
  "conversation_id": "conv_example",
  "run_id": "run_example",
  "correlation_id": "corr_example",
  "causation_id": "evt_parent",
  "actor_id": "agent_example",
  "payload": {}
}
```

The exact schema should follow the project's existing conventions.

### Required event families

At minimum, expose events for:

**Agent lifecycle**
- Run started.
- Run suspended.
- Run resumed.
- Run completed.
- Run failed.
- Cancellation requested.
- Run cancelled.

**Tools**
- Tool requested.
- Tool authorized/denied/deferred.
- Tool dispatched.
- Tool awaiting completion.
- Tool completed.
- Tool failed.
- Tool requires recovery.

**Models**
- Generation started.
- Generation completed.
- Generation failed.
- Usage recorded.

**Signals**
- Signal received.
- Signal deduplicated.
- Signal queued.
- Signal consumed.

Prefer extending existing event names where appropriate rather than renaming everything.

### Event delivery guarantees

Implement:

- Durable persistence.
- Stable event IDs.
- Per-conversation event ordering.
- Incremental retrieval using a cursor.
- Safe replay.
- Idempotent consumption.
- Documented at-least-once delivery expectations.

The event and the state transition it describes should be committed atomically.

If required, use a PostgreSQL transactional outbox pattern, preferably by extending the existing event tables.

Do not add Kafka, Redis Streams, RabbitMQ, or a new event broker inside the SDK.

The external platform can independently publish SDK events to other transports.

Avoid callbacks that can block the agent indefinitely merely because an external observer is unavailable.

---

# 9. OpenAI-compatible Responses endpoint

We want applications to interact with Continuum through an OpenAI-compatible Responses endpoint.

The client should only need to retain the last response ID to continue a conversation.

Continuum will internally retain its PostgreSQL history and Qdrant-based memory.

The current SDK uses Chat Completions-compatible model backends. Preserve that implementation.

The Responses endpoint is an **inbound adapter** around Continuum, not a requirement to replace the underlying inference client.

### Required endpoint behavior

Implement an optional local HTTP adapter supporting at least:

```text
POST /v1/responses
GET  /v1/responses/{response_id}
```

Support `background: true` with durable response retrieval.

Provide cancellation through the documented Responses API cancellation convention when background execution is supported.

Use the current official Responses API schemas and status semantics for supported fields.

Do not claim complete compatibility with API features that Continuum does not implement.

### Minimal request support

Support:

- `model`
- `input`
- `previous_response_id`
- `background`
- `metadata`, where applicable

Handle `instructions` according to the platform's trusted agent-profile policy.

A client must not be able to override privileged agent instructions or inject unauthorized tools merely by supplying request fields.

Unsupported functionality should return a clear validation error.

### Response ID persistence

Do not reuse SDK conversation message IDs as public response IDs.

The existing message IDs are conversation-local.

Introduce globally unique, opaque response IDs with durable mappings to:

- Conversation ID.
- SDK run ID.
- Response lineage.
- Response status.
- Output items.
- Timestamps.
- Usage metadata.
- Error information.

Maintain these mappings transactionally.

### Continuation behavior

This must work:

```python
from openai import OpenAI

client = OpenAI(
    base_url="http://localhost:8000/v1",
    api_key="local-api-token",
)

first = client.responses.create(
    model="continuum-local",
    input="Inspect the project architecture.",
)

second = client.responses.create(
    model="continuum-local",
    previous_response_id=first.id,
    input="Now propose improvements.",
)
```

The second request must continue the same durable Continuum conversation.

It must not reconstruct history from the HTTP client.

Original agent instructions and context policies must be preserved according to the SDK's existing rules.

### Response lineage

For the initial implementation, support linear conversation continuation.

Reject conflicting or unsupported conversation forks explicitly.

Do not silently mutate conversation history when two clients attempt to continue the same response concurrently.

Use the existing concurrency and lease mechanism.

### Background behavior

For `background: true`:

1. Create a durable response record.
2. Associate the response with a run.
3. Return an appropriate queued/in-progress response.
4. Allow the worker to continue independently of the HTTP connection.
5. Expose progress through retrieval.
6. Eventually expose a terminal response.

A disconnected client must not cause the run state to disappear.

Background Responses execution and detached background tool execution are separate concepts. Model them separately.

### Streaming

Evaluate the existing model/runtime streaming capabilities.

Implement standard Responses SSE streaming if the underlying SDK can support it correctly.

Do not fabricate token-level deltas.

If complete streaming cannot be implemented without major changes, document it as a separate follow-up phase and return an explicit unsupported-feature error for streaming requests.

### API security

The optional HTTP server must:

- Require configurable authentication.
- Bind conversation and response IDs to authorized principals.
- Reject cross-agent or cross-tenant access.
- Avoid exposing private reasoning by default.
- Protect tool execution credentials.
- Restrict requested models and tools to authorized configurations.
- Validate input size and supported content types.

Keep the transport layer optional so applications can continue importing `AgentSDK` directly without running an HTTP server.

---

# 10. Execution identity and sandbox integration

The orchestration platform will run agents with different identities and permissions.

A sandbox might contain several Linux users sharing project code, while each agent has its own protected skill directory.

The SDK must carry sufficient trusted execution context to the external executor.

### Execution identity fields

Where appropriate, support:

```text
agent_id
agent_profile_revision
project_id
module_id
sandbox_id
execution_identity
conversation_id
run_id
tool_call_id
execution_key
correlation_id
```

These values should originate from authenticated application configuration, not from arbitrary model-generated tool arguments.

Do not make every field mandatory for independent SDK usage.

### Tool executor

Continue using application-supplied execution callbacks.

Do not embed a local shell runner or Docker client.

Example integration:

```python
async def run_command(arguments, context):
    return await platform_tool_gateway.execute(
        sandbox_id=context.sandbox_id,
        execution_identity=context.execution_identity,
        command=arguments["command"],
        cwd=arguments["cwd"],
        timeout=arguments["timeout_seconds"],
        idempotency_key=context.idempotency_key,
    )
```

Adapt this example to the actual SDK interfaces.

### MCP compatibility

The SDK must remain compatible with tool execution callbacks backed by MCP servers.

Do not introduce an implicit MCP server or implement a generic platform MCP registry in the SDK.

If useful, provide a reference adapter demonstrating how to dispatch existing SDK tool calls to an externally managed MCP gateway.

### Skills

Preserve the application's responsibility for skill registration and execution.

The SDK should not clone Git repositories, install skills, or write protected skill directories.

Skill execution should continue through the existing `execute_skill` abstraction.

---

# 11. Hookable lifecycle boundaries

In addition to generation and tool hooks, expose lifecycle events at the main execution boundaries.

Suggested boundaries:

```text
before_run
after_run
on_run_error

before_suspend
after_suspend

before_resume
after_resume

on_signal_received
on_signal_consumed
```

Do not introduce a separate callback framework for every operation.

Prefer a small, consistent hook dispatcher with typed context objects.

Avoid redundant hooks if an existing durable event already provides the necessary observation capability.

Separate:

- **Blocking decision hooks**, which can influence execution.
- **Durable observation events**, which report committed changes.

Avoid treating an observer callback as a reliable substitute for a database-backed event.

All hooks should be optional and independently configurable.

---

# 12. Integration with external orchestration

Define a small public interface that an external scheduler can use.

It must be possible for an orchestration worker to:

1. Acquire a runnable conversation.
2. Start or resume its run.
3. Detect when it must wait.
4. Release the worker.
5. Retrieve progress.
6. Submit a completed tool result.
7. Submit external signals.
8. Resume the conversation on a later worker.

Prefer using existing methods with minimal extensions.

Do not build a scheduler into the SDK.

### Worker restart scenario

The following must work:

```text
Worker A starts agent
       |
Agent starts long Docker build
       |
SDK persists waiting_tool
       |
Worker A terminates
       |
Docker build completes
       |
Platform submits result
       |
Worker B resumes conversation
       |
Agent continues correctly
```

There must be no dependence on Worker A's process memory.

### Idle resource usage

When an agent is waiting for an external event or tool, its model loop should not consume CPU continuously.

No busy polling.

Persist the continuation state and let the external scheduler wake the process when appropriate.

---

# 13. Error handling and recovery

Preserve and extend the existing recovery guarantees.

### Cases to handle

**Model invocation failure**

Persist the appropriate failure or resumable state without corrupting conversation history.

**Tool dispatch timeout**

Do not assume the operation failed.

Use the existing uncertain-execution recovery flow.

**Tool completed while SDK was offline**

Accept the completion idempotently and make the conversation resumable.

**Duplicate event delivery**

Do not create duplicate agent runs or tool results.

**Concurrent resume attempts**

Only one runner may acquire the conversation.

**Authorization hook failure**

Fail closed before dispatching the tool.

**External event during active generation**

Queue or reject deterministically; do not interrupt conversation state unsafely.

**Cancellation during tool execution**

Record cancellation intent, reconcile the external result, and avoid repeating side effects.

**Post-execution hook failure**

Preserve the already committed execution result and record the observer failure separately.

**Database interruption**

Use the existing lease, retry, and fencing infrastructure to recover safely.

Every state transition must be explicit and tested.

---

# 14. Database and persistence

Use the existing PostgreSQL persistence layer.

Extend existing tables when appropriate.

New logical entities may include:

- Public Responses mappings.
- External signal inbox.
- Pending authorization decisions.
- Pending tool continuations.
- Durable lifecycle events.
- Cancellation requests.

Do not automatically create a separate table for every concept.

Inspect the current schema and normalize only where necessary.

### Requirements

- Transactional migrations.
- Appropriate indexes.
- Uniqueness constraints for idempotency.
- Stable cursor-based event retrieval.
- Foreign-key integrity.
- Retention policies that respect existing permanent transcript guarantees.
- No dependence on process-local state for durable operations.

Preserve SQLite development/test support wherever practical.

If PostgreSQL-specific behavior is required for production correctness, document the difference explicitly.

---

# 15. Public SDK API design

Expose typed Python interfaces for the new functionality.

Prefer a small, coherent public API over many loosely related convenience methods.

Illustrative interface:

```python
async with AgentSDK(
    config,
    run_command=run_command,
    execute_skill=execute_skill,
    generation_hooks=generation_hooks,
    tool_hooks=tool_hooks,
    on_event=on_event,
) as agent:

    result = await agent.run(
        conversation_id,
        prompt,
        request_id=request_id,
    )

    status = await agent.status(conversation_id)

    await agent.submit_signal(
        conversation_id,
        signal=external_signal,
    )

    await agent.submit_tool_result(
        conversation_id,
        execution_key=execution_key,
        result=tool_result,
    )

    result = await agent.resume(conversation_id)
```

Also provide cooperative suspension and cancellation methods.

The exact signatures should reflect the existing SDK.

### API design requirements

- Python 3.12+.
- Native async/await.
- Typed public objects.
- Explicit validation.
- Structured exceptions.
- No global singleton dependency.
- No hidden orchestration server.
- No implicit execution of external commands.
- No deprecated interfaces.
- No `parse_args()`.
- Minimal new dependencies.

Avoid introducing a new framework where standard Python constructs and the existing project architecture are sufficient.

---

# 16. Example integrations

Create working examples demonstrating the interfaces.

### Example A: Basic Responses conversation

Start a conversation using the local endpoint.

Continue using `previous_response_id`.

Verify the SDK restores the correct history.

### Example B: Asynchronous Docker build

Use a fake external executor that returns a pending job.

The SDK persists the pending tool, releases the runner, receives a later result, and resumes.

### Example C: Authorization hook

A command requests access to an external package repository.

The hook defers authorization.

A later decision permits the operation, and the SDK continues safely.

Do not implement the firewall or package proxy.

### Example D: Git event wakes an agent

An application submits a synthetic `git.commit.created` signal.

The SDK persists and deduplicates it.

An external scheduler starts the next run.

No Forgejo integration is required in this example.

### Example E: Crash recovery

Terminate a worker between tool dispatch and completion.

Restart the SDK in another process.

Recover without duplicate external execution.

### Example F: Multiple independent agents

Run several conversations concurrently.

Verify that each retains its own identity, history, pending tools, and execution state.

---

# 17. Testing requirements

Add comprehensive automated tests.

### Lifecycle tests

- Run → suspend → resume → complete.
- Run → waiting tool → complete → resume.
- Run → waiting authorization → allow → resume.
- Run → waiting authorization → deny.
- Run → cancel.
- Crash during suspension.
- Crash during resume.

### Tool tests

- Immediate completion.
- Detached background execution.
- Blocking pending execution.
- Duplicate completion event.
- Conflicting completion event.
- Timeout with uncertain side effect.
- External executor unavailable.
- Late result after cancellation.
- Hook failure before dispatch.
- Hook failure after committed execution.

### Signal tests

- Duplicate signal delivery.
- Signal during active generation.
- Signal during pending tool.
- Signal while idle.
- Repeated scheduler wake-ups.
- Signal delivery after process restart.

### Responses API tests

- Initial response creation.
- Continuation through `previous_response_id`.
- Durable response retrieval.
- Background response completion.
- Invalid response ID.
- Unauthorized response access.
- Concurrent continuation conflicts.
- Unsupported request fields.
- Request retry and idempotency behavior.
- Correct response status and output serialization.

Where possible, use the actual official OpenAI Python client against the local endpoint.

### Persistence tests

- Database restart.
- Worker restart.
- Lease expiry.
- Fencing-token rejection.
- Durable event replay.
- Idempotency constraints.
- Migration upgrade.

Retain the existing integration tests for PostgreSQL, Qdrant, compaction, and memory retrieval.

Do not replace real integration tests with mocks and claim equivalent verification.

---

# 18. Documentation requirements

Update the project documentation.

Create or update documents covering:

1. SDK architecture and responsibilities.
2. Lifecycle state machine.
3. Async tool execution contract.
4. Authorization and tool hooks.
5. Event and signal contracts.
6. Responses API compatibility.
7. Recovery and idempotency guarantees.
8. External scheduler integration.
9. Security and trusted identity handling.
10. Runnable integration examples.

Include explicit diagrams for:

- Agent lifecycle.
- Waiting for tool completion.
- Waiting for authorization.
- External event delivery.
- Crash recovery.
- Responses API continuation.

Document which capabilities are implemented, unsupported, or deferred.

Do not mark an interface as supported until there is a working implementation and tests.

---

# 19. Implementation order

Implement in this order to minimize regressions and architectural duplication.

### Phase 1 — SDK assessment and contracts

- Inspect current implementation.
- Identify reusable components.
- Define lifecycle and state-transition contracts.
- Define event and signal schemas.
- Design database changes.
- Establish compatibility tests for current behavior.

### Phase 2 — Tool hooks and execution identities

- Add pre/post/error tool hooks.
- Add trusted execution metadata.
- Add structured allow/deny/defer decisions.
- Add durable authorization waiting and resolution.
- Test authorization and failure behavior.

### Phase 3 — Durable suspension and asynchronous tools

- Add cooperative suspension.
- Add blocking pending-tool mode.
- Add external completion submission.
- Add cancellation.
- Reuse existing background job and recovery infrastructure.
- Verify crash-safe continuation.

### Phase 4 — External signals and durable events

- Add signal ingestion.
- Add durable deduplication.
- Extend lifecycle events.
- Add pending-work visibility.
- Verify external worker restart and wake-up behavior.

### Phase 5 — Responses adapter

- Implement durable response IDs and lineage.
- Implement the supported HTTP endpoints.
- Add continuation via `previous_response_id`.
- Add background response retrieval and cancellation.
- Validate compatibility with the official OpenAI Python client.
- Address streaming separately if required by existing model capabilities.

### Phase 6 — Integration and verification

- Add complete examples.
- Run all unit tests.
- Run PostgreSQL/Qdrant integration tests.
- Test concurrent execution.
- Test crash and recovery scenarios.
- Review migrations and security.
- Update README and API documentation.

---

# 20. Explicitly out of scope

Do not implement:

- Kubernetes scheduler.
- Docker scheduler.
- OpenSandbox management.
- Git server.
- Git webhook routing.
- Cross-agent workflow definitions.
- Multi-agent task planner.
- REST/MCP platform control plane.
- Permissions dashboard.
- Billing service.
- Network firewall or egress proxy.
- Secrets vault.
- Skill registry or Git-based skill installer.
- Full OCI/container image management.
- Custom message broker.
- New memory or summarization architecture.

These belong to other components.

Continuum must expose the necessary integration points without implementing their business logic.

---

# 21. Acceptance criteria

The task is complete when all of the following are demonstrated:

**A. Durable continuation**

An agent can start a long-running tool, release its worker, and continue on another worker after the result arrives.

**B. External wake-up**

An external event can be persisted, deduplicated, and delivered to the appropriate conversation without breaking the active run.

**C. Hook control**

A tool invocation can be allowed, denied, or deferred before execution, and its outcome can be observed afterward.

**D. Correct recovery**

Repeated tool completions, repeated wake-up requests, and process restarts do not duplicate committed tool results or blindly repeat uncertain side effects.

**E. Responses compatibility**

An external Python application can create a response, retain only its returned response ID, and continue the conversation through `previous_response_id`.

**F. Existing SDK preserved**

Automatic summarization, Qdrant retrieval, permanent transcripts, generation hooks, supervised execution, and existing recovery behavior continue working.

**G. Independent architecture**

Continuum remains usable without Docker, Kubernetes, Forgejo, OpenSandbox, or an orchestration platform.

**H. Verified implementation**

New features have automated tests, database migrations where needed, documentation, and working integration examples.

---

# 22. Final instructions

Work directly in the existing repository.

Prioritize correct persistence, execution semantics, and integration contracts over unnecessary abstractions.

Do not introduce multiple competing state machines, event databases, or tool execution systems.

Prefer reusing and extending existing mechanisms.

Make reasonable implementation decisions based on the actual codebase. Record important decisions and any deviations from the proposed interfaces.

Implement functionality incrementally, running appropriate tests after each phase.

Do not silently skip hard requirements or replace them with placeholder implementations.

When the implementation is complete, provide:

1. Summary of implemented features.
2. New and modified public APIs.
3. Database migrations.
4. Updated lifecycle state diagrams.
5. Responses API compatibility matrix.
6. Supported hooks and events.
7. Tests executed and results.
8. Breaking changes, if any.
9. Remaining limitations.
10. Recommended integration steps for the external orchestration platform.

**Ultimate goal:** Continuum should be a robust, externally controllable, crash-recoverable agent runtime that can participate in complex distributed coding workflows without having any knowledge of how those workflows are orchestrated.
