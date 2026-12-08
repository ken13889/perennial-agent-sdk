# One conversation record: the timeline owns history and files

Status: **accepted design** (decisions recorded at the end). **Revision 25 is
implemented**; the Relay cut-over follows, then revision 26. It builds on
[multimodal-conversations.md](multimodal-conversations.md) (schema revision 24).

## Goal

A host such as Relay should keep no conversation history and no files of its own. The SDK
stores each conversation once: what was said, by whom, in which order, with which files,
and what state each entry is in. Hosts and models read that one record through bounded
views. Nothing is stored twice.

The rule, in two parts:

1. **Source data is stored once.** A message, a file, a voice note or a call turn has
   exactly one row (and, for media, one encrypted blob).
2. **Derived data is allowed when it is labelled and can be rebuilt.** Transcripts,
   descriptions, extracted text, summaries, the briefing and search indexes are
   derivations or indexes. They name their source and are never read as the source.

## Where the same data is stored more than once today

| Data | Stored in | Why it is a copy |
| --- | --- | --- |
| A user's text message (SDK run) | `run_requests.text`, `messages.content`, and a beat's `text` if the host also keeps a timeline | The request, the LLM transcript and the timeline each keep the text. |
| An assistant answer (SDK run) | `messages.content`, and a beat's `text` | Same as above. |
| A file's meaning for the model | `attachments.note` and a `description` derivation | Two mechanisms for the same thing. |
| Relay messages (3.21) | Relay `messages.text` and `timeline_beats.text` | The timeline mirrors Relay's table. |
| Relay files (3.21) | Relay `artifacts` (metadata, description, extracted text) and blobs; beats hold references | The SDK `files` registry exists but is unused. |
| Relay branches | Up to 1,000 parent messages copied into the branch, artifact rows cloned | Branching is implemented by copying. |

Search chunks (`history_chunks.text`) are an index and may stay, as long as they are
rebuilt from the record and never read as the record.

## Target model

### The timeline is the conversation

Every conversation is a timeline. Each thing that happens in it is one beat: a typed
message, a voice note, a call (as a session beat), a shared file, an assistant answer, a
tool step the user should see, a reference to an approval. The LLM no longer has its own
copy of the conversation; it reads a projection of the timeline (see "Model runs").

### Beat lifecycle

Beats stay ordered and idempotent (`seq`, `client_ref`). They gain a controlled state, so
a host does not need its own message table to track progress:

| Field | Values | Meaning |
| --- | --- | --- |
| `state` | `pending`, `complete`, `failed` | `pending`: waiting for its text (a voice note before its transcript, an answer being generated). |
| `error` | short code and safe message | Why it failed, for example `no_speech`. Never provider text. |

Allowed changes, each bumping the beat's `revision` so the change feed carries it:

- `pending` → `complete`, setting the text once (a transcript or the final answer). A
  transcript filled this way is the beat's text, not a derivation copy: the derivation
  records only that it produced it.
- `pending` → `failed`, with an error.

A complete or failed beat never changes again. Messages are neither edited nor deleted;
a conversation is removed only as a whole, by the existing operator action.

### Retry in place (revision 27)

A failed beat keeps its error until it is retried. Retrying continues in place:

- `retry(timeline_id, seq)` accepts only the **last** beat of the conversation. A failed
  beat becomes `pending` again, with the same parts and file references, and its error
  is cleared. A pending beat is returned unchanged. For a failed voice note the
  transcript is requested again; for a failed answer the host starts a new answer after
  the same user turn.
- The failure becomes an operational fact: the SDK logs `beat_retried` (timeline, seq,
  error code) and counts `continuum.timeline.beat_retries` by error code. Hosts export
  their own counters to their monitoring (Relay: Prometheus and Grafana).
- No branch is created and the head does not move, so the run engine and every reader
  keep using one timeline. Retry branches written by revision 25 or 26 are still read
  through their head.

### Relations instead of copies

| Relation | Use |
| --- | --- |
| `reply_to` | An answer to a beat (exists). |
| `session` | A call's child timeline (exists). |
| `branch` (new) | A timeline created as `branch_of(parent, through_seq)`. It reads the parent's beats up to `through_seq` through the relation and appends its own after them. Nothing is copied. Written by retry before revision 27; a host may offer branching to its users (Relay does not). |
| `refers` (new) | A link to a record the SDK does not own: `authorization:<id>` (an approval in continuum-authorization), `task:<id>`, `form:<id>`. The beat holds the reference; the record stays where it is. |

### Files: one registry, encrypted

