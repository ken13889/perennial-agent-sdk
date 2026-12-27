# Changelog

## 0.2.0 - tool suggestions

Everything listed as unreleased below is part of 0.2.0; 0.1.1 has a different API.

- **Tool suggestions** (`SuggestionConfig`, off by default): the built-in
  `suggest_tool_or_skill` tool records a tool or skill the agent needs and does not have, with
  the JSON Schema of a call, what the call does in words or code and, for a skill, the group or
  path it belongs to. Turn it on per agent with `AgentSDK(suggestions=...)`. Host API:
  `list_tool_suggestions`, `read_tool_suggestion`; event `tool.suggested`. The tool name is
  reserved. Agents without it keep their profile fingerprint. See
  [tool suggestions](docs/suggestions.md).
- Schema revision 36 adds `tool_suggestions`; existing rows are unchanged.

## Unreleased - tools that change while the agent runs

- `AgentSDK(tool_provider=...)`: an async callable asked at every step of a run for the tools
  one conversation has now, besides the registered ones. Added tools are in the next model
  request and withdrawn ones are refused, with no restart, new profile or schema change. See
  "Tools that change while the agent runs" in docs/tools.md.
- The Claude Code backend reseeds the conversation when its tools changed between a call and
  its result.

## Unreleased - tool registry, tool hooks, notebook memory

- Every tool the model can call is a `ToolDefinition` in one registry, with a family
  (`internal`, `jobs`, `executor`) and a kind; the run loop no longer compares tool names.
  The model-facing schemas, system prompts and profile fingerprint are unchanged by this.
- **Breaking:** `ToolHooks` is removed. Tool hooks are `ToolHook` objects passed as
  `AgentSDK(tool_hooks=[...])`, with the phases `before`, `after`, `on_error` and `boundary`
  and a `ToolMatch` selecting tools by name, kind, family or tag. They run for every tool,
  built-in tools included. Several `before` hooks combine: the first deny wins, any defer
  waits, a failure blocks. A defer on a tool that is not an application executor becomes a
  denial (`defer_unsupported`). `authorize_completion` and `hook_metadata` are now
  `AgentSDK` arguments. The stored authorization `metadata` holds one entry per asked hook
  under `hooks`. `tool.hook_failed` events carry `hook_id`.
- `boundary` hooks return `Notice` objects; the SDK shows each notice once per conversation
  and key as a runtime message and emits `hook.notices_delivered`.
- Schema revision 34 adds `hook_notices`; existing rows are unchanged.
- `ToolSpec` takes `kind`, `display=ToolDisplay(card, label)` and `tags`; every tool has a
  card kind. `ToolResult(card={...})` carries a small object a UI renders by kind (never
  shown to the model). `tool.requested` carries `family`, `kind`, `card`; `tool.completed`
  and `tool.failed` carry the reply's `card`; the `steps` data part carries `kind` and
  `card`. A card is kept with the foreground reply like `refers`: results recovered from the
  job record, submitted through `submit_tool_result` or delivered from a detached job carry
  none. `kind` joins the profile fingerprint of application tools, so existing deployments
  with registered tools start a new profile revision.
- `SystemScope.reconfigure_partitions()` and `Perennial.move_all(source, target)` move the
  idle conversations of an old agent profile to a new one after its tools changed; busy
  conversations stay and are reported. The profile fingerprint stays strict on purpose.
- **Notebook** (`NotebookConfig`, off by default): a built-in `memory` tool for notes kept
  across the conversations of a project, with code citations (`[[file:]]`, `[[symbol:]]`,
  `[[text:]]`) fingerprinted by a host `CitationResolver` (`LocalCitationResolver`,
  `ScriptCitationResolver`). Two built-in hooks tell the model the note titles and when
  cited code changed. Host API: `list_notes`, `read_note`, `delete_note`; event
  `notebook.changed`. Schema revision 35 adds four `notebook_*` tables; existing rows are
  unchanged. See [the notebook](docs/notebook.md).
- `S3BlobStore` stores each object's SHA-256 in its metadata and verifies it on read, so
  multipart objects read back correctly on servers such as Garage that report their checksum
  differently from S3. The S3 integration tests now run against Garage instead of MinIO.
- `task_tool(name, description, arguments, adapter=...)` builds the `ToolSpec` of a tool that
  hands work to another agent or service: kind `task`, card `task`, tag `delegation`.

