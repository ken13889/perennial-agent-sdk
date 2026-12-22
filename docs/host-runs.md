# Host conversations on the run engine

A host that writes its own timeline (its user turns, with its own ids and states, voice
notes, calls) runs the SDK's agent on it. The host passes its tools to the SDK, where
they join the SDK's own tools (background jobs, detached calls), and the SDK runs the
turn. No schema revision is needed. Relay runs its chat and its delegated tasks this
way (see [Relay](#relay)).

## Answer a turn the host wrote

```python
mine = Timelines(store).as_owner(owner)
await mine.create("conv-c", "multi", conversation_id="c")
turn = await mine.append("conv-c", "user", [Part.of_text("hi")], client_ref="m:1", pending=True)
result = await sdk.as_owner(owner).answer("c", turn.seq, request_id="chat:m:1")
```

- `answer(conversation_id, position, *, request_id=None)` starts a run whose input is an
  existing user beat of the conversation's own timeline. The run does not append the
  turn. It adds the run item that ties the position to the run
  (`raw={"host_turn": true}`) and links the beat's files to the conversation. The same
  `request_id` returns the same run, as `run()` does.
- Only an untaken user beat of the conversation can be answered: not a failed beat, not
  one another run took, not a beat of another timeline.
- The beat itself is unchanged: its state (`pending`, `complete`, `failed`) belongs to
  the host.
- **Adoption.** `create_conversation()` (and so `run()` and `answer()`) adopts an
  existing `conv-<id>` timeline when it was created for this conversation
  (`Timelines.create(..., conversation_id=...)`) by the same owner, has no parent and no
  link, and no conversation uses it yet. Any other existing timeline is refused.

## Host beats in the run's view

A beat with no run item, or a turn given to `answer()`, is rendered for the model as
follows:

- its text, followed by the ready derivations of its media (transcript, description,
  extracted text);
- a call (a merged session beat) as the call's summary;
- images as attachments; a voice note's audio is not attached when its spoken text is
  there;
- a failed host beat keeps its position but is hidden from the model.

`AttachmentConfig.max_context_images` (default 8) bounds the images sent as images,
newest first. Older images are shown by their note.

**Beats posted during a tool round.** A tool's own effect may be a beat. For example,
the host shows the user a widget while the call is still running. The record keeps the
order in which things happened, but the model sees that beat after the round's
results, because nothing may come between a call and its result. A compaction boundary
never falls between such a beat and the round it follows.

## Turn context

```python
async def context(turn: TurnContext) -> str | None:
    return await host_state(turn.conversation_id)

sdk = AgentSDK(config, model=model, tools=[...], context_provider=context)
```

The provider is asked before each agent request. Its text follows the system prompt in
that request only, is counted in the budget, and is never stored. Use it for state that
changes between requests: open tasks, approvals, the date. `TurnContext` carries
`conversation_id`, `run_id`, `owner_id` and `identity`. The call is bounded by
`AgentConfig.turn_context_timeout_seconds` (10) and its text by
`turn_context_max_chars` (20000). A provider that fails or times out fails the run, and
`resume()` retries it.

## Tool results that name host records

`ToolResult(content, refers=("authorization:a1", "task:t1"))`: at most 16 `kind:id`
references, deduplicated, kept with the tool reply. The run's published answer beat
carries them as `refers` relations, so a host can show its cards with the answer.
A result recovered from the job record after a crash carries none.

## Cards

A UI chooses the component for a tool call by **card kind**, never by tool name.

- **The tool's card.** Every tool has a `ToolDisplay(card, label=None)`. The built-ins use
  `history`, `result`, `jobs`, `command` and `skill`; `ToolSpec(kind="task", display=...)`
  sets the card of an application tool (default: a card named after its `kind`). The live
  `tool.requested` event carries `family`, `kind`, `card` (the card kind, a string) and
  `label` when set.
- **The reply's card.** `ToolResult(content, card={"kind": "task", "id": "t1", "status":
  "running", "title": "Review the diff"})`: a small object for the UI, never shown to the
  model. `kind` is required (`[a-z][a-z0-9_]{0,31}`); `id` (128), `status` (32) and `title`
  (200) are optional; no other keys; at most 1024 characters of JSON. It is stored with the
  reply and sent on the `tool.completed` / `tool.failed` event as `card`, and each step of
  the answer's `steps` data part carries `kind` and, when present, `card`.
- **What does not carry a card.** A card is kept in memory with the foreground reply, like
  `refers`: a result recovered from the job record after a crash, a result submitted through
  `submit_tool_result` and a detached job's delivered result carry none.
- **Unknown kinds.** Render a card kind your UI does not know as a generic tool card
  (name, state, label) and never fail on it.

## Host storage and memory off

- `attachment_store=` (a `BlobStore`) replaces the environment's attachment backend, as
  `archive_store=` does. The SDK still seals every blob.
- `MemoryConfig(enabled=False)` (`MEMORY_ENABLED=false`) starts no index and no
  embedding workers and offers no history tools. A conversation cannot turn history
  search on (`history_search=True` raises).

## The system prompt names the offered modes

The system prompt lists `AsyncToolConfig.model_modes`, or says that background
execution is disabled. It used to name `background` even when that mode was not
offered. The prompt text is part of the profile fingerprint: a host with conversations
on an older profile moves them with `reconfigure_partition`.

## Relay

Relay runs its chat on two `AgentSDK` profiles: partitions `relay-chat-<fingerprint>` and
`relay-tasks-<fingerprint>` (delegated tasks, each in its own conversation `task-<id>`).
Each profile has its own partition, named by its fingerprint, because the SDK refuses a
partition whose profile changed; a conversation moves to the current partition at its
next request (`reconfigure_partition`).

- A `ChatModel` over Relay's provider (routing, keys, sharing policy, usage).
- Relay's tools as `ToolSpec`s over its tool executor, next to the SDK's job tool. The
  list does not change with settings: a disabled tool refuses when it is called.
- The turn context carries Relay's state (tasks, approvals, agents). A task's context
  carries its role, its approvals and the shared conversation.
- Relay's object storage holds the files. Memory is off.
- The worker answers the pending beat (`answer()`); a retry resumes the failed run.
  The SDK's durable event feed completes the request and announces the answer, also for
  runs that finish without a waiting worker. Live tool events drive Relay's steps.
