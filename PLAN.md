# Feature plan: files of any type, shared-history branching, Conversations API

Five tasks, in this order. Each task ends with a green gate before the next begins.

1. Files: any type, owner-scoped registry, deployment-selected storage, handler hook
2. `/v1/files` upload endpoint and `file_id` references
3. Shared-history branching in the SDK core (replaces the copying fork)
4. Branching through `previous_response_id`
5. `/v1/conversations`

## Ground rules

- `AGENTS.md` applies: dev mode, no legacy code, no compatibility fallbacks, no
  migrations. Bump `SCHEMA_VERSION`; databases are recreated.
- **Nothing is deletable over HTTP.** No `DELETE` route is added for responses,
  conversations, items or files, and `store: false` stays rejected. Conversation deletion
  remains an operator action only (`manage delete-conversation` and the Python scope).
- **The SDK never fetches a URL** and never unpacks, executes or interprets an uploaded
  file. A file the model cannot view natively is stored and described, nothing more.
- **Owner isolation:** every new read path authorizes through the owner scope. A
  missing object and another owner's object are indistinguishable (404 /
  `UnknownConversation`), for conversations, responses, items and files alike.
- Bytes and base64 never reach a token counter, event, hook snapshot, log or search index.
- Every behavior change gets a test that fails before the change. Tests must not order
  concurrent work with sleeps; use events/barriers.
- Regenerate the contract snapshot (`UPDATE_CONTRACTS=1 python -m pytest
  tests/test_contracts.py`) and list the diff in the report.
- Update docs with the code: `docs/attachments.md`, `docs/responses-api.md`,
  `docs/api.md`, `docs/architecture.md`, `docs/operations.md`, `docs/status.md`, README.
- Gate per task: offline `pytest -m "not integration"` with coverage >= 85, `ruff`,
  `mypy`, `compileall`, then the Docker Compose gate. Report exact commands and results.

---

## Task 1 — Files: any type, owner-scoped registry, storage backend, handler hook

### 1.1 Data model

Replace the per-conversation attachment model with an owner-scoped file registry plus a
per-conversation link.

- New table `files`: `id` (`file_` + 32 hex, unique per upload), `owner_id`, `sha256`,
  `key`, `byte_size`, `media_type`, `filename` (sanitized, nullable), `kind`
  (`image` | `text` | `document` | `other`), `purpose`, `created_at`. Index on
  `(owner_id, created_at, id)` and on `key`.
- Blob key: `sha256(owner_id)[:32] + "/" + sha256(content)`. Identical bytes uploaded
  twice by one owner are **one blob and two file rows**, so each upload keeps its own
  name. Bytes are never shared across owners.
- `attachments` becomes the link table: `(conversation_id, file_id)` primary key, plus
  `note` (text, nullable), `note_attempts` (int), `created_at`. `messages.attachments`
  holds ordered file IDs.
- Remove `blob_key(conversation_id, archive_namespace, ...)`, the `att_` content-hash
  IDs and `_discard_prepared_attachments`. A file row is now durable from the moment it
  is uploaded, so a refused run start leaves an ordinary unreferenced file, not an
  orphan blob. When `start_run` returns an existing run (`_created` false), delete the
  file rows this call created inline.
- `input_hash` keeps covering the ordered content digests (not file IDs), so a replay
  with re-uploaded identical bytes is still the same request.

### 1.2 Accept anything

- `AttachmentConfig.enabled` defaults to **true**.
- Classification never rejects on type:
  - `image`: declared PNG/JPEG/GIF/WebP **and** the signature matches.
  - `document`: declared `application/pdf` and starts with `%PDF-`.
  - `text`: declared `text/*` or JSON/XML/YAML, valid UTF-8, and within
    `max_text_chars`.
  - everything else, including a declared type whose signature does not match or text
    that is too long: `other`.
