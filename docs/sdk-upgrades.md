# Durable multi-profile SDK upgrades

The SDK now implements the harness upgrade areas R1–R6. These are SDK guarantees;
Linux accounts, sandbox networks, Git policy, MCP session ownership and organisational
authorisation remain host responsibilities. A shared owner is not per-agent access
control. Never expose an SDK `SystemScope` or service credentials to a model.

## Migration and deployment

The packaged schema head is revision 20. Ordered migrations live in
`continuum_agent.migrations`; there is one revision authority, `sdk_schema_revision`.
There is no automatic destructive reset and no compatibility version mirror.

1. Stop all workers, archive sweepers and embedding services. Back up SQL and archives.
2. Run `python -m continuum_agent.manage migrate`. Empty databases are initialized;
   complete schema-19 databases upgrade in place. Unknown, incomplete, newer and
   unrelated schemas are rejected. PostgreSQL migrators serialize on an advisory
   transaction lock; SQLite writes use `BEGIN IMMEDIATE`.
3. For an upgraded database, run `python -m continuum_agent.manage bootstrap-events`.
   This verifies and imports archived and hot events. Missing/corrupt archives fail
   bootstrap and leave replay unready. If full history is unavailable and intentionally
   abandoned, `bootstrap-events --from-now` establishes explicitly limited coverage;
   `GlobalEventPage.coverage` then reports `from_now`.
4. Start the SDK with the **actual original registration** for each old conversation
   and explicitly call `sdk.as_system().adopt_conversation(id)`. This is an operator's
   attestation of prompt, tool/backend versions, endpoint and stored execution identity;
   the SDK cannot reconstruct the original configuration from schema 19. Do not adopt
   with an arbitrary replacement registration. Unadopted rows are not scheduled.
5. Resume normal operation after adoption. A pending tool/authorization and its
   transcript survive. Existing uncertain effects still require reconciliation.

Migrations are maintenance operations, not rolling upgrades with old live workers.
Downgrades are unsupported; restore a coordinated backup. After a rollback restore,
with workers stopped, run `manage rotate-event-epoch` and rebootstrap downstream
consumers. Also reconcile external operations that may have completed since the backup.

Bootstrap and epoch rotation share a renewable, fenced maintenance lease. A second
maintenance command fails while the first owns it; it cannot expose a partially
imported feed. After a crash, retry bootstrap once ownership expires. Stable event
UIDs make already-imported batches idempotent.

## Partitions and immutable registrations

```python
sdk = AgentSDK(config, partition="programmer@3", profile_revision="programmer@3",
               default_tools=frozenset({"search_history", "read_history"}), tools=tools)
```

`partition=None` serves only the NULL pool. It is not a wildcard. Runnable discovery,
wakeups, pending tools/authorizations and recovery queries filter in SQL before LIMIT;
conversation operations recheck execution configuration under transactional locks.
Different tools, prompts, inference endpoints or execution/replay policies cannot
silently share one partition label. Identical replicas can share it. Credentials are
not published in diagnostics; shared storage/index/maintenance configuration must agree.

`profile_revision` is the host's explicit version of behaviour the SDK cannot inspect:
callback implementation, adapter routing, hooks and injected clients. Bump it and use
a new partition when semantics change. Register the same callbacks in recovering
workers even when they will initially only receive a pending result.

Default tool selection controls schemas, allow-lists and prompt guidance. Existing
`AsyncToolConfig.expose_job_tools`, `allow_model_cancel` and `allow_model_cleanup`
continue to control job tools. Unknown default names fail at construction. Tool schemas
are independent snapshots; changing a returned dictionary cannot change another call
or SDK instance. Caller-supplied JSON argument contracts are copied at registration.
Callbacks are fixed at construction; do not hot-swap a running profile.

To move an existing conversation, call the **target** SDK's SystemScope:

```python
await target.as_system().reconfigure_partition(
    conversation_id, expected_partition="programmer@3",
    expected_fingerprint=source.profile_fingerprint)
```

The expected source is checked atomically. A live runner, unfinished run, queued
request, nonterminal job or deletion blocks reassignment. Partition, fingerprint,
prompt and stored identity profile revision move together with their events.
Identity/history reconfiguration also requires idle work. A profile boundary does
not redact already-authorised conversation history.

`AgentSDK(config, operator_only=True)` starts no execution scheduler or embedding
workers and cannot accept/execute turns. Operator tooling can use it for global
maintenance without claiming an execution partition. `ALL_PARTITIONS` explicitly
widens SystemScope run/feed listings; it never widens execution rights.

## Trusted call context

```python
async def handler(arguments, controller, context):
    principal = context.identity
    return await execute_for(principal, arguments, context.idempotency_key)

tool = ToolSpec("inspect_work", "Inspect assigned work", Arguments, handler,
                pass_context=True)
```

