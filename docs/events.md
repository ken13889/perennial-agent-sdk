# Durable events and external signals

## Event contract

Events extend the existing per-conversation event log (`events` table). There is no second
event database, no broker, and no callback that can stall the agent: a state change and
the events describing it are written **in the same database transaction**, so the log is a
transactional outbox. An external platform tails it and republishes to whatever transport
it uses.

```python
page = await agent.read_events(conversation_id, after=cursor, limit=200)
for event in page.events:
    publish(event.envelope())          # versioned, machine-readable
cursor = page.next_cursor              # persist it; resume from here after a restart
```

`agent.events(conversation_id, after=cursor, follow=...)` is the same log as an async
iterator, and `on_event=` still receives each event after it commits (best effort).

## Publication boundary

Some events describe work whose settlement is committed before the notification is
published: a job writes a durable outbox row and the scheduler later appends the event.
That is normal eventual publication, not lost data. A short-lived host that reads once
and closes is reading a point in time, not a completion proof.

```python
status = await agent.flush_events(conversation_id, timeout_seconds=5.0, max_batches=10)
# status.published_count  rows this call moved into the committed log
# status.pending_count    unpublished rows at the final observation (incl. leased/backoff)
# status.delayed_count    of those, throttled by a claim lease/backoff right now
# status.drained          exactly pending_count == 0 at that observation
# status.event_cursor     committed events for this conversation at that observation
# status.reason           drained | pending | deadline | batch_limit | publication_error
# status.confirmed        False when the bound expired before a final observation
page = await agent.read_events(conversation_id, after=0)
```

`timeout_seconds` bounds the **whole public operation**: owner/partition/completion
authorization, publication, and the final consistent backlog/frontier observation. The
return value never fabricates a current state after that bound. If no final observation
completed, `confirmed` is `False`, `drained` is `False`, and the counts describe the last
confirmed observation (or are `-1` when none was taken). No await happens after the
deadline, so the only excess over it is process scheduling.

`event_cursor` is this conversation's committed event count (equal to the next event id,
because the log is gap-free). It is **not** a global cursor and is not comparable with
another conversation's cursor; correlate per conversation.

The backlog counts and the frontier come from one bounded aggregate statement, so they
describe a single database snapshot (PostgreSQL READ COMMITTED takes one snapshot per
statement). No individual retry timestamps are loaded.

`flush_events` only moves durable event intents into the committed log. It resumes no
run, executes no tool or model, starts no scheduler, and waits for no active job. The
host must quiesce its own producers first, then read through `event_cursor`. The result
is a point-in-time observation: future producers may append afterwards. Listener
callbacks and downstream export are separate from durable publication and are not
implied by `drained`. `event_publication_status` is the same observation without
publishing anything. Concurrent publishers keep the existing durable claim-generation
fencing, so a row is never published twice.

Both methods require the caller to own the conversation and belong to the current
execution partition/profile; unknown and foreign conversations are indistinguishable.

### Envelope (`Event.envelope()`, schema `1.0`)

```json
{
  "schema_version": "1.0",
  "event_id": "evt_3f9c0a...",
  "sequence": 42,
  "kind": "agent.run.waiting_tool",
  "occurred_at": "2026-11-10T12:00:00.123456Z",
  "conversation_id": "conv_example",
  "run_id": "9d5c...",
  "correlation_id": "corr_example",
  "causation_id": "evt_parent",
  "actor_id": "coder-1",
  "payload": {}
}
```

* `event_id` — globally unique and stable; **deduplicate on it**.
* `sequence` — the per-conversation, gap-free order and the replay cursor.
* `correlation_id` — the run's correlation ID (what you passed to `run(correlation_id=...)`,
  else the run ID). Signals carry the producer's own.
