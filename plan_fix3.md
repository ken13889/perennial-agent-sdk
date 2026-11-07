# Context resilience and current-structure audit

Audit date: 2026-11-07 (Asia/Riyadh).
Baseline: `2b2efab6bcb338b4572534df1c823266cf482df5`.
The working tree was clean before this audit. This report is the only repository
change made during it; source and tests were not modified.

## Assessment

The runtime has useful durability and protocol protections, but **the requested
recovery from an unknown or overstated context window is only partially implemented**.
Do not describe context-overflow recovery as resilient yet.

An absent context setting defaults to 32,768. Invalid numeric values and impossible
output reservations fail validation. However, the configured window is not verified
against the server, and a server rejection does not reduce the runtime's working
budget. Both summarization attempts still use the original configured window.

The existing boundary selection already excludes the newest tool round when older
completed rounds exist. That is a good foundation for the requested previous-call
fallback. It does not guarantee that the older prefix plus the summarizer's own
instructions and output reservation will fit. A previous agent request fitting is
not proof that a summarization request over the same history fits.

The SQL transcript, fenced run ownership, summary validation, and response-bound
result acknowledgements are strong structural choices. Failed summarization leaves
the transcript and summary cursor intact. The principal problems below are recovery
availability, inconsistent context policy between call sites, and avoidable request
cost. No permanent transcript loss was observed in the context probes.

## Verification

- Full local suite: **275 passed, 8 skipped**, in 39.66 seconds, Python 3.12.
  The eight skipped tests require real PostgreSQL/Qdrant URLs; they were not rerun
  against live services in this audit. Previous test results are not substituted
  for verification of this baseline.
- Focused compaction/provider/SDK/history-toggle suite: **83 passed**.
- Ruff: **one finding**, unsorted imports in `tests/test_history_search_toggle.py:8`.
- mypy: **one error**, incompatible `set` return where `frozenset[str]` is declared
  in `src/continuum_agent/sdk.py:318`.
- Additional isolated probes used temporary SQLite databases, fake memory/index
  adapters, scripted models, and `httpx.MockTransport`. No external inference,
  production databases, credentials, or source monkey-patches on disk were used.
- The token-limit probe uses the repository's deterministic `TestCounter` as both
  client estimate and simulated server accounting. It tests control flow and budget
  handling, not the exact token counts of any deployed model.

## Findings

| ID | Priority | Finding |
| --- | --- | --- |
| C01 | P1 | Provider overflow does not shrink the effective budget; both summary modes can overflow too |
| C02 | P1 | A rejection after proactive compaction bypasses recovery; committed summaries cannot currently be refined at the same boundary |
| C03 | P2 | Overflow classification recognizes only two values in one error field |
| C04 | P2 | An oversized newest round has no smaller representation or dedicated context-recovery pause |
| C05 | P1 | Automatic delivery compaction ignores the conversation's disabled-history policy |
| C06 | P2 | Several fallback/preview hints promise unavailable history tools |
| C07 | P2 | Summary inputs include hidden full-result archives that normal inference excludes |
| C08 | P2 | Current lint/type checks regress despite passing behavioral tests |

P1 denotes a required recovery or conversation-policy failure. P2 denotes a
compatibility, operational, efficiency, or quality gap. Some P2 cases safely reject
work today; they are not evidence that the SDK silently discards source data.

### C01 — Introduce a runtime recovery budget independent of configured capacity

Locations: `config.py:149,182–193,244`; `sdk.py:652–680`;
`compaction.py:214–248,274–295`; `schema.py:310–318`.

`AgentConfig` checks arithmetic consistency, not actual endpoint capacity. For
example, `MODEL_CONTEXT_WINDOW=999999999` is accepted. This is not itself an invalid
configuration for every possible model, so an arbitrary hard maximum is not the
solution. The missing protection is learning/recovering when the endpoint rejects
the configured budget.

`_drive()` catches `ProviderContextOverflow` and asks the compactor to summarize.
The compactor tries `full` and then `simple`, but both use the unchanged
`summary_input_budget` and unchanged `summary_output_tokens`. A rejection does not
shrink either request. The simple selector only knows the overstated local budget.

Reproduction: configured window 50,000, normal output reservation 1,000, summary
reservation 2,000, simulated server window 5,000, and 11,000-character tool outputs:

