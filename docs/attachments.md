# Image and file input

A user turn can carry images, text documents and PDF documents. The model sees them
while that turn is in the active context. Tool-returned images, model-generated images,
audio, video, and remote URL fetching are out of scope.

## Public API

```python
from continuum_agent import Attachment

await agent.as_owner(owner_id).run(
    conversation_id,
    "What is wrong with this screenshot?",
    attachments=[Attachment(data=png_bytes, media_type="image/png", name="shot.png")],
)
```

`Attachment(data: bytes, media_type: str, name: str | None = None)` is frozen.
`run()` and `enqueue()` accept `attachments: Sequence[Attachment] = ()`.

**The SDK never fetches a URL.** A host that has a URL downloads it itself and passes
the bytes. This is the server-side request-forgery boundary.

## Enabling and limits

Attachments are disabled by default (`SDKConfig.attachments.enabled = False`); passing
one while disabled raises `ConfigurationError`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `directory` | `./attachments` | blob root |
| `max_bytes_per_file` | 20 MiB | per file |
| `max_files_per_message` | 8 | per user turn |
| `max_bytes_per_message` | 40 MiB | total per user turn |
| `max_text_chars` | 200 000 | decoded text ceiling |
| `image_tokens` | 1 600 | token estimate per image sent |
| `document_tokens_max` | 50 000 | cap for a PDF's byte-based estimate |
| `cache_max_bytes` | 64 MiB | loaded-blob cache |

Environment: `ATTACHMENTS_ENABLED`, `ATTACHMENTS_DIRECTORY`, `ATTACHMENTS_MAX_*`.

## Accepted kinds

The declared media type is confirmed by content:

- `image`: `image/png`, `image/jpeg`, `image/gif`, `image/webp`; the leading bytes must
  match the format signature.
- `text`: `text/*`, `application/json`, `application/xml`, `application/yaml`; valid
  UTF-8 within `max_text_chars`.
- `document`: `application/pdf`; bytes must start with `%PDF-`.

Anything else is `ValueError` naming the media type only. `name` is display metadata:
path components and control characters are removed and it is capped at 200 characters.
It is never used to build a storage path.

## What the model receives

Each endpoint declares `EndpointConfig.input_modalities` (default `{"text"}`). Allowed
values are `"text"`, `"image"`, `"document"`. Enable `"image"` for a vision model and
`"document"` only for an endpoint that accepts PDF file parts.

A message with attachments is sent with list-valued `content`:

1. the text part first;
2. `image` → `{"type": "image_url", "image_url": {"url": "data:<type>;base64,..."}}`
   only when the endpoint has `"image"`;
3. `text` → an inlined text part, labelled with the attachment's name and ID (every
   endpoint accepts text);
4. `document` → a `file` part only when the endpoint has `"document"`.

An attachment the selected endpoint cannot accept becomes a text placeholder, never an
error and never dropped:

```
[attachment att_…: image/png "screenshot.png", 120 KB — not viewable by this model]
```

Failover re-renders per endpoint, so a fallback without vision degrades to placeholders
instead of failing the run. A message without attachments is sent exactly as before,
with string content.

PDF `file` parts follow the OpenAI-compatible shape. They were verified on
2026-11-12 against an OpenAI-compatible `chat/completions` endpoint: the provider
accepted the part and billed its content as prompt tokens. Content extraction is the
provider's job, so a structurally unusual PDF can still come back with "could not read
the file". It remains off by default per endpoint; enable `"document"` only after a
successful test with a real document from your provider. Image parts were verified the
same day: the endpoint accepted the `image_url` data URL and described the image.

## Storage

Blobs go to a `BlobStore`, not the database. `FilesystemArchiveStore` is the bundled
implementation and the attachment store is a separate instance rooted at
`AttachmentConfig.directory`, injectable through `AgentSDK(attachment_store=...)`.

Schema (current `SCHEMA_VERSION`):

- `attachments(conversation_id, id, kind, media_type, name, byte_size, sha256, key,
  created_at)`, primary key `(conversation_id, id)`. The ID is `att_` plus the first 24
  hex characters of the content SHA-256, so the same file twice in one conversation is
  one row and one blob.
- `messages.attachments` is an ordered JSON list of attachment IDs.

Blob key: `sha256(conversation_id + ":" + archive_namespace)[:32]/<sha256>`. It is
derived only from stored values, never from caller input.

Write order: validate → put blob → read back and compare the SHA-256 → insert attachment
rows and the user message in one transaction inside `start_run`. A crash after the blob
write leaves an unreferenced blob at a deterministic key that the retry overwrites. The
run's `input_hash` covers the text and ordered attachment digests, so the same
`request_id` with different attachments is rejected like different text.

Deletion removes attachment rows with the conversation and queues their keys in the
deletion-intent table with `store="attachments"`; `archive_gc` handles both namespaces.
A fork copies attachment rows and points at the same blob key; a blob is deleted only
when no attachment row in any conversation references that key. Cold message segments
carry the `attachments` ID list; attachment rows and blobs stay where they are when
messages go cold.

## Token accounting

Base64 image data never reaches a token counter. The SDK counts a **counting view** in
which image and document parts are text placeholders, then adds `image_tokens` per image
actually sent and `min(ceil(byte_size / 4), document_tokens_max)` per document. These
are estimates; overflow recovery corrects them from real rejections.

The hook snapshot (`GenerationRequest.messages`) is the counting view, and
`GenerationRequest.attachments` carries only `{id, kind, media_type, byte_size}`.
Nothing logs names, bytes or base64. Telemetry records attachment counts and bytes, not
per-file attributes.

## Context, history and recovery

Compaction is unchanged: once a turn is before the summary boundary its attachments stop
costing tokens. A summary request renders the prefix through the same path, so an image
in the prefix is included only when the summary endpoint declares `"image"`.

`transcript_text` (which backs `read_history`, the search index and chunking) appends one
placeholder line per attachment. Bytes and base64 never enter chunks, Qdrant or the
transcript text. The model cannot re-open an old image through `read_history`; the
placeholder records that it existed, its name and its type.

A missing or corrupt blob raises `AttachmentUnavailable`; the run pauses with reason
`attachment_unavailable` rather than silently sending the turn without its file.

## Security and backups

- Blobs are not encrypted at rest by the SDK. Protect the attachment directory with the
  same controls as the database and archive.
- Backups must include the attachment directory; restoring only SQL leaves references
  pointing at missing blobs and those runs pause as `attachment_unavailable`.
- Attachment IDs are conversation-scoped: an ID from another conversation never
  resolves.
- The Responses endpoint accepts only base64 `data:` URLs and refuses `http:`, `https:`,
  `file:` and `file_id` references with a 400 that says the server does not fetch URLs.
  Its `ResponsesConfig.max_body_bytes` (default 1 000 000) applies before attachment
  limits, and base64 is about 4/3 the file size, so raise it above
  `AttachmentConfig.max_bytes_per_file * 4 / 3` when accepting large images. The service
  logs `responses_body_limit_too_small` when the two are inconsistent.
- A blob-store failure during an inbound Responses request discards the response row
  and returns 503 `attachment_storage_unavailable`; it does not leave a half-created
  response behind.
