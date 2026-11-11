# Fix plan for AUDIT.md findings

This plan addresses the six findings in [AUDIT.md](AUDIT.md). Each task is independent;
implement and verify them in the order given (cheapest and lowest-risk first, the one
behavioral change last). Read the referenced code before editing — the audit's line
numbers are from the current checkout.

## Ground rules (apply to every task)

- Follow AGENTS.md: no legacy fallbacks, no compatibility shims. None of these tasks
  changes the SQL schema; if you believe one does, stop and reconsider — the intent is
  that `SCHEMA_VERSION` does not move.
- Match the existing comment style: comments state invariants and the failure they
  prevent, never what the next line does.
- Never log or embed provider response bodies, exception strings, prompts, or tool
  output in events/logs. Use `safe_error_metadata` and allowlisted fields only.
- After all tasks, the full offline gate must pass:
  ```sh
  python -m pytest -q -m 'not integration' --cov=continuum_agent --cov-fail-under=85
  python -m ruff check src tests examples
  python -m mypy src/continuum_agent
  python -m compileall -q src examples
  ```
- Update docs where a task says so. Do not rewrite AUDIT.md.

---

## Task 1 — Fix mojibake and stale "PLAN §" references (audit finding 4, cosmetic)

**What:** Five docstrings contain a double-encoded em dash rendered as `â€"`:

- `src/continuum_agent/control.py` lines 7, 10, 245
- `src/continuum_agent/store.py` lines 1729, 1779

Replace each `â€"` with a real em dash `—`. Then grep the whole repo
(`src`, `docs`, `tests`, `examples`) for `â€`, `Ã`, `Â` and fix any other hits the
same way.

**Also:** Two comments cite sections of a historical design plan that no longer exists
(this file replaced it): `store.py` ~line 1777 ("PLAN §6.2 requires …") and
`compaction.py` ~line 250 ("PLAN §10: …"). Reword each to state the invariant
directly, dropping the "PLAN §N" citation. Keep the substance of the comment intact.

**Acceptance:** repo-wide grep for `â€` and `PLAN §` in `src/` returns nothing;
ruff/mypy unchanged.

---

## Task 2 — Delete the legacy store wrappers (audit finding 5)

**What:** `src/continuum_agent/store.py` contains two shims used only by tests and the
local lab, never by SDK production code:

- `Store.complete_job` (~line 1530) — "Compatibility wrapper over settle_job".
- `Store.mark_outbox_published` (~line 2454) — "Compatibility for operational callers".

Delete both methods. Update every caller to use the real primitives:

- `tests/integration/test_live_services.py:176`,
  `tests/test_async_hardening.py:810`,
  `local-test-lab/checks/async_store.py:68-77`:
  replace `store.complete_job(job_id, owner, result=..., is_error=..., ...)` with
  `store.settle_job(job_id, owner, None, state="failed" if is_error else "completed",
  content=result, is_error=is_error, ...)`. `settle_job` accepts `generation=None`
  exactly as `complete_job` did; preserve any `notify=`/`transcript_message_id=`
  arguments.
- `tests/test_async_hardening.py:867`: replace
  `store.mark_outbox_published(row["id"])` with
  `store.publish_outbox_event(row)` — the test already holds the claimed row dict. If
  the row at that point was not claimed via `claim_outbox` (check the test), claim it
  first; `publish_outbox_event` requires `owner`/`claim_generation`/`retry_at` to be
  live.

**Acceptance:** repo-wide grep for `complete_job` and `mark_outbox_published` returns
no hits outside AUDIT.md/PLAN.md; the touched tests pass.

---

## Task 3 — LRU budget cache + follower-load doc note (audit finding 6)

**What (a):** In `src/continuum_agent/sdk.py`, `self._budgets` (declared in `__init__`,
evicted in `_context_policy` ~line 466-471) evicts FIFO. Make it LRU:

- Type it as `OrderedDict[str, ContextBudgetPolicy]`.
- In `_context_policy`, on a cache hit call `move_to_end(conversation_id)` before
  returning; on insert past 512 entries evict with `popitem(last=False)`.
- Eviction remains safe (the policy is rebuilt from the persisted checkpoint), so no
  behavior change beyond which entry is evicted. Keep the existing comment, adjusted.

**What (b):** Add one short paragraph to `docs/operations.md` stating that
`AgentSDK.events(..., follow=True)` polls SQL every 250 ms per follower
(`EventBus.watch`), so many concurrent followers translate directly into database read
load; external consumers at scale should poll `read_events` pages on their own cadence
instead of holding many live watchers.

**Acceptance:** a small unit test (next to the existing SDK tests) proving the LRU
property: touch conversation A, insert enough others to force eviction, assert A's
policy object identity survives while the least-recently-used entry was evicted.

---

## Task 4 — Stop retrying ambiguous chat transport failures; parse HTTP-date Retry-After (audit finding 2)

**Where:** `src/continuum_agent/providers.py` (`OpenAICompatible._post`, lines
~112-158) and `src/continuum_agent/config.py` (`EndpointConfig`, `EmbeddingConfig`).

