# Files of any type

A user turn can carry any file. Images, PDFs and text are recognised by content; every
other file (a zip, a `.docx`, a PNG-named zip) is stored and described to the model,
never executed, unpacked or interpreted. The SDK never fetches a URL: a host that has a
URL downloads it itself and passes the bytes. Tool-returned files, audio and video are
out of scope.

## Public API

```python
from perennial_agent import Attachment, FileRef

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
| `max_context_images` | 8 | images sent as images, newest first; older ones by their note |
| `document_tokens_max` | 50 000 | cap for a PDF byte estimate |
| `handler_timeout_seconds` | 30 | attachment handler bound |
| `handler_max_attempts` | 3 | handler retry budget across runs |
| `note_max_chars` | 2 000 | stored handler note ceiling |
| `pending_grace_seconds` | 6 h | collect a crashed `pending` upload after this |

Environment: `ATTACHMENTS_ENABLED`, `ATTACHMENTS_DIRECTORY`, `ATTACHMENTS_MAX_*`,
`ATTACHMENTS_HANDLER_*`, `ATTACHMENTS_NOTE_MAX_CHARS`, `ATTACHMENTS_PENDING_GRACE_SECONDS`.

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

The backend is read from the **process environment** when `AgentSDK` is constructed. It
is absent from `SDKConfig`. A host that keeps files in its own storage passes it as
`AgentSDK(..., attachment_store=<BlobStore>)`; the SDK still seals every blob (see
[host runs](host-runs.md)).

- `PERENNIAL_ATTACHMENTS_BACKEND=local` (default) → `AttachmentConfig.directory`
- `PERENNIAL_ATTACHMENTS_BACKEND=s3` → requires `PERENNIAL_ATTACHMENTS_S3_BUCKET`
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

An upload is spooled, classified and hashed off the event loop, and its three database
steps are short. The blob is never written or read inside a transaction, and no database
worker slot is held during the transfer (a file may be 100 MiB and the store may be
remote):

1. insert a `pending` row (the owner quota is checked here, under a per-owner advisory
   lock);
2. write the content-addressed blob outside any transaction (writing it twice is
   harmless);
3. mark the row `ready` in a second short transaction.

Only a `ready` row is visible to `/v1/files`, to `FileRef` resolution, to rendering and
to the listed quota. The blob-key cleanup sequence (check for rows, then delete one
object) is the only thing that takes the per-key advisory lock; it runs in a short
transaction and never transfers bytes. Cleanup counts `pending` rows as references, so
it cannot remove a blob an in-flight upload is about to use, and a failed upload deletes
its row first and then removes the blob only when no row references it.

A `pending` row left behind by a crash is collected by the maintenance cycle once it is
older than `AttachmentConfig.pending_grace_seconds` (default 6 hours), which must exceed
the time a legal maximum-size upload can take. Its blob is removed only when no other
row (ready or pending) uses the key.

The filesystem store additionally serializes writers of one key with a thread lock,
because `os.replace` to one destination is not concurrent-safe on Windows. That lock
table is refcounted and empty again once the work drains, so a long-lived process does
not accumulate one entry per key ever written. Two processes can still write the same
content-addressed key at once; a replace that fails because another handle holds the
destination is accepted when the existing object already holds the same bytes. The same
holds for the archive writer.

## Data model

`files(id, owner_id, sha256, key, byte_size, media_type, filename, kind, purpose,
state, created_at)` is the owner-scoped registry; `state` is `pending` or `ready`.
`attachments(conversation_id, file_id, note,
note_attempts, created_at)` is the per-conversation link; `messages.attachments` is an
ordered list of file IDs.

Blob key: `sha256(owner_id)[:32] + "/v1-" + HMAC(name key, owner prefix | sha256(content))`.
The name key is derived from the active blob key, so the storage provider cannot test
whether a known file is stored. Identical bytes uploaded twice by one owner are one blob
and two file rows, so each upload keeps its own name. Bytes are never shared across
owners.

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

- Every blob the SDK stores (files, tool results, archive segments) is sealed at rest
  (`blobcrypt.py`, format `CAE1`): AES-256-GCM in 64 KiB chunks under a per-blob key
  derived from a master key, with the blob name and header authenticated, so a blob cannot
  be altered, truncated, reordered or moved to another name unnoticed, and a byte range
  can be read without decrypting the whole blob.
- Master keys come from the environment only: `PERENNIAL_BLOB_KEYS="id:base64url,..."`
  (32-byte keys; `Keyring.generate_key()` makes one) and optionally
  `PERENNIAL_BLOB_KEY_ACTIVE` (default: the first id). The active key seals new blobs;
  every listed key opens blobs sealed with it, so a key is rotated by adding a new id,
  making it active, and keeping the old one. Losing every key makes the blobs unreadable.
  Keep the keys out of the database and out of backups of the blob store.
- A database upgraded to revision 25 that already holds blobs records
  `blobs_sealed_at = NULL`, and the SDK refuses to start until
  `perennial-agent manage seal-blobs` has sealed them (file blobs also move to keyed
  names). Stop every SDK process first; the pass can be repeated. Nothing ever reads a
  plaintext blob at run time.
- `Files` (`perennial_agent.files`) is the same registry without an `AgentSDK`:
  `Files.open(store, config).as_owner(owner)` uploads (content-checked media type, an
  optional host `validator`), reads, streams byte ranges and lists files. `sdk.files` is
  the instance the SDK uses; it also serves the derivation worker as its `FileStore`.
- Back up the attachment directory (or bucket) with the database; restoring only SQL
  leaves references to missing blobs. `record_archive.export_record` / `import_record`
  export the conversation record with decrypted, digest-checked file bytes, for a host
  that seals its own backups.
- File IDs are owner-scoped and only resolve through a conversation link (or its
  lineage). Another owner's file is indistinguishable from a missing one.
- `GET /v1/files/{id}/content` serves `application/octet-stream` with
  `X-Content-Type-Options: nosniff` and `Content-Disposition: attachment`, so a browser
  never renders a stored type.
- Set `max_total_bytes_per_owner` in production: without it, an authenticated client can
  fill the storage budget until an operator removes files.
