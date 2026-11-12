# Files of any type

A user turn can carry any file. Images, PDFs and text are recognised by content; every
other file (a zip, a `.docx`, a PNG-named zip) is stored and described to the model,
never executed, unpacked or interpreted. The SDK never fetches a URL: a host that has a
URL downloads it itself and passes the bytes. Tool-returned files, audio and video are
out of scope.

## Public API

```python
from continuum_agent import Attachment, FileRef

owner = agent.as_owner(owner_id)

# Upload once, reference many times.
file = await owner.upload_file(b"...", filename="shot.png", media_type="image/png")
await owner.run(cid, "What is wrong here?", attachments=[FileRef(file["id"])])

# Or upload inline for this turn.
await owner.run(cid, "look", attachments=[Attachment(png_bytes, "image/png", "shot.png")])
```

`OwnerScope` also exposes `get_file(id)`, `list_files(limit, after, order)` and
`read_file(id)`. Every read is owner-scoped: a missing file and another owner's file are
the same `ValueError("Unknown file")`. `run()` and `enqueue()` accept a sequence of
`Attachment` and `FileRef`; a `FileRef` to an unknown or foreign file is refused before
anything is written.

`/v1/files` exposes the same registry over HTTP (upload, retrieve, list, content).

## Limits

| Setting | Default | Meaning |
| --- | --- | --- |
| `enabled` | `true` | file support |
| `directory` | `./attachments` | local blob root |
| `max_bytes_per_file` | 100 MiB | per file |
| `max_files_per_message` | 8 | per user turn |
| `max_bytes_per_message` | 100 MiB | total per user turn |
| `max_total_bytes_per_owner` | `None` | optional summed quota per owner |
| `max_text_chars` | 200 000 | decoded text ceiling |
| `image_tokens` | 1 600 | token estimate per image sent |
| `document_tokens_max` | 50 000 | cap for a PDF byte estimate |
| `handler_timeout_seconds` | 30 | attachment handler bound |
| `handler_max_attempts` | 3 | handler retry budget across runs |
| `note_max_chars` | 2 000 | stored handler note ceiling |

Environment: `ATTACHMENTS_ENABLED`, `ATTACHMENTS_DIRECTORY`, `ATTACHMENTS_MAX_*`,
`ATTACHMENTS_HANDLER_*`, `ATTACHMENTS_NOTE_MAX_CHARS`.

## Classification and rendering

Content is classified, never rejected by type:

- `image`: declared PNG/JPEG/GIF/WebP **and** the signature matches;
- `document`: declared `application/pdf` **and** starts with `%PDF-`;
- `text`: declared `text/*`/JSON/XML/YAML, valid UTF-8, within `max_text_chars`;
- everything else, including a mismatched declared type: `other`.

The model sees, per attachment in order:

1. `text` → an inlined text part;
2. `image` / `document` and the selected endpoint declares the modality → a native part;
3. otherwise → the link's handler note when present, else:

```
[file file_… "name.bin" (application/zip, 1234) was uploaded and is stored.
 It cannot be read in this conversation: no tool is available to open this file type.]
```

Failover re-renders per endpoint. The same notice is used in the counting view, hook
snapshot, `transcript_text` and summaries; bytes and base64 never enter any of them.

## Attachment handler

```python
async def handler(context: AttachmentContext) -> str | None:
    path = await materialise(context.stream(), context.filename)   # host-specific
    return f"The file is available at {path}."

AgentSDK(config, attachment_handler=handler)
```

`AttachmentContext` carries `file_id`, `filename`, `media_type`, `kind`, `byte_size`,
`sha256`, `owner_id`, `conversation_id`, `run_id`, `identity`, plus `read()` and
`stream()` for the bytes. The handler runs at the start of driving a run, for each linked
file that is not natively viewable and whose note is still missing. A non-empty result is
truncated to `note_max_chars` and stored on the link.

A handler exception or timeout never fails the run: the default notice is used,
`attachment.handler_failed` is emitted (type only), the attempt count increases, and it is
retried at the start of the next run while `note_attempts < handler_max_attempts`. A
handler that returns `None` is answering "no note"; that is recorded and never retried.
`attachment.handled` reports the file ID and note length, never the text. A branch reads
its parent's notes instead of re-running the handler.

Bytes are read only for files the selected endpoint will actually render from bytes (an
inline text file, or an image/document whose modality it declares). Every other file is
represented by metadata and its note, so a large unviewable file is never loaded for a
generation and a missing blob for one does not pause the run.