The SDK `files` registry and blob store become the only file storage. Beats reference
files by `file_id`. The host URI form (`relay-artifact:<id>`) remains for hosts that keep
their own storage, but a host following this design does not use it.

| Capability | Today | Proposed |
| --- | --- | --- |
| Encryption at rest | None ("Blobs are not encrypted by the SDK") | AES-256-GCM per object. The data key comes from a host-supplied master key by key id. The blob carries a versioned header with that key id, so keys can rotate. The file id and owner are bound as associated data, so a blob cannot be swapped for another. |
| Blob names | `sha256(owner)/sha256(content)` | With encryption on, `HMAC(owner key, content)` replaces the plain content hash, so the storage provider cannot test whether a known file is present. Deduplication within one owner keeps working. |
| Intake checks | Size limits, per-owner quota | Plus content sniffing against the declared media type, and an optional host validator (for example "decode the image") that runs before the file is `ready`. |
| Model-facing meaning | `attachments.note` | `description` and a new `extraction` derivation (PDF and document text). `attachments.note` is removed. |
| Large derived text | n/a | Extraction output above a threshold (proposed 200,000 characters) is stored as a derived text file, and the derivation references it, so no large text goes into SQL. |
| Deletion | Conversation deletion removes unreferenced files | Unchanged. Single files are not deleted on their own. |

The registry is the single file store.

**Knowledge (to do in the SDK).** Searchable collections of documents belong in the SDK,
built on this registry: a collection is a list of file ids plus a rebuildable lexical and
dense index over their extracted text. It is designed separately later. Relay's current
knowledge collections are removed at the cut-over and are not migrated.

### Model runs read the timeline

This is the largest change inside the SDK. Today a run keeps an LLM transcript
(`messages`) that is the conversation as the model saw it. In this design:

- A run starts from a beat (the user's turn) instead of a request text. Its input is a
  projection of the timeline for the model's card: older beats as summaries or the
  briefing, recent beats in full, files as parts within the model's limits.
- The assistant's answer is written as a beat (`pending`, then `complete`). Tool steps
  the user should see are beats with a `data` part.
- The run keeps only execution detail that is not conversation: provider items
  (reasoning, encrypted state), tool calls and results (`tool_executions`,
  `tool_results`), and usage. These rows point at beats by `(timeline_id, seq)`.
- `run_requests` keeps the idempotency key and hash, not the text.
- Summaries, compaction checkpoints, archive segments and `history_chunks` are keyed by
  beats instead of message ids. Search covers beats and ready derivations, with the
  existing lexical and optional dense index.

After this change the `messages` and `attachments` tables no longer exist. The
OpenAI-compatible `responses` store must be checked under the same rule: it may keep
response ids and provider state, but its input and output text must be the beats.

A host that writes its own turns runs the agent on them with `answer()`; its beats are
read with their derivations and calls, and a beat it posts during a tool round is shown
after the round. See [host runs](host-runs.md).

### Change feed and pagination

Unchanged in principle: every list is keyset-paginated and the revision feed covers beats
(including state changes) and derivations. A host builds its phone sync
on `changes(after=revision)` and needs no event table of its own for conversation data.

### Export and import

A backup must hold the record and its files together. The SDK provides a streaming
`export(owner=None)` that writes rows and the blobs they reference, with a manifest of
counts and digests. `import` restores into an empty store and verifies every digest. A
host backs up its own tables next to it. Encrypted blobs are exported as stored. The
master keys are not in the export and must be kept separately.

## What the host keeps

| Kept by the host | Why |
| --- | --- |
| Accounts, sessions, MFA, phone pairing and device grants | Identity and access to the host itself, not conversation data. |
| Approval policy and decisions | In continuum-authorization. Beats refer to them. |
| Tasks, agents, schedules, tool connections, notifications | The host's own domain. Beats refer to tasks. |
| Runtime coordination (conversation locks, "call in progress") | Short-lived state, not history. |
| Conversation settings that are not history (title, pinned model) | Optional: the title can live on the timeline instead. |

For Relay this removes the `messages` and `artifacts` tables, the `timeline_sync` cursor
and the event-to-timeline sync. Relay's knowledge collections (`knowledge_collections`,
`knowledge_chunks`, `chunk_embeddings`, `embedding_runs`, the `search_knowledge` tool and
its routes) are removed until the SDK provides knowledge. Relay also drops branching (the branch route and
`conversation_branches`): a Relay conversation is one linear timeline.

## Schema plan

Two revisions, so a host can stop holding history before the SDK's run engine changes.

**Revision 25: the record and the files.** This is enough for Relay to drop its own
tables, because Relay does not use SDK runs today.

