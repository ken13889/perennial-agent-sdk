# Multimodal conversations: timelines, derivations and realtime calls

Status: design for schema revision 24. It is implemented in `perennial_agent.timeline`,
`perennial_agent.projection`, `perennial_agent.derivations` and `perennial_agent.realtime`.

## Why

An SDK conversation is an LLM transcript. It holds text with image, PDF and text-file
attachments, in the order the model saw them. A product conversation contains more than
that:

- voice notes,
- live speech-to-speech calls,
- screenshots shared during a call,
- files,
- work done by several models with different limits.

Each of those needs a readable text form for the models that cannot consume the original.
This layer keeps all of it in one chronological record. It does not change the LLM loop,
its tools, its approvals or its storage.

## Concepts

| Concept | What it is | Borrowed vocabulary |
| --- | --- | --- |
| **Timeline** | An append-only, owner-scoped record of one conversation. Its `kind` is `text` (text to text), `speech` (speech to speech, one call) or `multi` (several sources and models; can reference other timelines). | Matrix room |
| **Beat** | One entry: an actor, ordered **parts** and **relations**. `seq` is the canonical order. `occurred_at` is when it happened at the source, for example when an offline phone recorded it. | Matrix event, A2A message |
| **Part** | `text`, `audio`, `image`, `file` or `data`. A media part references either a ready SDK file of the owner (`file_id`) or bytes the host keeps itself (`uri`, such as `relay-artifact:<id>`, with its media type). Bytes never go into SQL. | A2A parts |
| **Relation** | `reply_to`, `references` (another timeline's beat), `session` (a child timeline) or `refers` (a record the SDK does not own, `ref="authorization:<id>"` or `"task:<id>"`). | Matrix `m.relates_to` |
| **Session** | A call is a child timeline of kind `speech`. If the call is **merged**, the parent gets exactly one `session` beat that points at the child. The child's beats are not copied into the parent. | Matrix threads |
| **Derivation** | Text made from a beat or a timeline, for models and people that cannot use the original: `transcript`, `description`, `extraction` (text of a PDF, text or Office file), `speech` (a spoken rendering of a beat; `data` names the audio file), `summary_short`, `summary_detailed`, `briefing`. Each records its producer, version and state. | |
| **Model card** | What a model accepts and how much: modalities, context tokens, maximum images, tools. Every model in a multi-source timeline can read the list. | A2A Agent Card |
| **Projection** | A view of a timeline for one reader, within that reader's limits. Readers are an LLM, a realtime model or the phone UI. | |

## Ordering and idempotency

- `seq` is allocated in SQL per timeline and never reused. It is the order every reader uses.
- A beat may carry a `client_ref`. Appending the same `client_ref` again returns the
  stored beat instead of a duplicate. A phone outbox can therefore retry safely.
- Every change bumps the timeline's `revision`: a new beat, or a derivation changing state
  or text. Beats and derivations carry the revision that last changed them.
  `changes(after=revision)` returns exactly what changed. This is the phone's delta sync.

## Beat states and retries (revision 25)

A beat may carry `meta`: the host's own small JSON object (at most 4,000 characters,
for example its source or display hints), stored as given at append and never changed.

A beat is `complete` unless the host appends it with `pending=True`: a request still being
handled, such as a question waiting for its answer or a voice note waiting for its
transcript. The host finishes it with `complete_beat` or `fail_beat(error)`. Both states
are final; nothing is edited or deleted. `error` is a short safe code
(`provider_unavailable`, optionally `code: message for people`), never provider text.

- The transcript of a **pending** voice beat becomes the beat's own spoken text part (the
  derivation keeps no copy: `data={"into_beat": true}`). An empty transcript fails the
  beat with `no_speech`; a transcript that finally fails fails it with
  `transcript_failed`. A complete voice beat keeps its transcript as a derivation.
- `retry(conversation, seq)` retries the failed **last** beat in place: it becomes
  `pending` again and its error is cleared (a revision bump, so `changes` sees it). A
  pending beat is returned unchanged, so the call is idempotent. The failure is not kept
  in the record: it is logged (`beat_retried`, with the error code) and counted
  (`perennial.timeline.beat_retries`), for observability.
- Callers keep using the conversation id. Reads (`beats`, `beat`, `by_client_ref`,
  `derivations`, `changes`, `window`, `search`, `transcript`, projections) follow the
  head's lineage; writes go to the head. Seq numbers never repeat along a lineage, and
  branches count revisions on the root, so a `changes` cursor works across a retry.
  `Changes.head` names the head: when it differs from the one a reader saw, re-read.
  `follow_head=False` reads a timeline on its own; `lineage` lists them. Retry branches
  written before revision 27 are still read through their head; retry creates none.