`ToolSpec` and `SkillSpec` opt in with `pass_context=True`, validated at registration.
Arity alone is not opt-in: a third closure default remains untouched on an ordinary
two-argument registration. Synchronous handlers remain on worker threads. Context is
rebuilt from persisted state on recovery, not an in-memory authorization cache.
`controller.idempotency_key == context.idempotency_key` for the same registered call.

An adapter explicitly declares `start(arguments, controller, *, context=...)` to
receive context. Its original status/cancel/reconnect capability and ownership remain;
owned shared adapters close once. Persist routing in `RemoteOperation` because later
adapter methods receive that operation rather than the original context. Context
binding does not change an execution target's registration identity hash.

Context does not make arbitrary external effects exactly once. Honor execution keys
at the backend and reconcile crashes after launch but before remote-ID persistence.
The gateway must check current lifecycle/revocation before new effects; a durable allow
decision does not automatically rerun the approval hook after restart.

## Queued turns during a live run

```python
receipt = await scope.enqueue(id, "also test the edge case",
                              request_id=message_id, when_busy="queue")
request = await scope.get_queued_request(id, message_id)
```

The default `when_busy="raise"` keeps immediate enqueue semantics. Queue mode accepts
work in a short conversation-locked transaction independent of the runner lease.
It returns `QueuedRequestReceipt` while waiting or `RunResult` after promotion.
`position` is advisory at acceptance. Repeating the same ID/input deduplicates before
capacity checks; changed text or ordered attachment digests conflict. IDs are shared
with immediate runs. Cancelled request IDs remain consumed.

Completion/cancellation promotes the oldest accepted request in the same transaction
and after the old run's terminal event. `failed`, `needs_recovery`, interruption and
suspension do not promote. The old caller receives its old result even though the
conversation now points at a new run. The host still drives general queued work through
`list_runnable`/`resume`; the queue is not a task interrupt.

`max_queued_requests` and `max_queued_request_bytes` bound waiting work. Files are
reserved at acceptance, survive cleanup and are attached to the transcript only on
promotion. `list_queued_requests` is paginated. `cancel_queued_request` reports
`cancelled`, `already_cancelled`, `already_promoted` (with run ID), or `not_found`;
it never silently cancels an already-promoted run. Deletion requires queued work to be
cancelled/drained first. Closed request records retain the deduplication namespace.

Pin retryable control actions: `scope.cancel(id, run_id=original_run_id)` and
`scope.suspend(id, run_id=original_run_id)`. A retry against a terminal old run returns
that result instead of controlling a newly promoted turn. Without `run_id`, a new
call targets whatever run is currently active. Retirement separately drains/cancels
queued requests and blocks new ingress; cancelling only the current run promotes more.

## Replay and pending lookup

```python
page = await sdk.as_system().read_all_events(after=cursor, limit=500)
page = await sdk.as_system().read_all_events(partition=ALL_PARTITIONS)
pending = await scope.page_pending_tools(external_job_id=external_id,
                                         metadata_equals={"kind": "review"}, limit=100)
```

Global replay is retained independently of conversation archive/deletion. Emission
copies the existing event UID/envelope and routing metadata in the state transaction.
PostgreSQL uses `(full transaction ID, sequence)` below the snapshot's oldest live
transaction; a later commit cannot appear behind an advanced cursor. Long/prepared
transactions can delay delivery. SQLite uses a never-reused AUTOINCREMENT sequence.
Ordering is deterministic replay order, not cross-service wall-clock causality.
`blocked_event_age_seconds` reports the age of the oldest visible committed event
held behind PostgreSQL's transaction horizon for this scope/filter. It is `None`
when none is visible (and on SQLite); uncommitted rows cannot be measured. This
advisory diagnostic does not influence cursor advancement.

Input/output cursors are opaque strings bound to epoch, partition and filters. Changing
filters with an existing token is rejected. Empty filtered scan pages still advance
over safe nonmatches. Epoch mismatch raises `EventCursorExpired`. Polling is authoritative;
notifications and callbacks are hints. The initial release does **not** prune the global
feed; budget storage accordingly. Future retention must expose expiry rather than
silently skipping missing history. Deduplicate by event UID and commit bridge output
with the consumer cursor; the two systems do not provide distributed exactly-once.

`list_pending_tools` keeps its list return type and adds external-ID/metadata filters;
`page_pending_tools` provides scoped keyset pagination. Literal top-level string keys
and values are compared without interpolating SQL/JSON paths. Numeric/null values do
not equal strings. Multiple callers may wait on one external ID.

An empty pending lookup can race registration of `ToolPending`. Keep a durable host
completion-delivery intent and retry; do not discard a decision based on one empty
query. `RunnableConversation` now includes `partition` and `agent_id`. Fork accepts
`identity=ExecutionIdentity(...)` atomically; omitted/None inherits. Fork history and
owner stay inherited, but concurrent fork operating-system accounts must be separate
in the harness.

See `examples/orchestration/i_profiles_and_queue.py` for an executable offline example.
