# Revision 26 plan: model runs read and write the timeline

Status: **plan, not started.** It implements the "Revision 26" part of
[conversation-record.md](conversation-record.md). Revision 25 (the record and the files) is
done, and Relay 3.22 runs on it. Relay does not use SDK runs, so this revision changes the
SDK's own run engine and needs no Relay change beyond a wheel update.

## Goal

After revision 26, a run's conversation exists only as beats. The SDK keeps no second
transcript.

- A run starts from a user beat and writes its answer as a beat (`pending`, then
  `complete` or `failed`).
- What the model needs, and the user does not see, is **run detail**, linked to beats.
  Run detail means provider items, reasoning, tool calls and tool results.
- These are removed: the `messages` and `attachments` tables, and the text and file
  columns of `run_requests` and `responses`.
- Every component that addresses history by message id moves to beat addresses:
  compaction summaries, context checkpoints, history search, the cold archive,
  `tool_executions`, `model_requests` and the Responses store.

Not in scope: knowledge (designed later on the file registry), and any Relay change in
behaviour.

## Where the transcript is used today

| Table or column | Holds | Used by |
| --- | --- | --- |
| `messages` (per conversation, integer `id`) | Every turn: user, assistant (with `tool_calls`, `reasoning`, `raw`), tool results, attachment ids | `store` (`_append`, `_history_rows`, lineage reads), `archive`, `sdk` (`read_messages`), compaction, memory chunking |
| `attachments` | Per conversation file: the model-facing `note` and its attempts | `conversations`, `store`, `attachments` handler |
| `conversations.parent_id`, `parent_until` | Forks that share history (`create_branch`) | `store._lineage_segments`, `responses_store`, `conversations` |
| `conversations.next_message_id`, `summary_until`, `archived_until`, `summary_id` | Message counters and watermarks | store, compaction, archive |
| `run_requests.text`, `file_ids`, `run_request_files` | The queued request's input | `requests`, `conversations`, `isolation` |
| `runs.input_message_id`, `final_message_id` | Run boundaries | sdk, execution |
| `summaries.through_id`, `summary_attempts.through_id` | Compaction coverage | store, compaction |
| `context_checkpoints.summary_through` | Coverage of the learned window | store, context |
| `history_chunks.message_id` | The search index | store, memory, qdrant |
| `archive_segments` (stream `messages`) | Cold message ranges | archive, sealing, conversations |
| `tool_executions.assistant_message_id`, `result_message_id` | Which message asked for a tool call and which holds its result | store, control, operations, archive |
| `model_requests.response_message_id`, `coverage` | What a model request saw | store |
| `responses.input_text`, `last_message_id`, `response_input_files` | The OpenAI-compatible store | responses, responses_store |

Unaffected: `tool_authorizations`, `tool_continuations` and async jobs are keyed by
`execution_key` and `run_id`. Leases, signals and the event feed are unaffected as well.
Waiting tool calls and authorizations therefore survive by construction, as long as
`tool_executions` is re-keyed consistently.

## Target model

### One timeline per SDK conversation

- An SDK conversation gets exactly one root timeline, which holds its history. A new
  column `conversations.timeline_id` names it; the timeline's own `conversation_id`
  points back.
- The default id is `conv-<conversation id>`, owned by the conversation's `owner_id`. A
  host may pass its own id when it creates the conversation.
- The `conversations` row keeps runtime configuration and coordination only: system
  prompt, partition, status, active run, leases, history-search switch and trusted
  context. The message counters and watermarks leave it.

### Beats and run detail

| What | Where |
| --- | --- |
| User turn (text, files) | A `message` beat by the user, `complete`, with file parts. |
| Final assistant answer | A `message` beat by the agent: `pending` when the run starts, `complete` with the text, or `failed` with a safe code. |
| A tool step the user should see | Optional `data` beat, only when the host asks for visible steps (`RunOptions.visible_tools`). |
| Assistant items with tool calls, reasoning, provider `raw` | New table `run_items`. |
| Tool results | `run_items`. Large results stay in `tool_results` and are referenced by key, as today. |

```text
run_items
  run_id         -> runs.id
  ordinal        int        (order within the run; PK with run_id)
  timeline_id    + seq      the beat the item belongs to: the answer beat it leads to
  kind           assistant | tool_result | reasoning | provider
  content        text       (assistant text before tool calls, tool result text)
  data           JSON       (tool_calls, tool_call_id, name, finish_reason, raw)
  created_at
```

- `tool_executions` refers to `(run_id, assistant_ordinal)` instead of
  `assistant_message_id`, and to `result_ordinal` instead of `result_message_id`.
- `runs.input_message_id` and `final_message_id` become `input_seq` and `answer_seq`,
  on the conversation's timeline.

### Context for a model request