- Still enforced: `max_bytes_per_file` (raise the default to 100 MiB),
  `max_files_per_message`, `max_bytes_per_message`, and a new optional
  `max_total_bytes_per_owner` (default `None`; when set, an upload that would exceed the
  owner's summed `byte_size` is refused).
- File names: keep the existing sanitization; never use a client name in a storage key.

### 1.3 Rendering

For each attachment on a message, in order:

1. `text` -> inlined as text (unchanged).
2. `image` / `document` and the selected endpoint declares the modality -> native part
   (unchanged).
3. Otherwise -> a text part: the link's `note` when present, else the default notice:
   `[file <id> "<name>" (<media type>, <size>) was uploaded and is stored. It cannot be
   read in this conversation: no tool is available to open this file type.]`

The same text is used in the counting view, hook snapshots, `transcript_text` and
summaries.

### 1.4 Handler hook

New optional constructor argument `AgentSDK(attachment_handler=...)`:

```python
@dataclass(frozen=True, slots=True)
class AttachmentContext:
    file_id: str
    filename: str | None
    media_type: str
    kind: str
    byte_size: int
    sha256: str
    owner_id: str
    conversation_id: str
    run_id: str
    identity: ExecutionIdentity | None
    read: Callable[[], Awaitable[bytes]]          # loads the bytes on demand
    stream: Callable[[], AsyncIterator[bytes]]    # bounded chunks, for large files

AttachmentHandler = Callable[[AttachmentContext], Awaitable[str | None]]
```

- Purpose: a future host uploads the file to a VM/sandbox and returns what the model
  should be told (for example the path inside the sandbox). No handler ships now.
- When called: at the start of driving a run, before its first generation, for each
  attachment on the run's input message whose link has `note IS NULL` and that is
  **not natively viewable**: kind `other`, or `image`/`document` when no configured
  endpoint (primary and fallbacks) declares that modality.
- Result: a non-empty string is truncated to `AttachmentConfig.note_max_chars`
  (default 2000) and stored in `attachments.note`. `None` leaves the default notice.
- Failure isolation: bounded by `handler_timeout_seconds` (default 30). An exception or
  timeout never fails the run: log `attachment_handler_failed` (type only), emit
  `attachment.handler_failed`, increment `note_attempts`, use the default notice. It is
  retried at the start of the next run of that conversation while `note_attempts <
  handler_max_attempts` (default 3).
- Events: `attachment.handled` with `file_id` and note length, never the note text or
  bytes.
- A branch (Task 3) reads its parent's notes for inherited messages; it does not re-run
  the handler for them.

### 1.5 Storage backend, selected by the deployment only

- Remove the `attachment_store=` constructor argument. No public API selects the backend.
- The backend is read from the **process environment** when `AgentSDK` is constructed,
  not from `SDKConfig`, so embedding code cannot choose it:
  - `CONTINUUM_ATTACHMENTS_BACKEND` = `local` (default) | `s3`
  - `CONTINUUM_ATTACHMENTS_S3_BUCKET`, `..._S3_PREFIX`, `..._S3_REGION`,
    `..._S3_ENDPOINT_URL` (for MinIO). Credentials come from the standard AWS chain;
    never from SDK config, never logged.
  - `local` uses `AttachmentConfig.directory`.
- An unknown backend value, or `s3` without a bucket or without `boto3`, raises
  `ConfigurationError` at construction (fail closed, never fall back to local).
- New module `blobstores.py`: move `FilesystemArchiveStore` there (rename
  `FilesystemBlobStore`), add `S3BlobStore`. New optional extra `s3 = ["boto3>=1.34,<2"]`.
- Extend the `BlobStore` protocol for large files:
  `put_file(key, path)` and `iter_bytes(key, chunk_size) -> Iterator[bytes]`, next to
  `put/get/delete`. Uploads are spooled to a temporary file while hashing, then stored
  with `put_file`; the full content is never required in memory for storage.
  Integrity: local keeps write-fsync-replace and verifies by re-hash; S3 sends
  `ChecksumSHA256` and does not read the object back.
- The cold-archive store (`archive_store=`) is unchanged and out of scope.
- Log the selected backend once at startup (`attachment_backend`, no credentials).

### 1.6 Python API

- `as_owner(o).upload_file(data | path, *, filename, media_type, purpose="user_data")
  -> JSON`, `get_file(file_id)`, `list_files(limit, after)`, `read_file(file_id)`.
- `attachments=` on `run`/`enqueue` accepts `Attachment(...)` (uploaded inline, as
  today) and `FileRef(file_id)`. A `FileRef` to another owner's or a missing file is a
  `ValueError("Unknown file")` raised before anything is written.
- Operator delete of a conversation removes its links, then file rows that no link in
  any conversation references, then blobs no file row references. A file never linked
  to any conversation is not touched by conversation deletion.

### 1.7 Tests

- A zip, a `.docx`, and a PNG-named zip are accepted as `other`; the model receives the
  default notice and no bytes.
- Same bytes, two names, one owner: one blob, two rows, each prompt shows its own name.
- Same bytes, two owners: two blobs; neither prompt shows the other's name.
- Handler: returned note is rendered and stored; called once across multiple steps and
  across a resume; exception and timeout keep the run going with the default notice and
  are retried up to the limit; never called for a natively viewable image.
- Backend selection: default local; `s3` with a fake client stores and reads; `s3`
  without bucket/boto3 and an unknown value fail at construction; no constructor
  argument selects a store (contract test).
- `max_total_bytes_per_owner` refuses the upload that crosses it.
- One integration test against MinIO added to `compose.test.yaml` (put, read, delete).
- Existing attachment tests are rewritten to the new model, not kept beside it.

---

## Task 2 — `/v1/files` and `file_id` references

### 2.1 Endpoints (OpenAI Files API shapes)

| Route | Behavior |
| --- | --- |
| `POST /v1/files` | `multipart/form-data` with `file` and `purpose`. Returns the file object. |
| `GET /v1/files/{id}` | File object. |
| `GET /v1/files` | Cursor-paginated list (`limit` 1..100 default 20, `after`, `order`), owner-scoped. |
| `GET /v1/files/{id}/content` | The bytes, streamed. |

File object: `{"id", "object": "file", "bytes", "created_at", "filename", "purpose"}`.
No `DELETE`.

### 2.2 Requirements

- Parse multipart as a stream (add `python-multipart` to the `responses` and `test`
  extras). Never buffer the whole body: spool to a temp file, hash incrementally,
  enforce `max_bytes_per_file` while reading and answer 413 as soon as it is crossed.
  The JSON `max_body_bytes` limit does not apply to this route.
- `purpose`: accept `user_data`, `assistants`, `vision`; store it; reject others (400).
- Content download: `Content-Type: application/octet-stream`,
  `X-Content-Type-Options: nosniff`, `Content-Disposition: attachment` with the
  sanitized name. Never serve a stored type that a browser could render.
- A client disconnect mid-upload leaves no file row and no blob.
- In `/v1/responses` input: `input_file` and `input_image` accept `file_id`; inline
  base64 `data:` URLs keep working (and create a file row). Remote URLs stay refused
  with `url_not_allowed`. An unknown or foreign `file_id` is 404 `file_not_found`.
- The response's `request_hash` covers content digests in both forms, so the same
  request sent by `file_id` or inline is one idempotent request.

### 2.3 Tests

Round trip with the official `openai` client (`files.create`, `files.retrieve`,
`files.list`, `files.content`, then `responses.create` with `file_id`); oversize stream
is cut with 413 and leaves nothing behind; cross-owner retrieve/content/reference are
404; pagination is stable across inserts; download headers are as specified.

---

## Task 3 — Shared-history branching in the SDK core

Goal: a branch stores nothing of its parent's history. History is append-only and
permanent, so a branch points at it.

### 3.1 Model

- `conversations`: add `parent_id` (nullable FK) and `parent_until` (int, default 0).
  A branch starts with `next_message_id = parent_until + 1`, so message numbering is
  continuous across the lineage.
- **Normalization invariant:** a conversation's parent always *owns* message
  `parent_until` (that is, `parent.parent_until < child.parent_until`). Branching
  conversation C at a message that C itself inherited attaches the new branch to the
  ancestor that owns that message. Chains therefore only grow when a branch really
  adds its own messages before being branched again.
- A branch belongs to the same owner as its parent. The branch point must be a clean
  boundary (no open tool round, no unfinished run at or before it); keep the existing
  boundary validation and its "nearest valid boundary" error.
- Creating a branch must **not** take the parent's run lease: everything at or below
  the branch point is immutable, and a parent with a run in progress must still be
  branchable from an earlier completed point. Validate and insert in one transaction.

### 3.2 Reads

- Resolve the lineage once per read into ordered segments
  `[(owner_conversation, first_id, last_id), ...]` with a single recursive query (or a
  bounded loop with a cycle/depth guard, `max_branch_depth` default 256, enforced at
  creation).
- `Store._history_rows(cid, "messages", ...)` is the only place that changes: it splits
  the requested range across segments and reads each from its owning conversation,
  using that conversation's own hot rows, `archived_until` and archive manifests. Rows
  are returned with `conversation_id` set to the requested conversation and `run_id`
  cleared for inherited rows. The existing read-only transaction, bounded retry and
  clamp-to-last-ID behavior are preserved per segment.
- The `events` stream is not inherited; a branch's events start at 1.
- Attachment links and notes for inherited messages resolve through the lineage.

### 3.3 Summaries, context, archive

- At creation the branch **references** (does not copy) the parent's newest summary
  with `through_id <= parent_until`: set `summary_id` and `summary_until` to it. If the
  parent was summarized past the branch point, an older summary in its chain is used;
  if none qualifies, the branch starts unsummarized and compacts normally.
- New summaries created by the branch belong to the branch.
- Small per-conversation metadata (context checkpoints for the referenced summary) may
  be copied. Message rows, archive manifests, chunks and summary text must not be.
- The branch's own `archived_until` starts at `parent_until`; its sweep only ever
  archives its own rows. The parent keeps archiving its rows on its own timers.

### 3.4 History search

- Extend the index and store search paths from one conversation to a scope list:
  `[(conversation_id, max_message_id | None), ...]` built from the lineage. Update the
  `VectorIndex` protocol, the Qdrant adapter (one filter with `should` clauses, each a
  conversation match plus a message-id range), the lexical path and `FakeIndex`.
- A branch indexes only its own messages. No chunk is duplicated.

### 3.5 Deletion (operator only)

- Deleting a conversation that any conversation names as `parent_id` is refused with a
  new `ConversationHasBranches` error listing the count. Deleting a branch removes only
  the branch's own rows.

### 3.6 API

- `fork_conversation(source_id, new_id, through_message_id=None)` keeps its name and
  becomes the branch operation. Delete the copying implementation entirely.
- `list_conversations` rows and `status` include `parent_id` and `parent_until`.

### 3.7 Tests

- Branching writes zero message, chunk, manifest and summary rows (assert row counts).
- A branch reads inherited history correctly when the parent's rows are hot, cold, and
  split across the watermark; and after the parent archives rows *after* the branch was
  created.
- Parent and branch diverge: each appends, neither sees the other's new messages.
- Branch of a branch of a branch; normalization (branching at an inherited message
  attaches to the owning ancestor); depth limit refused at creation.
- Branch from a parent whose summary is past the branch point uses the older summary or
  none, and the model prompt never contains parent content from after the branch point.
- History search in a branch finds inherited content up to the branch point and never
  beyond it; parent search never finds branch content.
- Branch while the parent has a run in progress succeeds without `ConversationBusy`.
- Operator delete of a parent with branches is refused; deleting the branch works and
  leaves the parent intact.
- Cross-owner branch attempt is `UnknownConversation`.
- Inherited attachments render in the branch with the parent's note.

---

## Task 4 — Branching through `previous_response_id`

- `responses`: drop the unique constraint on `previous_response_id`; add
  `last_message_id` (set when the response completes, the last message its run wrote).
- `POST /v1/responses` with `previous_response_id = P`:
  - P not found / not owned -> 404 (unchanged). P not `completed` -> 409 (unchanged).
  - P is the tip of its conversation -> continue in place (unchanged).
  - P already has a continuation in its conversation -> **branch**: create a
    conversation with `parent_id = P.conversation`, `parent_until = P.last_message_id`,
    and create the new response there with `previous_response_id = P.id`.
  - Decide tip-or-branch inside the transaction that inserts the response row, with P's
    row locked, so two concurrent continuations of the same tip produce one in-place
    continuation and one branch, never an error and never two responses in one slot.
- Remove the `conversation_fork_unsupported` error and its docs.
- Idempotency-Key replays still return the original response and never create a branch.
- Every response object carries `"conversation": {"id": ...}`.
- Tests: regenerate from an old response three times -> three distinct conversations
  sharing the parent's history, each answer sees only history up to P; concurrent
  continuation race; replay does not branch; branch from a response whose conversation
  has since been archived to cold storage; cross-owner 404.

---

## Task 5 — `/v1/conversations`

OpenAI Conversations API shapes. New conversation IDs from HTTP are `conv_` + 32 hex
(replace the `rc_` prefix everywhere).

### 5.1 Endpoints

| Route | Behavior |
| --- | --- |
| `POST /v1/conversations` | Create. Body: optional `metadata`. A non-empty `items` is 400 `unsupported_parameter`. |
| `GET /v1/conversations/{id}` | `{"id", "object": "conversation", "created_at", "metadata"}` plus `parent_id` when branched. |
| `POST /v1/conversations/{id}` | Replace `metadata` (same limits as response metadata). |
| `GET /v1/conversations` | Extension, documented as such: owner-scoped cursor-paginated list. |
| `GET /v1/conversations/{id}/items` | Paginated items (below). |
| `GET /v1/conversations/{id}/items/{item_id}` | One item. |

`POST .../items`, and every `DELETE`, answer 405.

Add a `metadata` JSON column to `conversations`.

### 5.2 `conversation` on `/v1/responses`

- Accept `conversation` (an ID string or `{"id": ...}`); mutually exclusive with
  `previous_response_id` (400 when both are given).
- It appends to that conversation's tip. An unfinished run there is 409
  `conversation_busy` (existing behavior).

### 5.3 Items and pagination

- Query: `limit` (1..100, default 20), `after` (item ID), `order` (`desc` default,
  `asc`). Response: `{"object": "list", "data", "first_id", "last_id", "has_more"}`.
  Unknown query parameters are 400.
- One stored message maps to one or more items, in a fixed order:
  - user message -> `message` item, role `user`, content `input_text` plus one
    `input_image` / `input_file` part per attachment carrying `file_id` and filename
    (metadata only; bytes are fetched through `/v1/files/{id}/content`);
  - assistant message -> a `message` item with `output_text` when it has content, then
    one `function_call` item per tool call;
  - tool message -> `function_call_output`.
  - Reasoning text and the conversation summary are not exposed.
- Item IDs are opaque, stable and encode `(message_id, ordinal)`, so `after` resumes
  exactly, including in the middle of a message that produced several items. A
  malformed or foreign cursor is 400 `invalid_cursor`.
- Pages are filled by bounded range reads through `Store._history_rows` (never a full
  conversation load, never `OFFSET`), so cold storage and inherited parent history are
  covered transparently. A cold-storage failure is 503, not a truncated page.
- Items of an in-progress run are returned as far as they are durably written.

### 5.4 Tests

Official-client round trip (`conversations.create/retrieve/update`,
`conversations.items.list` auto-pagination, `responses.create(conversation=...)`);
walking a 250-message conversation forward and backward yields every item exactly once
in both orders; cursor inside a multi-tool message; pages spanning hot rows, cold
segments and a parent's inherited history; cross-owner 404 on every route; `DELETE` and
`POST items` are 405; attachment parts expose `file_id` and no bytes.

---

## Out of scope

`stream: true`, `store: false`, any HTTP delete, per-response `input_items`, S3 for the
cold archive, expiry of never-referenced files, weighted fairness, tool-returned files.

## Final report

Per task: files changed, schema changes, the tests added and what each proves, the
contract diff, and the exact gate commands with results (offline, Docker Compose, MinIO
and Redis integration). State anything not run and anything that deviates from this plan,
with the reason.