* `causation_id` — the `event_id` that caused this one where the SDK knows it (a result
  submission causes `agent.run.queued`; a signal's `received` causes its `queued`).
* `actor_id` — the conversation's `agent_id`, when an identity was supplied.
* `payload` — metadata only. **Events never contain tool arguments, tool output, prompts or
  executor credentials.**

### Guarantees

| Property | Guarantee |
| --- | --- |
| Durable | Committed with the state change; a crash can neither lose the event nor leave one for a rolled-back change. |
| Ordered | Gap-free and strictly increasing **per conversation**. Global replay additionally uses an opaque commit-safe ordering cursor; see [sdk-upgrades.md](sdk-upgrades.md). |
| Replayable | Immutable rows; reading is repeatable and side-effect free; any cursor works. |
| Delivery to you | **At least once** — if you crash after publishing and before saving your cursor, you re-read some events. Consume idempotently by `event_id`. |
| Observers | `on_event` is bounded by `event_callback_timeout`; a hanging or failing observer is logged and skipped and never blocks or undoes the agent. It is a convenience, not a substitute for the log. |

### Catalog

Families that are part of the contract (names are stable within schema `1.0`):

| Family | Kinds |
| --- | --- |
| Run lifecycle | `agent.run.request_queued`, `.request_cancelled`, `.queued`, `.started`, `.resumed`, `.suspend_requested`, `.suspended`, `.waiting_tool`, `.waiting_authorization`, `.paused`, `.cancel_requested`, `.cancel_acknowledged`, `.cancelled`, `.completed`, `.failed`, `.needs_recovery`, `.interrupted` |
| Tools | `tool.result_stored`, `.result_summarized`, `.result_summary_failed`, `tool.requested`, `.authorized`, `.denied`, `.deferred`, `.authorization_failed`, `.authorization_resolved`, `.authorization_conflict`, `.authorization_late`, `.dispatched`, `.awaiting_completion`, `.result_submitted`, `.result_conflict`, `.result_rejected`, `.result_late`, `.completed`, `.failed`, `.cancelled`, `.requires_recovery`, `.resolved_by_host`, `.hook_failed`, `.suggested` (suggestion ID and whether it is a tool or a skill; never the text) |
| Endpoint routing | `model.endpoint.failover`, `.synthetic_tool_calls_rejected` |
| Admission queues | `model.queue.entered`, `.admitted` |
| Models | `model.generation.deferred`, `model.generation.started`, `.completed`, `.failed`, `model.usage.recorded` |
| Hooks | `hook.notices_delivered` (message ID, count and hook IDs; never the text) |
| Notebook | `notebook.changed` (entry ID, revision, action and category; never the title or body) |
| Signals | `signal.received`, `.deduplicated`, `.queued`, `.consumed`, `.conflict` |
| Conversation | `conversation.identity_changed`, `.partition_changed` |
| Fork | `conversation.forked` | Shared-history branch created; nothing is copied. |
| Attachments | `attachment.handled`, `attachment.handler_failed` | Handler note length or error type only; never text or bytes. |
| History | `history.archived` | Verified immutable history segment committed. |

`tool.requested` carries `family` (`internal`, `jobs`, `executor`), `kind`, `card` (the card
kind a UI renders the call with) and `label` when the tool has one. `tool.completed` and
`tool.failed` carry the reply's `card` object when it had one (see *Cards* in
[host runs](host-runs.md)). `tool.hook_failed` names the failing hook in `hook_id`, and its
`hook` is `after_tool`, `on_tool_error` or `boundary`.

Operational events (`job_*`, `compaction_*`, `history_*`, `embedding_*`, `context_*`,
`background_*`, `model_stalled`) keep their existing names; they use the same envelope but
are not part of the stability promise.

This build **renamed** the earlier run/tool/model events to the dotted names above
(`run_started_or_resumed` → `agent.run.started` / `.resumed`, `completed` →
`agent.run.completed`, `paused` → `agent.run.paused`, `model_request` →
`model.generation.started`, `model_response` → `model.generation.completed`,
`tool_started` → `tool.dispatched`, `tool_completed` → `tool.completed` / `tool.failed`,
`tool_resolved_by_host` → `tool.resolved_by_host`). A host-task cancellation is now
`agent.run.interrupted` (status `interrupted`); `cancelled` is reserved for the terminal,
requested cancellation.

## External signals

Signals let outside events reach an agent without making the SDK an orchestrator. The SDK
assigns **no meaning** to a signal: it validates the envelope, stores it, drops exact
duplicates, and — only when a run is about to make another model request — shows it to the
model as clearly labelled untrusted data. It never starts a run, never routes by event type,
and never mistakes a signal for a tool result.