The SDK's own `projection` already renders beats for a model card. It is extended with
run detail:

1. the system prompt;
2. the compaction summary (a timeline derivation; see below), covering beats up to its
   `through_seq`;
3. the beats after that, verbatim, within the budget, with file parts rendered as today
   (native media, or their `description` / `extraction` derivation, which replaces
   `attachments.note`);
4. the run items of earlier runs whose answer beats are in the verbatim window
   (decision D1);
5. the current run's items.

The context-overflow recovery, the learned windows (`context.py`) and the compaction
triggers stay as they are. Only their coverage unit changes from a message id to a beat
`seq`.

### Compaction summary

The compaction summary becomes a timeline derivation, kind `summary`, at seq 0, with
`through_seq`.

- `summaries` and `summary_attempts` are replaced by the derivation row and its attempts.
  The attempt's raw provider output stays as run detail of the summary run.
- `conversations.summary_until` and `summary_id` are removed.
- Relay's `briefing` is the same idea, made for the speech model. Whether the two merge
  is decision D2.

### Forks

SDK forks become timeline branches: `link = 'branch'`, with `parent_seq`. This is the
mechanism revision 25 added for retry.

- `conversations.parent_id` and `parent_until` are removed.
- `create_branch` and the Responses store's "continue an older response" create a
  branch timeline instead of a child conversation with shared history.
- A branch still needs its own SDK conversation row, for runtime state (its own active
  run and leases). So the conversation row points at the branch timeline, and the
  lineage read is the timeline's lineage read (`follow_head`, `parent_seq`).

### History search

`history_chunks` is re-keyed to `(timeline_id, seq, part, channel)`.

- It covers beat text and `ready` derivations: transcripts, descriptions and extractions.
- It is still an index: deleted and rebuilt, never read as the record.
- The `read_history` tool and `search_history` results address beats as `seq`. Tool
  schemas and prompts change accordingly.

### Cold archive

Beats are the record and are **not archived**; they stay hot and are exported by
`record_archive`. The archive keeps its value for the bulky parts: run items and events.
It gains a stream `run_items` that replaces `messages`, with the same segment manifests,
watermarks, sealing and GC (decision D3).

### Requests and the Responses store

- **`run_requests`** keeps the idempotency key, the input hash, state and `run_id`. The
  user beat is appended when the request is accepted, and the request refers to it
  (`input_seq`). `text`, `file_ids` and `run_request_files` are removed.
- **`responses`** keeps ids, principal, sequence, status, usage, errors and metadata.
  `input_text` and `response_input_files` are removed: the input is the user beat.
  `output` keeps only the provider-shaped envelope, with its text taken from the answer
  beat when served. `last_message_id` becomes `answer_seq` with the timeline id.

## Upgrade step 25 → 26

Prerequisites, per AGENTS.md:

- Freeze revision 25 fixtures first (`tests/fixtures/schema25.{sqlite,postgres}.sql`).
  They must include forks, an archived message range, a waiting tool call, a deferred
  authorization, a compaction summary, a queued request with a file, and a stored
  Response. Only revisions 22–24 are frozen today.
- `HEAD = 26`, with one entry in `UPGRADES`.

The step, per conversation, parents before children, in one transaction per conversation
so that it can resume:

1. Create the root timeline (or the branch timeline, for a fork) and set
   `conversations.timeline_id`.
2. Walk `messages` in id order. Messages in cold segments are read through the archive,
   which needs the blob store: see "Cold messages" below.
   - A **user** message becomes a `complete` user beat. Its attachments become file parts
     (the files already exist in `files`).
   - An **assistant** message with text and no tool calls becomes the answer beat of its
     run, `complete`.
   - An **assistant** message with tool calls, and a **tool** message, become `run_items`
     of their run, anchored to the run's answer beat.
   - A run that ended without an answer gets a `failed` answer beat, with the code taken
     from the run's reason.
   - A run that is still waiting (tool continuation or authorization) gets a `pending`
     answer beat. Its items keep their ordinals, so the waiting `tool_executions` row
     resolves after the upgrade.
   - Record the mapping `message id → (seq or (run_id, ordinal))` in a temporary table.
3. Re-key, through the mapping: `runs`, `tool_executions`, `model_requests`, `responses`,
   `context_checkpoints`, and `summaries` (into `summary` derivations).
4. Attachment notes become `description` or `extraction` derivations, `ready`, on the
   beat that first carried the file.
5. Forks: `parent_until` maps to the beat at or before it. `create_branch` already
   requires a clean boundary (`require_clean`), so a fork point should never fall inside
   a run. If one does (data written before that check existed), the fork point moves to
   that run's input beat, and the upgrade reports it.
6. Drop `history_chunks` rows and mark each conversation for reindexing. The index is
   rebuilt by the existing workers.