| Request | Input estimate | Reserved output | Outcome |
| --- | ---: | ---: | --- |
| Initial agent call | 1,019 | 1,000 | Accepted |
| Agent call after the first completed round | 3,835 | 1,000 | Accepted |
| Agent call after the next completed round | 6,651 | 1,000 | Overflow |
| Full summary of the older prefix | 5,440 | 2,000 | Overflow |
| Simple summary of the older prefix | 3,469 | 2,000 | Overflow |

The run raises `CompactionError` and becomes `failed`; `summary_until` remains zero.
The latest round was excluded correctly, yet recovery failed. This directly
demonstrates the user's concern.

There is also an efficiency failure when recovery happens to succeed. At a simulated
6,000-token window, the probe finished nine successful agent calls but repeatedly
hit another agent overflow and another full-summary overflow at subsequent boundaries:
seven recovery cycles and 30 total model calls. No learned budget prevented repeating
the same mistake.

Suggested solution:

- Separate configured capacity from an effective recovery target. Scope learned
  targets to the endpoint/model/tokenizer/template and relevant request profile;
  do not mutate the frozen global configuration or apply one model's observations
  to unrelated models.
- On recognized overflow, use structured provider limits when available. Otherwise
  geometrically decrease the target with a bounded retry count and minimum viable
  request floor. A failed request size is not an exact server-capacity measurement;
  successful usage is a lower bound, not an exact capacity either.
- Budget agent and summary requests independently, including instructions, framing,
  tool schemas, reasoning replay, safety reserve, and their own output reservations.
- Retry a materially smaller summary input after summary overflow. Reduce tool
  previews and the selected older prefix at complete-round boundaries, or summarize
  it in bounded chunks. Preserve omitted source in permanent history. If reducing
  summary output is allowed, use an explicit floor and still validate completeness.
- Persist enough information about successful requests to reconstruct a recovery
  checkpoint: summary identity/revision, included transcript boundary, request
  profile, estimated input, requested output, and useful provider usage. The current
  `model_requests` table records result coverage and a response link, not this context
  checkpoint. Existing transcript rows should remain the source; copying every full
  prompt into another unbounded table is unnecessary.

Acceptance: the 5,000-versus-50,000 probe recovers using a smaller request; further
turns compact before repeating known failures; restart retains or safely rebuilds
the learned target/checkpoint; different endpoints do not contaminate each other.

### C02 — Recover after proactive compaction and support summary refinement

Locations: `sdk.py:654–680`; `store.py:547–560`.

The proactive branch commits a summary and sets `compacted=True`. If the subsequent
agent request overflows, `if compacted ...: raise` bypasses all recovery. The flag
prevents a blind loop, but also prevents a smaller recovery attempt when the first
estimate was wrong.

Reproduction: a 10,000 configured window, compaction ratio 0.55, two completed tool
rounds, then provider overflow. Exactly one proactive summary was created,
`summary_until=3`, and the provider error escaped. No smaller recovery was attempted.

After this compaction only the newest round may remain active. Normal boundary
selection can then return `None`. Calling `commit_summary()` again at the same
boundary also fails its strictly advancing `through_id` check. Removing the
`compacted` guard alone therefore does not implement recovery.

Suggested solution: implement a bounded context-recovery state machine. Keep an
earlier successful checkpoint available, and support refining the current summary
or rebuilding an older prefix with a smaller budget even when the active cursor
has already advanced. Use lease fencing and compare-and-swap against the current
summary identity; retain both summary versions and the immutable source. Do not
blindly roll the cursor backward, replay old tool effects, or drop the newest round.

Acceptance: overflow immediately after proactive compaction, overflow immediately
after reactive compaction, and restart between summary commit and the next agent
response all either recover with a smaller projection or pause with an actionable
context reason. Retries are bounded and every changed projection gets fresh request
coverage; rejected requests must not acknowledge job-result consumption.

### C03 — Normalize provider overflow errors before deciding recovery

Location: `providers.py:42–55`.

Only `error.code` equal to `context_length_exceeded` or `context_window_exceeded`
produces `ProviderContextOverflow`. A mock error carrying
`error.type="context_length_exceeded"` produces generic `ProviderError` instead,
so the SDK never enters context recovery. This is an error-shape compatibility
probe, not a claim about which response a particular deployed provider returns.