- Beat `state` and `error`; the `refers` relation; branches (`timelines.link = 'branch'`,
  `root_id`), the conversation head (`head_id`) and `retry`; reads that follow a head's
  lineage. A branch is a timeline link, not a beat relation.
- File encryption for every blob (files, tool results, archive segments), keyed blob
  names, intake checks (`Files`, usable without `AgentSDK`) and the `extraction`
  derivation. Derived text keeps the 200,000-character derivation limit; storing larger
  derived text as a file is left for later.
- `record_archive.export_record` / `import_record`.
- Upgrade step: existing beats become `complete`; existing sessions get
  `link = 'session'`. A database that already holds blobs records
  `blobs_sealed_at = NULL`, and the SDK refuses to start until `manage seal-blobs` has
  sealed every blob (repeatable; file blobs move to keyed names). Nothing reads plaintext
  blobs at run time, so there is no "version 0" read path.

**Revision 26: runs on the timeline.** Implemented as designed in
`docs/revision-26-plan.md` (implementation design): positions on the conversation's
timeline, user turns and answers as beats, run detail as `run_items`, fork timelines,
the `migrate-history` pass and tool steps. Still open: removing the request text from
`run_requests` and the Responses store, moving attachment notes to derivations, and
archiving beat content.

The original plan:

- Runs start from beats and write answer beats; provider items and tool steps point at
  beats; `messages`, `attachments` and the request text are removed.
- Summaries, checkpoints, archive segments and search chunks are re-keyed to beats.
- Upgrade step: each existing conversation's transcript becomes a timeline. User and
  assistant messages become beats; tool calls, results and provider items stay as run
  detail linked to those beats; waiting tool calls and authorizations are preserved.
  Fixtures for revisions 24 and 25 are frozen first, as AGENTS.md requires.

## Relay cut-over (after revision 25)

One migration, no period with two writable copies:

1. Back up, and verify the backup.
2. With Relay stopped, move each artifact's bytes into SDK files (decrypt with Relay's
   key, encrypt with the SDK's), check that the SHA-256 is unchanged. Each file keeps its
   artifact id (`OwnerFiles.adopt`), so beats, tasks and approvals need no new ids.
3. Bring each beat to its final state from the Relay message (`status`, `error`,
   `audio_artifact_id`, approvals, tasks). Knowledge collections are dropped. Conversations that were created as branches
   become ordinary conversations: their copied messages are their own history from then on.
4. Switch every reader and writer to the SDK: the web workspace, the phone snapshot and
   `/sync`, search, the LLM context, voice notes, calls, backup and restore.
5. Drop `messages`, `artifacts`, `branches` and the knowledge tables, and delete the old
   objects. Relay runs this once, from its bootstrap, before the API and worker start.

Acceptance before step 5: message and file counts match; every file's digest matches;
the phone, the web UI and a call show the same conversation as before; backup and
restore of the SDK store and Relay's remaining tables round-trip.

## Not in scope

- Editing or deleting single messages or files. Messages are permanent; a conversation
  is deleted only as a whole.
- Branching by hand in Relay. Relay shows one linear conversation; it branches only
  automatically, when a failed request is retried.
- Knowledge (to do in the SDK, see above).
- End-to-end encryption, or encrypting text columns. Text is protected by the database,
  as today; files are encrypted by the SDK.
- Moving Relay's accounts, devices or tasks into the SDK.

## Risks

| Risk | Mitigation |
| --- | --- |
| Revision 26 touches the core LLM loop (context, compaction, archive, search). | It ships separately, after revision 25 is in use, with the existing loop tests re-run on timeline-based runs. |
| Re-encrypting existing blobs takes time on large stores. | Resumable pass with progress, run during the upgrade window; reads accept version 0 only until the pass finishes. |
| A lost master key makes every file unreadable. | Key ids, rotation, and documented key backup; `export` refuses to run without confirming the key is backed up. |
| Relay branch conversations already hold copied messages. | They become independent conversations at the cut-over; no new copies are made afterwards. |
| Relay's migration is large (22 of 72 backend modules use its message or artifact models). | Rehearsed on a restored copy of the acceptance stack before the real cut-over. |

## Decisions

1. **Master key.** The SDK has its own master key, separate from any host key. Relay gets
   a new secret for it; Relay's `STORAGE_ENCRYPTION_KEY` is needed only to read the old
   artifacts during the cut-over.
2. **Order of work.** Revision 25 and the Relay cut-over first, then revision 26.
3. **Deletion.** Messages and files are never deleted on their own.
4. **Branching.** An SDK capability used by retry. Relay shows one linear conversation.
5. **Knowledge.** Removed from Relay; an SDK feature to design later.