**Why:** A POST to `/chat/completions` that times out may have been processed — the
server may have generated the full completion. Retrying it (default 3 times) can cost
up to four generations for one request, and only the surviving attempt is visible in
usage records. An HTTP-status rejection (429/5xx) is different: the server answered
without returning a completion, so retrying it is safe and stays.

**What:**

1. Add a field to `EndpointConfig`:
   ```python
   # A transport failure (timeout, dropped connection) leaves the server's processing
   # state unknown. Retrying such a request on a generation endpoint can bill a second
   # full completion for work the first request may have finished, so the chat default
   # refuses it. Embeddings are idempotent and cheap, so their subclass default is True.
   retry_ambiguous_transport: bool = False
   ```
   Override the default to `True` in `EmbeddingConfig`.
2. In `_post`'s `except (httpx.TimeoutException, httpx.TransportError)` branch: when
   `self.config.retry_ambiguous_transport` is False, raise
   `ProviderError("Model endpoint transport failure; the request may have been processed")`
   immediately (chain `from exc`), regardless of remaining attempts. HTTP-status
   retries (408/425/429/5xx) are unchanged for both endpoint kinds.
3. Parse the HTTP-date form of `Retry-After`: if `float(header)` fails, try
   `email.utils.parsedate_to_datetime(header)`; on success compute
   `max(0.0, (parsed - now_utc).total_seconds())`, still capped at 30.0. On any parse
   failure keep the current fallback (exponential backoff). No new dependency.
4. Docs: in README's requirements/import section or `docs/operations.md`, one
   paragraph: transport-level retries are disabled for chat generation by default and
   why; how to re-enable (`EndpointConfig(retry_ambiguous_transport=True)`); embeddings
   retain them.

**Tests** (extend `tests/test_providers.py`, which already mocks httpx):

- Chat `complete()` whose transport raises `httpx.ReadTimeout` fails on the first
  attempt with `ProviderError` and makes exactly one request.
- The same with `retry_ambiguous_transport=True` retries up to `retries` times.
- `embed()` retries transport failures by default (unchanged behavior, now pinned).
- A 429 with `Retry-After: <http-date 2s in the future>` sleeps ~2 s (assert via a
  patched `asyncio.sleep`), and a date in the past clamps to 0; both capped at 30.

**Acceptance:** the four tests above pass; no change to status-code retry behavior.

---

## Task 5 — Surface non-resumable pauses through the Responses API (audit finding 3)

**Where:** `src/continuum_agent/responses.py` (`_refresh` ~line 445, `_present`
~line 526) and `docs/responses-api.md`.

**Why:** When the underlying run pauses with a reason the SDK will not auto-resume
(`context_configuration_required`, `step_limit`, `output_budget_exhausted`,
`model_stalled`, `awaiting_result_read`, `awaiting_reconciliation`), the response stays
`in_progress` forever and the HTTP client has no way to learn why. The run is
host-resumable, so the response must NOT become terminal — `_refresh` must still be
able to complete it after the host intervenes.

**What (design decided — do not store a terminal state):**