Suggested solution: give the provider adapter a structured error normalizer,
including explicit supported code/type shapes, safe optional numeric context
metadata, and an extension point for host adapters. Carefully scoped message
matching may be a last resort, but must not treat every HTTP 400 as overflow.
Do not log arbitrary server bodies: they can contain prompts or credentials.

Acceptance: supported overflow shapes all enter the same bounded recovery path;
authentication, schema, rate-limit, and unrelated bad-request errors retain their
appropriate handling. Malformed/non-JSON bodies never crash error normalization.

### C04 — Handle a newest round that exceeds the real window

Locations: `compaction.py:57–82`; `sdk.py:664–675,448–494`; `types.py:32–43`.

The code deliberately returns no boundary for a first user request with only one
completed tool round. This preserves the current task, which is correct. However,
when that retained round is too large for the server, the SDK has no adaptive
preview step. It rethrows the provider error, and `_owned_run()` records `failed`.
The local budget guard takes a similar failure path.

This is a safe hard stop, but it is incomplete availability handling for the stated
goal. Summarizing a previous call cannot solve every case: a newly returned result,
the system prompt, tool schemas, or an enormous user request can dominate the tail.

Suggested solution: keep the newest logical round, but allow a smaller rendered tool
result preview backed by its permanent result/history pointer and exact coverage.
Do not silently truncate user instructions, mutate stored results, split tool pairs,
or claim unseen characters were consumed. If mandatory instructions and a minimal
tail still cannot fit, pause with a dedicated reason such as
`context_configuration_required`, identifying the limiting component and supported
host action. Bound host/automatic retries of this state.

Acceptance: a single oversized tool output can be represented by a smaller preview;
an irreducibly large user/system/schema component produces a clear, non-spinning
pause with its source intact. Retrieval-disabled conversations receive a usable
host/executor recovery path rather than an unavailable history-tool instruction.

### C05 — Propagate conversation policy through automatic-delivery compaction

Locations: `sdk.py:1202–1263`, especially 1244 and 1255.

The normal `_drive()` calls correctly pass `history_search` and conversation-specific
schemas to the compactor. `_deliver_automatic()` instead counts against the global
schema list and calls `compact()` without either argument. Its defaults enable
history indexing and use the global tool surface.

Reproduction: an actual conversation with `history_search=False`, two completed
rounds, and a counter that forces the batch-not-fitting branch. Delivery-triggered
compaction created **seven index chunks** and appended a summary promising
`read_history`, although the persisted conversation flag remained false. The fake
counter only forced entry into that branch; the real compactor, archive path, and
database performed the incorrect policy behavior.

Suggested solution: resolve one conversation context policy and pass it to every
budget/render/compaction call, including background delivery. Prefer making these
arguments required or using a typed context-policy object so an omitted parameter
cannot silently enable a feature. Count against `_schemas_for(history_search)`.

Acceptance: disabled-history automatic delivery that forces compaction produces no
chunks, embeddings, indexing events, or retrieval promises; enabled-history behavior
continues to work. Verify this path with supervised execution enabled, not only direct
compactor calls.

### C06 — Make recovery hints match available capabilities

Locations: `compaction.py:232–236`; `types.py:32–43`.

`simple_prompt(..., history_search=False)` still says all originals remain in
`read_history`. `Message.wire()` always appends a `read_history(...)` instruction to
truncated previews, without knowing whether that tool is exposed. Both contradict
the newer disabled-history system instructions. The simple-prompt contradiction
was reproduced directly; the preview text is unconditional source behavior.

Suggested solution: centralize capability-aware retrieval hints in the renderer.
With history tools enabled, use exact transcript/result pointers. Without them,
identify an available host/executor route or state precisely that model-side
retrieval is unavailable. Host SQL transcript retention and model retrieval-tool
availability are distinct; disabling search does not physically delete transcript
rows, so documentation should distinguish these too.

Acceptance: every full/simple summary, bounded tool reply, background preview, and
continuation hint agrees with the effective tool surface in both conversation modes.

### C07 — Give hidden archives an explicit summarization policy

Locations: `compaction.py:134–143,199–235`.