## Storage backend (deployment-selected)

The backend is read from the **process environment** when `AgentSDK` is constructed.
There is no constructor argument and it is deliberately absent from `SDKConfig`, so
embedding code cannot choose it.

- `CONTINUUM_ATTACHMENTS_BACKEND=local` (default) → `AttachmentConfig.directory`
- `CONTINUUM_ATTACHMENTS_BACKEND=s3` → requires `CONTINUUM_ATTACHMENTS_S3_BUCKET`
  (and optional `..._S3_PREFIX`, `..._S3_REGION`, `..._S3_ENDPOINT_URL`). Credentials
  come from the standard AWS chain. Install the `s3` extra (`boto3`).
- An unknown value, or `s3` without a bucket/`boto3`, raises `ConfigurationError` at
  construction. There is no fallback to local.

`blobstores.py` holds `FilesystemBlobStore` and `S3BlobStore`. Large uploads are spooled
to a temporary file while hashing and stored from that path; the full content is never
required in memory. Local storage writes a unique temporary file, fsyncs and atomically
replaces it (writers of one key are serialized, because `os.replace` to one destination
is not safe concurrently on Windows). S3 sends `ChecksumAlgorithm=SHA256`, which is
valid for both a single PUT and a multipart upload; a precomputed whole-object
`ChecksumSHA256` is rejected by `CreateMultipartUpload` above the threshold. The selected
backend is logged once at startup (`attachment_backend`, no credentials).

An upload is spooled, classified and hashed off the event loop. The write-blob-then-
insert-row sequence and the check-rows-then-delete-blob sequence each run inside one
database transaction that first takes a PostgreSQL transaction-scoped advisory lock on
the blob key (`Store.blob_guard`). The lock is held by the database, so it serializes
those sequences **across server processes**, not only inside one. SQLite is
single-process and serializes writes itself.

That matters because blob deletion is not an operator-only path: a refused or replayed
request deletes the rows and then the blob it created, and conversation deletion collects
unreferenced blobs. All three take the same guard, so a concurrent upload of the same
bytes cannot insert a row whose blob was just removed.

The filesystem store additionally serializes writers of one key with a thread lock,
because `os.replace` to one destination is not concurrent-safe on Windows. That lock
table is refcounted and empty again once the work drains, so a long-lived process does
not accumulate one entry per key ever written. The same holds for the archive writer.

The owner quota is checked before the blob is written and enforced again under a
per-owner database lock when the row is inserted, so concurrent uploads cannot both
take the last slot.

## Data model

`files(id, owner_id, sha256, key, byte_size, media_type, filename, kind, purpose,
created_at)` is the owner-scoped registry. `attachments(conversation_id, file_id, note,
note_attempts, created_at)` is the per-conversation link; `messages.attachments` is an
ordered list of file IDs.

Blob key: `sha256(owner_id)[:32] + "/" + sha256(content)`. Identical bytes uploaded twice
by one owner are one blob and two file rows, so each upload keeps its own name. Bytes are
never shared across owners.

`start_run`'s `input_hash` covers the ordered content digests, not the file IDs, so a
replay with re-uploaded identical bytes is the same request. When `start_run` returns an
existing run, the file rows this call created inline are deleted.

Deleting a conversation removes its links, then file rows no link in any conversation
references, then blobs no file row references. A file never linked to a conversation is
not touched by conversation deletion; conversation deletion remains an operator action.

## Token accounting

Base64 never reaches a token counter. The SDK counts a counting view where image and
document parts are placeholders, then adds `image_tokens` per image and a bounded
byte-based estimate per document. The hook snapshot is the counting view;
`GenerationRequest.attachments` carries only metadata.

A missing or corrupt blob pauses the run with reason `attachment_unavailable` rather than
silently sending the turn without its file.

## Security and backups

- Blobs are not encrypted by the SDK. Back up the attachment directory (or bucket) with
  the database; restoring only SQL leaves references to missing blobs.
- File IDs are owner-scoped and only resolve through a conversation link (or its
  lineage). Another owner's file is indistinguishable from a missing one.
- `GET /v1/files/{id}/content` serves `application/octet-stream` with
  `X-Content-Type-Options: nosniff` and `Content-Disposition: attachment`, so a browser
  never renders a stored type.
- Set `max_total_bytes_per_owner` in production: without it, an authenticated client can
  fill the storage budget until an operator removes files.