## Derivations are durable jobs

The derivation table is itself the queue. A row is `pending` until a worker leases it.
It then becomes `ready`, or `failed` after bounded retries with backoff. A lease that
expires makes the row claimable again. Producers are host-registered per kind:

- `transcript` for an audio part: any speech-to-text service. `OpenAITranscriber` speaks
  the OpenAI-compatible `/audio/transcriptions` API. A realtime model that already
  transcribed the audio records the transcript directly with itself as producer.
- `description` for an image part: any vision model (`ChatDescriber`).
- `summary_short` and `summary_detailed` for a closed session: `ChatSummarizer`.
  - The short summary is one or two sentences for the line under the call entry in the chat.
  - The detailed summary holds what the next conversation needs: decisions, facts, open
    tasks and the user's stated preferences.
- `briefing` for a whole timeline: a rolling summary. The new briefing is made from the
  previous one plus the beats after its `through_seq`. Its cost therefore does not grow
  with the history. While a refresh is pending, the previous text stays readable.

A session's transcript is not stored: `transcript(timeline_id)` renders it on demand from
the beats and their ready derivations, page by page, without a model.

A kind without a registered producer stays `pending`. Readers then see a placeholder, never
an invented text.

Workers and concurrency:

- `DerivationWorker.run_once` claims up to `limit` rows. On PostgreSQL the claim uses
  `FOR UPDATE SKIP LOCKED`, so concurrent workers take different rows.
- Every writer locks the timeline row before derivation rows. Claiming takes no timeline
  lock, so the two orders never cross.
- A producer may run twice for the same row when its lease expires. It must be safe to
  repeat. `complete` and `fail` are refused for a lease the worker no longer holds.