1. In `_refresh`, after loading the run: when `run["status"] == "paused"` and the
   run's `reason` is **not** `"awaiting_background_jobs"` (the only auto-resumable
   reason — see `RESUMABLE_WAIT_REASONS` in `sdk.py`), attach the reason to the row it
   returns under a transient key, e.g. `row = {**row, "_paused_reason": run["reason"]}`.
   Do not write it to the responses table; derive it on every read so it clears itself
   once the host resumes the run. Also treat `needs_recovery` and `failed` run states
   the same way (reason = the run's stored reason or the state name) — today they are
   equally invisible.
2. In `_present`, replace the hardcoded `"incomplete_details": None` with:
   `{"reason": row["_paused_reason"]} if row.get("_paused_reason") else None`. The
   `status` field stays `in_progress`; the object remains OpenAI-shaped (the field
   exists in the Responses schema; populating it while in progress is a deliberate,
   documented extension).
3. `docs/responses-api.md`: document that a response may report `in_progress` with
   `incomplete_details.reason` set when the run is paused for host action, list the
   possible reasons, and state that the response completes normally once the host
   resolves the pause and the run finishes (any worker).

**Tests** (extend `tests/test_responses.py`): drive a response whose run ends paused —
the simplest lever is a background run whose fake model forces `step_limit` (set
`AgentConfig(max_steps=1)` and a model that always emits a tool call), or monkeypatch
the run row to `paused`/`reason="context_configuration_required"` via the store as the
crash tests do. Assert `GET` returns `status == "in_progress"` and
`incomplete_details == {"reason": ...}`; then mark the run completed and assert a later
`GET` returns `completed` with `incomplete_details: None`.

**Acceptance:** no schema change, no new stored column; a paused-for-host response is
distinguishable from a progressing one through the public API.

---

## Task 6 — Bounded handling of unsupported finish reasons and oversized tool rounds (audit finding 1)

**Where:** `src/continuum_agent/sdk.py`, `_drive`, lines ~1240-1331. This is the only
behavioral change of substance; read the whole `_drive` loop and the existing
empty/`length` handling (lines ~1246-1331) first — the fix reuses those mechanisms.

**Why:** Today three model-controlled outputs raise `ProtocolError`, which marks the
run `failed` before the completion is even recorded; a resume regenerates nearly the
same request and likely fails identically. Hosted/filtered endpoints return
`content_filter`; flaky gateways emit `tool_calls` with no calls; a model can exceed
`max_tool_calls_per_response`. Each should get the same bounded-degradation treatment
the empty and truncated responses already get, so a single bad response can never
destroy a run, while a persistent streak still pauses with an honest reason.

**What:**

1. **Unsupported `finish_reason`** (anything outside `{stop, tool_calls, length}`,
   e.g. `content_filter`): do not raise. Instead:
   - Record the completion normally (`store.record_completion`) so the transcript
     keeps what actually happened. `Message.finish_reason` stores the value verbatim;
     the top-of-loop checks only match `"stop"`/`"length"`, so the persisted message
     cannot be mistaken for a final answer — verify this and say so in a comment.
   - If the response carried tool calls, never execute them: pair every pending tool
     of the round with an error reply, exactly like the truncated-round path at
     ~line 1326-1331, with content naming the finish reason
     (`"Tool was NOT executed: the response finished with 'content_filter'. ..."`).
   - Count the response in the existing `stalled_responses` streak and append an
     SDK-generated user reminder (`raw={"sdk_generated": "unsupported_finish_continuation"}`)
     naming the finish reason and asking for a differently-phrased next attempt.
   - When the streak reaches `max_stalled_responses`, pause via the existing
     `_pause_stalled` with reason `model_stalled` and
     `event={"cause": "unsupported_finish_reason", "finish_reason": <value>, ...}`.
   - Keep raising `ProtocolError` only for a *structurally* broken response the
     provider adapter failed to catch (nothing should reach that case; the adapter
     already validates shape).
2. **`finish_reason == "tool_calls"` with zero calls:** fold into the existing empty
   response handling (`unusable = True` path) instead of raising — it is an empty
   response by another name and is usually a transient gateway defect. The existing
   streak bound and `empty_response_continuation` reminder apply unchanged.
3. **More than `max_tool_calls_per_response` calls:** do not raise. Record the
   completion (its tool rows are created by `record_completion`), then immediately
   finish every pending tool of the round, in order, with an error reply:
   `"Tool round was NOT executed: {n} simultaneous calls exceed the limit of {max}.
   Re-issue at most {max} calls per response."` Count the response in
   `stalled_responses` (a model that over-calls forever must still hit the bound) and
   continue the loop. No reminder message is needed — the per-call error replies are
   the feedback.
4. A usable response continues to reset both streak counters exactly as today.

**Constraints:**

- Tool replies must be committed in call order; use `store.pending_tools(run_id)` +
  `self.store.finish_tool(...)` sequentially, as the truncated path does.
- `budget.on_success` and `_save_checkpoint` still run for these responses (the
  endpoint accepted the request; capacity learning is about the request, not the
  content).
- Do not add new config fields; the existing `max_stalled_responses` bound governs all
  three cases.
- Update the docstring/comments around the streak counters to enumerate the new causes,
  and `docs/api.md`'s pause-reasons section if it lists `model_stalled` causes.

**Tests** (new cases beside the existing stalled/truncated tests — see
`tests/test_context_hardening.py` and `tests/test_sdk.py` for the fake-model pattern):

- A fake model returning `finish_reason="content_filter"` once, then a normal answer:
  the run completes; the transcript shows the recorded filtered message and the
  reminder; no `ProtocolError`, run never enters `failed`.
- The same model returning `content_filter` forever: the run pauses with
  reason `model_stalled` and the event carries `cause="unsupported_finish_reason"`,
  after exactly `max_stalled_responses` attempts.
- `content_filter` with tool calls: every call gets an error reply and nothing is
  dispatched (assert no executor callback invocation).
- `finish_reason="tool_calls"` with an empty `tool_calls` list: handled as an empty
  response (reminder appended, streak counted), not a failure. Note: the provider
  adapter never produces this shape (it validates), so the test injects a fake
  `ChatModel` directly.
- A response with `max_tool_calls_per_response + 1` calls, then a compliant one: the
  oversized round's calls all get the "round NOT executed" error reply, the executor
  is never called for them, and the run proceeds to completion.

**Acceptance:** no path in `_drive` converts a model-authored response into a `failed`
run; all three cases are bounded by `max_stalled_responses`; existing empty/truncated
tests still pass unchanged.

---

## Final verification

1. Run the full offline gate (commands in Ground rules) — coverage must stay ≥ 85 %.
2. If Docker is available, run the live integration stack:
   `docker compose -f compose.test.yaml up --build --abort-on-container-exit --exit-code-from tests`
   then `down --volumes --remove-orphans`.
3. Grep checks from Tasks 1-2 (no `â€`, no `PLAN §` in src, no `complete_job` /
   `mark_outbox_published` callers).
4. Update `docs/status.md` only if it enumerates verified behaviors that these changes
   alter (pause reasons, provider retry policy); keep its claims matching what the
   tests actually verify.