## Unreleased - durable recovery for runs and nested agent tools

- `SDKConfig.execution_scheduling` selects standalone SDK scheduling or host-managed
  execution. Host mode keeps maintenance and discovery but never starts, reattaches,
  restarts or wakes work implicitly; `resume_unfinished()` and bulk usage-hold clearing
  are rejected there. See docs/durable-recovery.md.
- `SystemScope.list_recovery_work()` and `execute_recovery_work()` expose exact, paged
  recovery work for runs, wake revisions and tool jobs; owner `resume()` accepts
  `expected_run_id` so an orchestrator never starts a newer turn.
- Async tool jobs persist a dispatch journal: `launch_number`, `dispatch_intent_at`,
  `recovery_due_at`, `recovery_policy`, `max_launches` and `observation_policy`.
  `ToolSpec` and `AsyncToolConfig` declare `manual`, `deduplicated_launch` and
  `restart_if_stopped` policies, active or passive observation, and bounded recovery
  backoff. Recoverable adapters implement `recover(ToolAttemptRef)` returning `Attached`,
  `Finished`, `Unavailable`, `ConfirmedAbsent`, `ConfirmedStopped` or `UnknownOutcome`.
- Blocking adapter-backed calls park a resumed parent without spinning and wake it when
  the job settles; background and detached delivery keep their existing behavior.
- Reference durable child-agent host store and adapter in
  `examples/orchestration/child_agent_host.py`, with a runnable
  `examples/orchestration/j_child_agent_adapter.py` nested main -> review -> tests demo.
- The durable recovery types (`RunWork`, `WakeWork`, `ToolWork`, `RecoveryReceipt`,
  `RecoveryWorkPage`, `RecoveryDecision`, the `RecoveryProbe` variants,
  `RecoverableExecutionAdapter` and `ToolAttemptRef`) are exported from the package root.
- Schema revision 33 adds the dispatch journal fields and conservative backfill for
  previously started jobs; existing results, waiting calls, authorizations and transcript
  anchors are preserved.

## Unreleased - administration page, HTTP API and Docker access

- `python -m perennial_agent.manage serve` and `AdminApp` serve one page and HTTP API for
  vendors, keys, models, usage and costs, prices, budgets, notifications and the Claude
  accounts. `allowed_hosts` opens it beyond this machine; Compose gained an `admin` service
  and the image a `PERENNIAL_EXTRAS` build argument.
- Removed, replaced by the above: `claude-code serve`, `perennial_agent.claude_http`
  (`ClaudeAccountsApp`) and the `<claude-accounts>` component.
  `serve --accounts-only` shows the Claude accounts without a database. Acknowledging a
  notification is now `POST /api/notifications/{accounts|budgets}/{id}/ack`, and the
  `after` cursor is `<accounts id>.<budgets id>`.
- `SecretKeeper` names what a custom secret store implements.

## Unreleased - model vendors, sealed API keys and the platform object

- `Perennial` owns the model vendors of an application and builds agents on them
  (docs/vendors.md). API keys are stored with envelope encryption under a master key
  file (`PERENNIAL_SECRETS_KEY_FILE`, `manage secrets-key`), several keys per vendor
  rotate on rate limits, and models are listed from `/models` or added by hand.
- `AgentSDK(vendor_keys=...)` accepts a key source per endpoint.
- Schema revision 29 adds the vendor tables.

## Unreleased - token usage totals by project

- Every model call adds its non-overlapping token counts to running totals by 15-minute
  bucket, project, vendor, key, model, service tier and prompt size band
  (`platform.usage.totals`). `run`, `enqueue` and `answer` take a `project` dot path.
- Cache writes are now recorded (`UsageRecord.cache_write_tokens`), including from the
  Responses API and the Claude Code backend, whose usage also carries
  `cache_creation_input_tokens`. `UsageRecord` gained `vendor`, `key`, `service_tier` and
  `token_types`; the event data also names the `project`.
- Schema revision 30: `project` on runs and queued requests, and the totals table.

## Unreleased - price rules and costs

- `platform.prices` holds price rules per vendor, model and token type, with validity
  dates, service tiers, prompt sizes and recurring windows; `platform.usage.costs` applies
  them to the usage totals when asked.
- Schema revision 31 adds the rules table. `tzdata` is a dependency on Windows.