7. Verify each conversation:
   - the number of user and answer beats equals the number of user and final assistant
     messages;
   - the concatenated text digest is unchanged;
   - every `tool_executions` row resolves to an item.
   Any mismatch aborts that conversation's transaction, and the upgrade reports it.
8. Drop `messages` and `attachments`, and the removed columns.

**Cold messages.** SQL upgrade steps cannot read blobs. Revision 25 solved the same
problem with a separate pass (`manage seal-blobs`) and a refusal to start until it was
done. Revision 26 does the same:

- The SQL step converts hot history and records `history_migrated_at = NULL` for every
  conversation that has cold segments.
- `manage migrate-history` reads those segments, appends their beats and items (which
  precede the hot ones, so the seqs are allocated in order), and is repeatable.
- Runs refuse to start on a conversation that is not migrated.

## Public API changes

- **`AgentSDK.run`.** Still takes text and files; it appends the user beat. New:
  `run(timeline_id=..., seq=...)` runs from an existing beat. This is the path a host
  like Relay would use if it moved its own LLM loop onto SDK runs.
- **`read_messages`.** Removed. Readers use `Timelines` reads, plus the new
  `runs.items(run_id)` for run detail.
- **`Message`.** Removed from the public types. `Beat` and a new `RunItem` replace it.
  Update `tests/contracts/public_api.json` and `docs/api.md`.
- **Forks.** `create_branch` returns a branch timeline id together with the conversation.
- **Unchanged.** The Responses API (HTTP) is unchanged externally.

## Work plan

| Phase | Content | Exit criterion |
| --- | --- | --- |
| 0. Prerequisites | Land the job-log work (uncommitted in the main checkout). Merge `schema-25` into `main` (a fast-forward). Freeze the revision 25 fixtures. | `main` holds 25 and the job logs; fixtures committed. |
| 1. Schema | `run_items`; `conversations.timeline_id`; the `runs` and `tool_executions` columns; removals. `HEAD = 26`. | `check_schema` passes on a fresh database. |
| 2. Write path | Requests append the user beat; runs write the pending answer beat and run items; failure states map to beat codes. | The loop tests pass with beats as the only conversation output. |
| 3. Read path | Projection with run items; compaction as a derivation; checkpoints by seq; search re-keyed; archive stream `run_items`. | The context, compaction, archive and search tests pass; reads stay bounded (keyset, indexed). |
| 4. Forks and Responses | Branch timelines for forks; the Responses store on beats. | The Responses conformance tests pass, including concurrent continuation. |
| 5. Upgrade | The SQL step and `manage migrate-history`; verification. | Upgrades from 24 and 25 fixtures produce the same rendered history; waiting tool calls and authorizations resume. |
| 6. Whole suite | All 66 test modules, on PostgreSQL and SQLite; a timing check of history reads and of the upgrade on a large synthetic store. | Green on both databases; reads stay keyset-bounded. |
| 7. Documents | `docs/api.md`, `architecture.md`, `lifecycle.md`, `tools.md`, CHANGELOG, contract. Rebuild Relay's vendored wheel and run Relay's tests (no behaviour change expected). | Relay's 1,114 tests pass on the new wheel. |

## Risks

| Risk | Mitigation |
| --- | --- |
| The core loop changes under every feature: compaction, overflow recovery, tools, the Responses API. | Phases 2–4 keep the existing loop tests as the oracle. No test is rewritten to fit; only addresses (message id → seq) change. |
| The upgrade loses a waiting tool call or an authorization. | Fixtures with both; step 7 verifies that every `tool_executions` row resolves; an end-to-end test resumes a waiting call after the upgrade. |
| Cold history needs blob access during the upgrade. | A separate, repeatable `manage` pass, and a refusal to run on conversations that are not migrated. This is the revision 25 pattern. |
| Run items grow faster than beats. | They are archived; beats are not. |
| Conflicts with uncommitted work in the main checkout. | Phase 0 lands that work first. |

## Decisions needed

- **D1. Earlier tool steps in context.** Today the model sees earlier runs' tool calls
  and results verbatim until compaction. *Recommended:* keep that (include the items of
  runs whose answers are in the verbatim window), so model behaviour does not change.
  The alternative, answers only, saves tokens but changes behaviour.
- **D2. One rolling summary or two.** The compaction `summary` (for the agent model) and
  Relay's `briefing` (for the speech model) are both rolling summaries of older beats.
  *Recommended:* keep two kinds. They are sized and worded for different models, and
  each is rebuilt only when its reader needs it.
- **D3. Archive beats too?** *Recommended:* no. Beats are small text rows and are the
  record. Archiving them would make every history read depend on blob access.
- **D4. Visible tool steps.** *Recommended:* off by default; a host opts in per run.
  Relay shows its own task and approval cards and does not need them.