- Errors are recorded by exception class only. Provider messages can echo user content.
- `on_complete(claimed, produced)` observes each stored result after commit, for example
  to write a voice-note transcript back to the host's message. `on_failed(claimed, error,
  final)` observes each failed attempt; `final` means no retry is left. Observer errors
  are logged and never undo the stored state.

## Projections respect each model's limits

`project(timeline, card, budget_tokens)` walks from the newest beat backwards and renders
each beat for that card:

| Part | Card accepts it, within its limits | Otherwise |
| --- | --- | --- |
| text | text | text |
| image | the image itself (up to `max_images`, newest first) | its description, or a marked placeholder |
| audio | the audio (if `audio` is an input modality) | its transcript, or a marked placeholder |
| file | the document (if `document` is an input modality) | name, type and size |
| session | — | detailed summary for models, short summary for the phone, or "call in progress" |

Beats that no longer fit are replaced by the timeline's briefing. A model with a small
context, such as a speech model, therefore gets a summary of the past plus the recent beats
verbatim. A large LLM gets more beats verbatim. Every projection can include the model list.
`to_chat_messages` turns a projection into OpenAI-style chat messages. Media bytes are
loaded through a host callback, so the projection itself never reads blobs.

## Realtime calls

`RealtimeSession` is the transport-neutral interface for a streaming speech model:

- send audio, commit a turn, send an image, send text, return a tool result, request a
  response, cancel it;
- receive normalized events: audio, transcripts, tool calls, end of response, errors.

`OpenAIRealtimeSession` speaks the OpenAI Realtime event dialect. That covers the local
LFM3 model served by llama.cpp and remote OpenAI-compatible realtime services. Switching
between them is a change of URL, API key and model name. Event-name variants
(`response.audio.delta` / `response.output_audio.delta`) are accepted. Another dialect is a
new adapter behind the same interface. The WebSocket connection is injected; the default
uses the optional `websockets` package (`realtime` extra).

`RealtimeCall` binds a session to a speech timeline:

1. **Opening.** It creates the child timeline, adds the `session` beat to the parent when
   `merge=True`, and starts the session. The instructions include the model list and a
   briefing sized to the speech model's card.
2. **During the call.**
   - User and assistant turns become beats, with their transcripts.
   - A screenshot sent with `share_image` is stored, appended as a user image beat and
     given to the model immediately. Other models later read it within their own image limits.
   - Raw call audio is **not stored by default**. `retain_audio=True` (a host setting)
     keeps it as audio parts.
3. **Tools.**
   - The speech model has read-only tools: `search_history`, `read_history` and
     `list_models`.
   - Everything with an effect goes through `delegate_task`. A `Delegate` starts the work
     and answers at once, so the call never blocks. `ConversationDelegate` runs it as an
     ordinary SDK run on the multi-source LLM conversation. That run uses the same tools,
     `ToolHook.before` hooks and durable authorization as any other run.
   - When the run is deferred for approval (`tool.deferred`), the call is told that approval
     is waiting on the phone. The model then asks the user to accept or reject it there.
     The model never approves anything by voice.
   - When the run finishes, its answer is given back to the model, which tells the user.
4. **Closing.** The child timeline closes and both summaries are queued for the derivation
   worker. The transcript is rendered from the beats when a producer or reader needs it.

## Approvals: perennial-authorization

The SDK keeps no second approval system. Approvals stay where they already are:

- The run's `ToolHook.before` hook returns `defer`.
- With `perennial-authorization`, `PerennialBridge.hooks()` creates the review.
- The phone shows it from that service's review queue and submits the decision.
- `ResolutionWorker` calls `resolve_authorization`, and the scheduler resumes the run.

The delegate only observes the run's durable events. A realtime call therefore needs no
change to the authorization service, and an approval outlives the call that asked for it.

## Observability: perennial-observer

Timelines add no new event transport. The run events of delegated work stay in the SDK
event feed, which the observer already consumes. Timeline changes are readable by revision
cursor. Derivation rows record producer, version, attempts and the last error code.

## Storage (revision 24)

- `timelines`: id, owner, kind, optional linked SDK conversation, optional parent timeline
  and parent beat, state, settings, revision counters, timestamps.
- `timeline_beats`: (timeline, seq), kind, actor, parts, relations, `client_ref` (unique per
  timeline), optional LLM message link, `occurred_at`, revision.
- `timeline_derivations`: (timeline, seq, part, kind), state, producer, version, text, data,
  `through_seq`, lease and retry columns, revision.

What a row holds, and what it does not:

- A beat's text is stored once, in the `text` column. The `parts` JSON keeps only the part
  descriptors (type, file id or URI, media type, name, size, duration), so it stays small
  however long the text is. Text is capped at 200,000 characters per beat and a data
  part at 20,000 characters of JSON.
- Media bytes stay in the files table and blob store, or in the host's storage behind a URI.
- A session's transcript is never copied. It is rendered from the child timeline's beats.
- A session is one beat in its parent. The child's beats are not duplicated.
- The briefing is one row per timeline (`seq = 0`), replaced in place by each refresh.

Indexes serve each read path:

| Read | Index |
| --- | --- |
| An owner's timelines, newest first | `(owner_id, created_at, id)` |
| A timeline's sessions | `(parent_id)` |
| Beats by position | primary key `(timeline_id, seq)` |
| Idempotent append | unique `(timeline_id, client_ref)` |
| Delta sync | `(timeline_id, revision)` on beats and derivations |
| Claimable derivations | `(state, retry_at, lease_until)` on derivations |

Upgrading revision 23 only creates these tables. Existing conversations, waiting tool calls,
authorizations and transcripts are untouched.

## Reading: pagination and delta sync

Every list is bounded and keyset-paginated. No call reads a whole timeline at once.

| Call | Pages with | Bound |
| --- | --- | --- |
| `list_timelines(limit, kind, parent_id, before)` | `TimelinePage.next_before` | 1–500 per page |
| `beats(after_seq / before_seq, limit)` | the last or first `seq` returned | 1–500 per page |
| `derivations(seq, kinds, after_seq, limit)` | the last `seq` returned; a page never splits one beat | 1–1000 per page |
| `changes(after, limit)` | `Changes.revision`, with `more` | 1–1000 changed beats and derivations |
| `transcript(max_chars, page)` | internal paging; keeps the newest text | `max_chars` |
| `search(query, limit)` | — | 1–50 hits |
| `window(before_seq, limit)` and `project(...)` | newest first; `project` stops at the reader's budget | 1–500 beats; the model card's budget |

A phone keeps the last `Changes.revision` and asks only for what changed after it. A model
reads through `project`, which stops at its budget and puts the briefing in place of the
older beats.

## Adoption example: Relay

Relay keeps its own messages and encrypted artifact storage and mirrors them into a
timeline per conversation:

- Media parts are `relay-artifact:<id>` URIs, read through a Relay `FileStore`.
- Each call is a merged `speech` session. Call audio is kept only when the host enables it.
- Voice-note transcripts, image descriptions, call summaries and the briefing are
  derivations. `on_complete` writes a transcript back to the Relay message.
- The speech model's context is a projection for its model card, with the briefing for
  the older history.

## What is deliberately out of scope

- Audio/video transport between the phone and the server (WebRTC, WebSocket) stays in the
  application. The SDK sees PCM frames and images.
- Text-to-speech of written answers is a host producer when needed. It is not required for
  calls, because the speech model speaks directly.
- History search over timelines is a bounded text match on beats and derivations. It needs
  no Qdrant. Indexed semantic search stays the LLM conversation's optional feature.