Normal `render_context()` filters `context_hidden` messages. The full and simple
summary builders iterate those same messages without that filter. A probe confirmed
that a hidden full-result archive absent from inference is present in the full
summary request. Full mode bounds its SDK-generated text, whereas simple mode starts
from the raw content and only bounds role-tool messages, so a role-user archive may
be considered at full size. The local budget guard may reject/omit it, but an
overstated configured budget can still send it to the provider.

These archives can duplicate foreground replies/background previews. They inflate
summarization work and make a successful agent-request size a particularly weak
estimate of the summary request's size. Inclusion may be intentional for retaining
detail, so this is not an assertion that hidden results must never be summarized.

Suggested solution: define the policy explicitly. Render a stable job/revision/digest
manifest or bounded source chunk when a full archive duplicates already represented
data. If full archival detail is required in the summary, process it in bounded
chunks. Apply actual summary budgets and consistent source-span rules in both modes.
Do not remove the permanent archival copy to solve prompt growth.

Acceptance: large hidden archives do not cause unbounded summary requests; normal
and summary projection estimates explain their differences; required-result
consumption remains based on successful consuming requests, not a summary's claims.

### C08 — Restore the quality gates on the current baseline

Locations: `sdk.py:317–318`; `tests/test_history_search_toggle.py:8`.

`_exposed_for()` declares `frozenset[str]` but returns stored mutable sets. mypy now
fails on the return. The new toggle test imports also fail Ruff's import-order rule.
Both checks are required by the current CI workflow, so passing pytest alone does
not make this branch ready to merge.

Suggested solution: store immutable exposure sets if immutability is the intended
contract, or correct the annotation deliberately; sort the test imports. Add the
context and automatic-delivery policy regressions before claiming the audit closed.

Acceptance: full unit tests, Ruff, and mypy all pass; real-service tests are reported
separately from skipped tests.

## Recommended recovery structure

Implement this as one bounded request-preparation/recovery policy used by normal
generation, summarization, and background delivery:

1. Resolve the conversation policy and endpoint request profile. Render and count the
   exact projection, then persist its coverage/checkpoint metadata before sending.
2. Compact proactively using the effective budget. Prefer an older completed prefix
   from a successful checkpoint and retain the newest logical round plus all later
   transcript messages. Never include later work in a summary and then discard it
   from the retained tail without recording that coverage.
3. On recognized overflow, update the effective target and retry a smaller projection.
   If summarization itself overflows, move to a smaller/chunked older prefix with
   independent summary headroom. A previous call is a candidate checkpoint, not a
   guarantee of fit under a different summary prompt.
4. After a valid summary, retry the pending model request. Support refinement of a
   just-committed summary instead of treating `compacted=True` as unrecoverable.
5. Stop at a configured attempt/deadline floor. Preserve the transcript and pause
   with a specific actionable reason when mandatory context still cannot fit.

Keep tool execution journals separate from request recovery: retrying inference or
rebuilding a context projection must never re-execute a completed external effect.
Only a successful response commits result-consumption acknowledgements. Serialize
checkpoint/summary changes under the existing conversation run lease.

One additional availability tradeoff should remain explicit: with history search
enabled, compaction currently waits for lexical archive/index readiness before
committing its summary. This preserves search readiness, but an index outage can
block otherwise local context recovery. If stronger inference availability is
required, make transcript-only archival plus deferred indexing an explicit policy;
do not quietly weaken the existing retrieval guarantee.

## Fix order and minimum new regressions

Fix C05 and C08 first as small policy/CI regressions. Implement C01/C02/C04 together
as the recovery state machine; include C03 normalization and C06/C07 projection
consistency in the same acceptance cycle.

Required tests include: missing/blank/non-numeric context environment values;
overstated configured capacity; summary input and output reservations independently
causing overflow; overflow after proactive and reactive compaction; progressively
smaller requests; checkpoint recovery across restart; a single enormous latest
tool result; irreducible system/user/schema size; disabled-history automatic delivery;
hidden result archives; no duplicate tool side effects; and no consumption acknowledgement
from rejected requests. Use a deterministic server-limit fake that validates every
agent and summary request, rather than only a scripted one-time overflow exception.

The existing one-overflow happy-path test remains useful, but it cannot establish
these stronger guarantees.