## Unreleased - budget alerts

- `platform.budgets` watches the estimated cost of a project subtree, vendor or key per
  day, week or month and alerts at 50, 80 and 100% through `Perennial(on_notification=,
  webhook_url=)`. Schema revision 32 adds the budget tables.

## Unreleased - Claude Code backend: job deliveries tested, folders kept out of git

- Tests and a live scenario (`scripts/claude_code_live.py`, scenario 5) for background
  jobs that finish later: during another tool call the notice reaches the open CLI
  process with that call's result; in an idle conversation the wake run resumes Claude's
  session. `--only` runs chosen live scenarios.
- The backend creates `config_dir` and `data_dir` with a `.gitignore` that ignores
  everything, so sign-in, sessions and replies cannot be committed to a project.

## Unreleased - Claude Code backend: parallel tool calls, images, own sign-in

- Parallel tool calls: a Claude reply is returned with all its calls while its CLI
  process stays open, each call waiting in its MCP handler; the next request delivers
  Perennial's results and reads the next reply from the same process (`mode:
  "continued"`). Perennial runs the calls as usual: parallel-safe batches, background
  handoff after `foreground_yield_after_seconds`. Results later than
  `ClaudeCodeSettings.hold_seconds` (default 300) seed a new session. Deferral is gone.
- Images and PDFs: `input_modalities` may include `image` and `document`; attachments
  reach Claude as `image` and `document` blocks in a streamed prompt, also in a seeded
  record and (images) in tool results.
- Own sign-in: every auth mode runs the CLI with `ClaudeCodeSettings.config_dir`
  (default `~/.perennial/claude-code`, one per user), never `~/.claude`. Sign in once
  with `python -m perennial_agent.manage claude-code login`; `--data-dir` on the
  sign-in commands is replaced by `--config-dir`.
- Session records are version 2 (the calls of the last reply); version 1 records are
  ignored and the next request seeds.
- `.gitattributes` keeps text files LF in every checkout, so the vendored prompt
  matches its manifest on Windows. mypy reports no errors.

## Unreleased - Claude Code backend

- `EndpointConfig(api_style="claude_code", claude_code=ClaudeCodeSettings(...))` runs the
  Claude Code CLI (bundled with the new `claude-code` extra) signed in with the
  developer's own subscription, for personal use. Tool calls are deferred to Perennial
  and resumed with its result; a Claude session is reused while requests extend it and
  seeded from the rendered context otherwise. Only the request's tools are visible:
  built-ins, settings MCP servers and claude.ai connectors are off, and a mismatch fails
  the generation. Perennial's compaction is the only one: Claude's auto-compaction is
  off for the CLI processes the backend starts (passed inline, no settings file is
  written). See [the Claude Code backend](docs/claude-code.md).
- When every endpoint is a Claude Code endpoint and no `token_counter` is given, the SDK
  counts with `CalibratedTokenCounter`: the byte estimate scaled by the prompt sizes
  Claude reports (kept in `data_dir/calibration.json`), so compaction triggers near the
  real window instead of at a third of it.
- `python -m perennial_agent.manage claude-code login|setup-token|status`.
- `build_chat_model` returns an `OwnedChatModel` (a `ChatModel` with `close()`), and
  `probe-model` uses it, so it probes any configured style.
- `perennial_agent.types.current_generation`: the generation lifecycle publishes the
  conversation, run and kind of each model call; stateless adapters ignore it.
- No schema change.

## Unreleased - renamed perennial-agent-sdk

- The distribution is `perennial-agent-sdk`, the package `perennial_agent` (and
  `python -m perennial_agent.manage`); settings use the `PERENNIAL_` prefix (for example
  `PERENNIAL_BLOB_KEYS`) and the reserved step argument is `perennial_step_reason`.
- Stored data is unchanged: the blob sealing labels, the history index identity and the
  archive format keep their original names, so existing files and archives read as before.
  Rename the settings and keep their values.

## Unreleased - one job tool, short job codes (schema revision 28)

- The four job tools are one: `background_jobs` with `action` `list`, `status`, `wait` or
  `cancel`. `status`, `wait` and `cancel` take up to 10 `ids`; `wait` has one
  `timeout_seconds` budget for all of them; `view="logs"` reads one job's log tail.
  Replies are `{"jobs": [...]}`; an unknown id is an error entry, not a failed call.
  With `allow_model_cancel=False`, `cancel` leaves the schema. See [api](docs/api.md#the-job-tool-only-when-enabled).
- Job codes: the model sees `aaa`, `aab`, ... `zzz`, `aaaa` instead of UUIDs, unique per
  conversation and never reused; a fork continues its source's sequence and resolves
  codes through its ancestors. Envelopes, deliveries and notices carry the code as
  `job_id`; host APIs keep the UUID as `job_id` and add `code`.
- `Store.job_by_code(conversation_id, code)`; `Store.historical_job` takes `code=` (model
  view) or `job_id=` (host view).
- Schema 28: `async_jobs.code` and the unique index `ux_async_job_code`
  (`conversation_id`, `code`). The upgrade numbers existing jobs per conversation in
  creation order and adds the code to their journal anchors.
- The tool names changed, so the profile fingerprint changes: move existing
  conversations with `reconfigure_partition`.

## Unreleased - host conversations on the run engine

See [host runs](docs/host-runs.md). No schema revision.

- `answer(conversation_id, position, request_id=None)` runs the agent on a user beat the
  host wrote; `create_conversation()` adopts the host's `conv-<id>` timeline created for
  that conversation by the same owner.
- Host beats in the run's view: text with ready transcripts, descriptions and extracted
  text, a call as its summary, images as attachments (`AttachmentConfig.max_context_images`,
  default 8, newest first); a failed host beat is hidden. A beat the host posts during a
  tool round is shown to the model after the round's results.
- `context_provider(TurnContext) -> str | None`: per-request host state after the system
  prompt, never stored (`AgentConfig.turn_context_timeout_seconds`,
  `turn_context_max_chars`).
- `ToolResult.refers`: up to 16 `kind:id` host records, carried by the answer beat as
  `refers` relations.
- `attachment_store=` constructor argument (a `BlobStore`, still sealed).
- `MemoryConfig.enabled` (`MEMORY_ENABLED`): off means no index, no embedding workers, no
  history tools.
- Fix: the system prompt names only the offered `AsyncToolConfig.model_modes`. The prompt
  text changes the profile fingerprint; move existing conversations with
  `reconfigure_partition`.

## Unreleased - detached calls and retry in place (schema revision 27)

- Background work is on by default, for any agent: `AsyncToolConfig.enabled` defaults to
  `true` (`ASYNC_TOOLS_ENABLED`), `ToolSpec.background_supported` to `True`, and a
  `SkillSpec` with a handler or adapter supports it unless it says otherwise
  (`background_supported=False` keeps a tool in the foreground). A call that outlives
  `foreground_yield_after_seconds` is handed off as a **detached** job
  (`AsyncToolConfig.handoff_mode`, `ASYNC_HANDOFF_MODE`, default `detached`; `background`
  keeps the run waiting); the envelope tells the agent it may answer or call
  `wait_for_background_job`. Sync handlers run in a worker thread.
- The model is offered `AsyncToolConfig.model_modes` (`ASYNC_MODEL_MODES`), by default
  `foreground` and `detached`; `background` is offered only on request, because models
  read it as "do not wait". A mode that is not offered is refused before any effect.
- A fork asking about a job of the conversation it was forked from is told where the
  result goes (delivered there only, or here too with `follow`), not that the job does
  not exist.
- `execution_mode="detached"`: the call answers with a job envelope at once and the run
  may complete without it. A finished detached job is delivered at the next boundary of a
  running turn, or starts a **wake run** when the conversation is idle (an SDK notice as
  input, `request_id` `wake-<digest>`, event `background_wakeup`). Detached work is never
  cancelled by a failed or cancelled run: a failed run is resumed later and receives the
  results then. `background` is unchanged (the run waits for the job).
- `ToolSpec` / `SkillSpec(fork_delivery="origin" | "follow")`, default
  `AsyncToolConfig.fork_delivery` (`ASYNC_FORK_DELIVERY`, `origin`). With `follow`, each
  fork whose history holds the call also receives the result and can read the job; the
  job is not archived (`followers_pending`) until every follower has it.
- `Timelines.retry(timeline_id, seq)` retries the failed last beat in place and returns
  the `Beat`; no branch is created. The failure is logged (`beat_retried`) and counted
  (`perennial.timeline.beat_retries`). `branch_id=` and `branches()` are removed; retry
  branches already stored are still read through their head.
- Schema revision 27: `async_jobs.delivery`. Revision 26 upgrades in place; its fixtures
  (SQLite and PostgreSQL, with archived history) are frozen.

## Unreleased - history on the timeline (schema revision 26)

- An SDK conversation's history lives on its timeline (`conversations.timeline_id`,
  `conv-<id>` by default). Every turn takes a position, the timeline's `seq`: user turns
  and final answers are beats; tool calls, tool results and other run detail are
  `run_items` at their own positions. The model's view of a position (`Message`) is built
  from the beat and the item and never stored. A message id is its position, so
  compaction, checkpoints, archive watermarks, search chunks and tool executions keep
  their numbers. A run's answer becomes a model beat when the run completes.
- A forked conversation has a fork timeline (`link = 'fork'`, `parent_id`, `parent_seq`);
  lineage reads follow forks and branches.
- The archive is on by default and takes what the second-last summary covers: the run
  items and the text of the beats (a beat's row and parts stay). Timeline reads bring the
  text back from the archive transparently; text search covers hot text only. What only
  the current summary covers stays hot, for hosts paging back right after a compaction.
- Tool steps: with `AgentConfig.tool_reasons` (on by default) every tool schema offered
  to the model gets the reserved argument `perennial_step_reason`, a short reason for the
  user. It is removed before the tool, hooks, authorizations or stored arguments see it,
  kept as `tool_executions.step_reason`, sent on `tool.requested` as `reason`, and written
  on the answer beat as a `steps` data part (`tool`, `reason`, `state`). A tool that
  defines the argument is refused. See `perennial_agent.steps`.
- Schema revision 26: `run_items`; `conversations.timeline_id`;
  `tool_executions.step_reason`; `sdk_state.history_migrated_at`. Removed: the `messages`
  table, `conversations.next_message_id`, `timeline_beats.message_id`. Revisions 22-25
  upgrade in place; the revision-25 fixtures (with a fork, archived history, a deferred
  authorization and a queued request with a file) are frozen. A database whose history
  was archived before revision 26 must run `perennial-agent manage migrate-history` once;
  the SDK refuses to start until then.
- Breaking: `Beat.message_id`, `Timelines.append(message_id=)` and `link_message` are
  removed. `conversation()` returns `last_position` and `timeline_id` instead of
  `next_message_id`.

## Unreleased - one conversation record (schema revision 25)

- Beats have a `state` (`pending`, `complete`, `failed`) and a safe `error` code.
  `append(pending=True)`, `complete_beat` and `fail_beat`; final states never change.
- `retry` continues a conversation after its failed last beat in a branch timeline that
  becomes the conversation's head; the failure is kept. Reads through the conversation id
  follow the head's lineage, writes go to the head, and branches share the root's revision
  counter (`Changes.head` signals a new head). New: `lineage`, `branches`,
  `BeatStateError`, `follow_head=` on reads. `Timelines.stale_pending` lists requests
  that stayed pending, for the host to fail.
- The transcript of a pending voice beat becomes the beat's spoken text; an empty or
  finally failed transcript fails the beat (`no_speech`, `transcript_failed`).
- New relation `refers` (`ref="authorization:<id>"`, `"task:<id>"`), derivation kinds
  `extraction` (queued for PDF, text and Office file parts; rendered in projections) and
  `speech` (a spoken rendering of a beat, such as text to speech; `data` names the file),
  and `append(meta=)`: the host's own small JSON about a beat, set once.
- Every blob (files, tool results, archive segments) is encrypted at rest
  (`blobcrypt`, AES-256-GCM, chunked, name-bound). Keys come from `PERENNIAL_BLOB_KEYS` /
  `PERENNIAL_BLOB_KEY_ACTIVE`; they are required. File blobs get keyed names. Upgraded
  databases that hold blobs must run `perennial-agent manage seal-blobs` once; the SDK
  refuses to start until then. Breaking: `attachments.blob_key` is removed.
- `Files` / `OwnerFiles`: the encrypted file registry without an `AgentSDK`
  (content-checked media types, host validator, range streaming; `adopt` keeps the id of
  a file moved in from another record; `owner_of` names a file's owner). `AgentSDK.files` is the
  SDK's instance and the derivation worker's `FileStore`. Breaking: `SDKFiles` is removed;
  pass `sdk.files`.
- `record_archive.export_record` / `import_record` export and import the conversation
  record with digest-checked file bytes.
- Schema revision 25: `timeline_beats.state`, `error`, `meta` (index `ix_timeline_beats_state`); `timelines.link`, `root_id`,
  `head_id`; `sdk_state.blobs_sealed_at`. Revisions 22-24 upgrade in place; the
  revision-24 fixtures are frozen. New dependency: `cryptography`.

## Unreleased - multimodal timelines and realtime calls (schema revision 24)

- Add timelines: owner-scoped, append-only records whose beats hold text, audio, image,
  file and data parts in one order, with idempotent `client_ref` appends and a revision
  cursor for delta sync. Calls are child sessions, represented in the parent by one beat.
- Add durable derivations (transcript, image description, short and detailed session
  summaries, rolling briefing) with a leased `DerivationWorker` (`SKIP LOCKED` claims,
  `on_complete` / `on_failed` observers) and the producers `ChatSummarizer`,
  `ChatDescriber` and `OpenAITranscriber`.
- Media parts reference an SDK file or a host URI (for example `relay-artifact:<id>`).
  Beat text is stored once; session transcripts are rendered on demand. Every list is
  keyset-paginated (`TimelinePage`, `beats`, `derivations`, `changes`).
- Add model cards, a model registry and per-model projections that respect modalities,
  image limits and context budgets, replacing older beats with the briefing.
- Add `OpenAIRealtimeSession` (OpenAI Realtime dialect: local LFM3 via llama.cpp or remote
  services) and `RealtimeCall`. A call can take screenshots mid-call and has read-only
  history tools. Work with effects is delegated through `ConversationDelegate` to an
  ordinary run, so approvals stay with `before_tool` / perennial-authorization. Raw call
  audio is stored only when `retain_audio` is enabled.
- Schema revision 24 adds `timelines`, `timeline_beats` and `timeline_derivations`;
  revisions 22 and 23 upgrade in place. New optional extra: `realtime` (websockets).
  See docs/multimodal-conversations.md.
- Fix: PostgreSQL `options` in `DatabaseConfig.url` (for example `-csearch_path=...`)
  were replaced by the store's own deadline options. They are now kept, with the
  deadlines appended, so the SDK tables can live in a host-chosen schema.

## Unreleased - background job logs

- Add a bounded `get_background_job(view="logs")` view with optional executor readers,
  cursor pagination, and status replies when the reader is absent or fails.
- Expose live output in the subprocess adapter example and document log lookup for
  VM, remote, and in-process tools.

## Unreleased - in-place schema upgrades

- `manage migrate` upgrades revision 22 to 23 in place instead of refusing it. Every step
  and the structural check share one transaction; a failure changes nothing.
- Restore `SystemScope.adopt_conversation`: after an upgrade, each conversation is
  scheduled again only once the host attests its original registration.
- Add `scripts/freeze_schema_fixture.py`, SQLite and PostgreSQL fixtures written by
  revision 22, and a schema fingerprint guard that requires an upgrade step for every
  schema change.

## Unreleased - schema 23

- Replace database upgrades with empty-database schema creation and non-mutating refusal.
- Store large application tool results in the deployment blob backend; add read_tool_result
  with UTF-8 paging and mandatory RE2 search, quotas, truncation and optional summaries.
- Deliver background outcomes as deterministic synthetic tool calls and exact outputs;
  render endpoint-specific notices only when configured or after a qualifying rejection.
- Remove model cleanup and asynchronous result byte limits. Keep trusted cleanup and retention.
- Extend generation kinds, events, endpoint error details and API contracts.


## Unreleased

- Local lab: revoke credentials inside the originating store context; retain pending
  cleanup across failure/cancellation, enforce capacity before issuing more keys, and
  include retiring keys in active counts. Verify durable revocation on app shutdown.
- Local lab: return fixed review/evidence error messages, keeping exception types in
  server logs.

- Bound the whole public `flush_events` operation: authorization, publication and the
  final consistent observation share one deadline. A result that could not observe the
  final state reports `confirmed=False` instead of a stale `drained`. The backlog and
  frontier are read by one bounded aggregate statement, and `event_cursor` is documented
  as the per-conversation committed event count.
- Local lab: replace the duplicate app assurance engine with the observer's authoritative
  `AssuranceService` plus trusted SDK attempt and retained-publication adapters. Effective
  inputs are recorded through the observer recording facade, so the authoritative capture
  source can verify them. Strict review re-assesses at submission and remains enforced by
  the observer's own policy/assessment verification.
- Local lab: app-state store now rejects unsupported, partial, tampered and
  future-versioned schemas read-only, uses real checksums with a deliberate legacy-v1
  upgrade, serializes initialization across processes, and fences claim/renew/transition/
  release/derived-summary writes with a monotonic operation fence. Startup recovery only
  touches expired leases.
- Local lab: reconcile authoritative review and execution states explicitly (including
  approved-ready, executing, cancelled and expired) so a retry never reopens a terminal
  decision; add an explicit versioned test-profile provisioning migration for recognized
  prior databases; and make credential retirement origin-qualified with honest
  active/cached/retiring/revoked counts.

- Add owner/conversation-scoped durable event publication: `event_publication_status`
  and bounded `flush_events` publish settled outbox rows, reuse claim-generation
  fencing, and report `drained`/`pending`/`delayed`/`deadline`/`batch_limit`/
  `publication_error`. Read-only status publishes nothing and neither method resumes
  work or waits for active jobs. Export `EventPublicationStatus`.
- Local lab: persist a versioned workflow phase with a durable SQLite state store and
  compare-and-swap operation ownership; poll the operation contract instead of
  `state == running`; add idempotent `POST /api/runs/{run_id}/review` and CLI
  `review-retry` that reconstruct the exact retained review without inference.
- Local lab: bind strict assurance before scheduling (expected vs captured physical
  generation identities, gap and publication evidence) and block review when required
  evidence is incomplete. Add run-qualified review keys and an immutable self-test
  reviewer identity; implement durable `read_evidence` and run-qualified evidence /
  download / deep-link routes; expose honest export backlog and bounded credential
  lifetime; close app-owned model adapters on every path.

- Close additional full-library findings: isolate Responses/Conversations adapters
  and listing cursors by profile; pin owner and generation through adapter operations;
  target cancellation and resume to the original run; roll back failed response forks;
  block idle reconfiguration while staged response inputs await acceptance.
- Add schema 22 durable staged-response input inventories and file reservations.
  Recover accepted runs idempotently, retry lease contention, and fail ambiguous older
  unaccepted responses without dropping possible attachments. Preserve referenced files
  during cleanup/deletion, retained usage after archival, and accurate concurrent purge
  counts. Preserve signal-bearing conversations during refused-response cleanup.

- Close audit F1–F8: pin owner/profile/conversation generation through scoped data
  transactions; scope maintenance and retention; serialize completion/expiry locks;
  preserve promoted runs on terminal replay; validate head schema invariants and
  effective storage namespaces; render only available history-tool guidance.
- Add schema 20 to 21 migration to re-attest shared infrastructure without resetting
  project data or event cursors. Injected shared services require a stable namespace
  identity. Convert audit reproductions into normal safe-behavior regression tests.

- Add ordered, transactional migrations from complete schemas 19/20/21 to revision 22.
  Schema 19 needs event bootstrap and profile adoption; schema 20 preserves its existing
  adoption and feed. Stop workers and follow the [deployment instructions](docs/sdk-upgrades.md#migration-and-deployment).
- Bind conversations and recovery discovery to immutable execution profiles and
  partitions. `partition=None` addresses only the NULL pool. Different registrations
  cannot reuse one partition. Public configuration/schema access returns snapshots;
  callbacks must be registered at construction. Operator-only instances do not execute.
- Add explicit `pass_context` for registered tools/skills and contextual adapter start.
- Add atomic fork identity, enriched runnable records and filtered/paginated pending tools.
- Add retained global event replay with opaque scoped cursors, commit-safe PostgreSQL
  ordering, archive bootstrap, explicit coverage and restore epochs. Feed maintenance
  uses renewable fenced ownership. The initial feed has no pruning.
- Add bounded FIFO turn ingress during a live run, attachment reservations, durable
  cancellation/deduplication and atomic terminal promotion. Optional run IDs pin
  cancel/suspend retries to their original run. Reject NUL user text consistently on
  SQLite and PostgreSQL so it cannot imitate request-hash field boundaries.
- Replace the public schema-version constant/table with `sdk_schema_revision` as the
  single migration authority. Extend public APIs and their frozen contract snapshot.