```python
await agent.submit_signal(conversation_id, ExternalSignal(
    event_id="evt-9", event_type="git.commit.created", source="forgejo/shop",
    schema_version="1", occurred_at="2026-11-10T12:00:00Z",
    correlation_id="push-4411", causation_id="webhook-77",
    payload={"repo": "shop", "sha": "9f2c1ab"}, delivery={"attempt": 2}))
```

Fields: event ID, event type, schema version, source, timestamp, target (the conversation, and
optionally `target_agent`, which must match the conversation's `agent_id`), correlation and
causation IDs, a structured payload (default limit 64 KiB), and optional delivery metadata.
Invalid input raises `InvalidSignal` and is not stored.

**Deduplication** is scoped to `(conversation, event_id)`. The same event with the same
content (type, schema version, source, target, payload — not delivery metadata) returns
`status="deduplicated"` and the original sequence number. A reused ID with *different*
content raises `SignalConflict` and is audited as `signal.conflict`; the original is kept. A
consumed signal remains a duplicate until it is pruned.

### Delivery, per conversation state

Pending signals are shown to the model in **one SDK-generated user message**, in sequence order,
only at a boundary where every tool call of the previous round already has its reply and a
model request is about to be made. They are consumed in the same transaction that appends the
message (`signal.consumed`), so a crash neither loses nor repeats one.

| Conversation state | What happens | Receipt `disposition` |
| --- | --- | --- |
| Idle / completed | Stored. Visible via `pending_signals()` and `list_runnable()` (`signals_pending`). Delivered at the start of the **next** run, after its prompt. Nothing is started. | `next_run` |
| Running (model call in flight) | Stored. The request already in flight is **never altered**. Delivered before the run's next model request. | `next_boundary` |
| Running, and that response is the final answer | Stored for the next run; a signal does not extend a run that is already done. | `next_boundary` |
| `waiting_tool` / `waiting_authorization` | Stored. A signal is never a tool result, even if its payload names an execution key. Delivered after the run continues. | `after_resume` |
| `suspended` / `needs_recovery` / `paused` / `failed` | Stored. Delivered after the run continues. | `after_resume` |

If a conversation has unresolved execution state the SDK never appends a user turn into the
middle of it. A conversation holds at most `max_pending_signals` (default 1000) undelivered
signals; beyond that `submit_signal` raises `SignalInboxFull` rather than dropping anything.

### Wake-up versus scheduling

The SDK persists signals and exposes execution-ready state (`list_runnable()`,
`pending_work()`). **Your scheduler** decides which agent receives a signal, when it runs,
whether several signals are batched, and which worker executes it. Cron, Git listeners, Docker
listeners and cross-agent routing are not in the SDK. See
[examples/orchestration/d_git_event_wakes_agent.py](../examples/orchestration/d_git_event_wakes_agent.py).

## Retention

The permanent transcript is never pruned. Events, signals, continuations and authorizations
are kept until you remove them, because only your consumers know their cursors.
`agent.prune_orchestration_records(older_than_seconds=...)` (or
`python -m perennial_agent.manage orchestration prune --older-than-seconds N [--dry-run]`)
deletes only closed bookkeeping: applied/cancelled continuations (their result is in the
transcript), authorizations whose tool already has its reply, and consumed signals. It never
touches open waits, deferrals, uncertain executions, unseen signals, events or messages.
Removing a consumed signal ends its deduplication window, so keep the age longer than your
producers' retry horizon.

`history.archived` records `{stream, first_id, last_id, bytes}` after a verified cold segment commits.

Stored-result event payloads contain metadata only: tool.result_stored carries result_id,
bytes, chars and truncated; tool.result_summarized carries result_id and covered_chars;
tool.result_summary_failed carries result_id and error (timeout, provider_error, empty,
cancelled). model.endpoint.synthetic_tool_calls_rejected carries model and api_style.
The operational background_results_delivered event records the form sent to the provider.
The operational background_wakeup event records `{run_id, revision}` when a paused run resumes,
and `{jobs, detached: true}` when finished detached jobs start a wake run in an idle conversation.
