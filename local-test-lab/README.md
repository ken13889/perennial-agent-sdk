# Continuum compaction lab

A **disposable** test environment that gives the Continuum Agent SDK a long coding
task, lets it run until it has compacted its context **twice**, then force-stops
the run and verifies the logs, transcript, summaries, Qdrant index, and workspace.

It runs against either a local `llama-server` (MiniCPM5-2B) or any hosted
OpenAI-compatible endpoint; see [Hosted OpenAI-compatible models](#hosted-openai-compatible-models-eg-gpt-6-luna).

This folder is deliberately outside the installed `continuum_agent` package. It is
not imported by the SDK, not included in the wheel, and not part of the exportable
library.

## One-click live run (real MiniCPM5-2B)

```powershell
cd local-test-lab
.\run-live-minicpm.bat
```

That single command:

1. Reuses a healthy `llama-server` if one is already running. Whether a
   loopback-bound server is usable is decided by a **real probe from a container**,
   not by guessing from the bind address.
2. Starts `llama-server` detached (same flags as
   `install-and-start-local-minicpm5-2b.bat`) when nothing is running.
3. Brings up the whole Compose stack in `guided` mode against the real model.
4. Verifies `model-gateway -> model` reachability from inside Docker.
5. Opens the dashboard and streams `runner` + `model-gateway` logs to the console,
   stopping the stream automatically when the run report is written.

```powershell
.\run-live-minicpm.bat local              # strict: no nudge/plan fallback
.\run-live-minicpm.bat guided --stop-mode compactions --stop-after 2
                                          # original force-stop-after-2-compactions mode
.\run-live-minicpm.bat guided --restart   # restart a loopback-only llama-server on 0.0.0.0
.\run-live-minicpm.bat guided --no-follow # start only, no console tail
.\run-live-minicpm.bat down               # stop the lab containers
.\run-live-minicpm.bat logs               # follow logs again
.\run-live-minicpm.bat status             # compose status + gateway counters
.\run-live-minicpm.bat --help
```

The bat is a thin wrapper over `live.py` (stdlib only), which calls `launch.py` so
port selection, env generation, and build behavior stay in one place.

## Hosted OpenAI-compatible models (e.g. gpt-6-luna)

The lab is not tied to the small local model. Point it at any OpenAI-compatible
endpoint by putting the provider details in the **repository** `.env`:

```dotenv
MODEL_BASE_URL=https://api.openai.com/v1
MODEL_NAME=gpt-6-luna
MODEL_API_KEY=sk-...
```

`live.py` imports exactly those three keys (`MODEL_BASE_URL`, `MODEL_NAME`,
`MODEL_API_KEY`), then removes them from the process environment so they cannot leak
into Compose interpolation. The key is forwarded explicitly and written only to the
git-ignored `.env.generated`. Any other value in `.env` (embeddings, dimensions) is
deliberately ignored: the lab owns those, and importing them silently pointed the
gateway at a placeholder embedding model.

A non-loopback `--model-url` means **no local chat model**: no `llama-server` is
started or scanned, and the reachability probe is an authenticated `GET /models`.
The embedding server stays local and GPU-resident.

Because `--model-url` defaults to `MODEL_BASE_URL` from the repository `.env`, the
one-click scripts use the hosted model once that file is configured. Force the local
model with `--model-url http://127.0.0.1:8080/v1`.

```powershell
# build the project with the hosted model, 100k token cap
py -3.12 live.py up guided --context-window 100000

# exercise summarization twice under the same 100k cap
py -3.12 live.py up guided --context-window 100000 --compaction-ratio 0.1 `
    --stop-mode compactions --stop-after 2
```

### What changes for a hosted model

`MODEL_UPSTREAM_URL` decides everything else, detected per request:

| Concern | llama.cpp | Hosted provider |
| --- | --- | --- |
| Token limit field | SDK sends `max_completion_tokens`, renamed to `max_tokens` | `max_completion_tokens` kept |
| Thinking switch | `chat_template_kwargs.enable_thinking=false` **and** `reasoning_effort="none"` | `reasoning_effort="none"` only |
| Injections | operator directive appended as a `user` message | same |

`reasoning_effort="none"` is required by reasoning-capable models: they reject
function tools together with reasoning (`Function tools with reasoning_effort are not
supported ... set reasoning_effort to 'none'`). The llama.cpp-only
`chat_template_kwargs` field is never sent to a hosted endpoint, which would reject
an unknown parameter.

### Oversized writes are cut off, so they are redirected

llama.cpp returns HTTP 500 when the arguments of a tool call are not valid JSON, which
in practice means the model ran out of output budget mid-argument. The gateway
recognises that specific error and answers with a directive instead of a retry:

| Truncation # | Response |
| --- | --- |
| 1 | write the file in one call if under ~120 lines, else `>` then `>>` appends |
| 2+ | hard cap: **40 lines of output per call** |
| `LAB_TRUNCATE_STALL_LIMIT` (5) | HTTP 502 and `stalled: true` — the run ends honestly |

The escalation exists because one gentle note is not enough: a live MiniCPM5-2B run
re-emitted a ~72 000-character heredoc **131 times in a row** and the run never
progressed. `gpt-6-luna` never triggers this path (`truncated_tool_calls=0`).

### Choosing a context cap that actually compacts

Compaction fires at `input_budget × compaction_ratio`, where
`input_budget = context_window - max_output_tokens - safety_tokens`.
With a 100000-token cap and the defaults (`8192 + 1024`, ratio `0.72`) that is
**≈ 65 000 tokens**. A capable model finishes this shop task in ~10 tool calls and
~20 000 tokens, so it never reaches that point — the report then shows
`compactions_observed_minimum` as a *warning*, not a failure, because the
`task_complete` stop mode does not require compaction.

To verify the summarization path with a capable model, keep the 100k cap and lower
the ratio instead of shrinking the window:

```powershell
py -3.12 live.py up guided --context-window 100000 --compaction-ratio 0.1 `
    --stop-mode compactions --stop-after 2
```

Observed with `gpt-6-luna` at ratio `0.1`: 2 compactions, 2 committed summaries,
zero fallbacks, dense index 55/55 (100%), `semantic_search_live` `mode=hybrid`,
`spec_tests_intact` pass.

### Model endpoint behavior

| Situation | Action |
| --- | --- |
| Healthy server reachable from a container (any bind) | Reuse it; nothing is stopped |
| Healthy server **not** reachable from a container | Ask: restart on `0.0.0.0`, start a second instance, or abort |
| Nothing listening | Start `llama-server` detached and wait for `/health` + `/v1/models` |
| `--model-url` given | Use it as-is and only check health |

The `--restart` path is the only one that stops a process, and it only stops a
process it identified as `llama-server` on that port. No model is ever downloaded
silently beyond the existing `hf download` fallback when the GGUF is missing.

## Real embeddings (all-MiniLM-L6-v2 on GPU)

The lab runs **two GPU-resident llama.cpp servers**:

| Server | Port | Model | Flags |
| --- | --- | --- | --- |
| Chat | 8080 | MiniCPM5-2B Q4_K_M | `--gpu-layers 99 --kv-offload --ctx-size 131072 --jinja` |
| Embeddings | 8081 | all-MiniLM-L6-v2 f16 | `--embeddings --pooling mean --gpu-layers 99 --ctx-size 512` |

Both fit in 16 GB because the embedding model is small (~44 MB GGUF, ~0.2 GB VRAM).

### One-time conversion of the safetensors model

`C:\LocalAI\models\all-minilm-l6-v2` ships in sentence-transformers format, which
llama-server cannot load. It was converted once, offline:

```powershell
# isolated converter environment (CPU torch is enough)
py -3.12 -m venv C:\LocalAI\venvs\gguf-convert
C:\LocalAI\venvs\gguf-convert\Scripts\python.exe -m pip install torch --index-url https://download.pytorch.org/whl/cpu
C:\LocalAI\venvs\gguf-convert\Scripts\python.exe -m pip install numpy transformers sentencepiece safetensors

# converter matching the installed llama.cpp build (10951 / 093a2f86c)
# + its bundled gguf-py, otherwise LazyChunkedTensor is missing
C:\LocalAI\venvs\gguf-convert\Scripts\python.exe convert_hf_to_gguf.py ^
  C:\LocalAI\models\all-minilm-l6-v2\safetensors\rev\1110a243fdf4 ^
  --outfile C:\LocalAI\models\all-minilm-l6-v2\all-MiniLM-L6-v2-f16.gguf --outtype f16
```

Verified after conversion: 384 dimensions, L2 norm 1.0, and correct semantics
(0.64 cosine for related sentences vs 0.05 for unrelated).

### Configuration consequences

- `EMBEDDING_DIMENSIONS=384` (not the 768 default) and a new collection
  `agent_history_lab_minilm`, because the SDK treats model+revision+dimensions as a
  vector identity.
- **Chunks must fit the model's 512-position window.** Measured ceiling for dense
  code is ~1200 chars, so `LAB_CHUNK_CHARS=800` and a 1000-char safety cap.
  A 2400-char chunk returns HTTP 500 (`input (541 tokens) is too large`), which used
  to fail a whole 16-item batch and dead-letter its healthy neighbours.
- The gateway uses a **separate client** for embeddings. Before this fix,
  `EMBEDDING_MODE=upstream` posted embeddings to the *chat* endpoint (8080).
- Oversized inputs are trimmed by measurement (server `/tokenize` when available,
  otherwise the measured char cap) and a failed batch is retried item by item.

## Spec-test protection

An agent can "pass" by rewriting the tests it is supposed to satisfy. This was
observed repeatedly: the model replaced `test_shop.py` with a stub importing a
top-level `pricing` module, and it also rewrote `test_ui_contract.py` in a loop.
Each rewrite produced `ModuleNotFoundError: No module named 'pricing'` on the next
run, which the model then "fixed" by rewriting the test again.

Restoring the tests only before verification was not enough: for the whole run the
agent was reading its own broken copy and drawing false conclusions from it. The
specification is now **immutable for the entire run**:

- `compose.yaml` mounts the pristine tests read-only *over* the workspace copy:

  ```yaml
  volumes:
    - ./workspace:/workspace
    - ./scenario/seed/shop/tests:/workspace/shop/tests:ro
  ```

- Every write attempt inside `shop/tests/` fails with `Read-only file system`, and
  `pytest` always imports the pristine specification.
- The verification command uses `-p no:cacheprovider` so pytest does not try to
  write `.pytest_cache` into the read-only directory.
- The executor's audit (`audit_spec_tests`) compares the workspace copy with
  `/lab/scenario/seed/shop/tests` and reports `protected: true` instead of trying to
  write. `spec_tests_intact` remains a required report check.
- The executor refuses the write *before* running the shell, and answers with a
  directive message rather than the raw `sh: cannot create ...` error. Reads such as
  `cat shop/tests/test_shop.py` and `pytest shop/tests` are still allowed.
  `checks/write_guard.py` regression-tests this detector.
- The system prompt and `scenario/TASK.md` both state that `shop/tests/` is
  read-only and graded, so the model has no reason to attempt a rewrite.

## Loop guard

A 2B model can emit the same tool call indefinitely; it also varies numbers to look
new (`grep -A 19000`, `19100`, ...), which is why the call signature is normalised
before comparison (`\d+` → `#`, whitespace collapsed).

Exhaustion is tracked **per signature**, not globally. A global counter deadlocked
the whole run: once the total reached `LAB_LOOP_LIMIT`, every later turn returned
HTTP 502, so even a model that started behaving could never recover.

| Counter | Behaviour |
| --- | --- |
| `LAB_LOOP_THRESHOLD` (2) | identical turns before the round is refused |
| first refusal | continuation redirect naming a concrete next command |
| repeat of the same call | `blocked_command_completion` — call refused, alternative given |
| `LAB_LOOP_HARD_LIMIT` (3) repeats | 502 and `stalled: true`; the run is reported as stalled |

The redirect is delivered as `finish_reason="length"`, never as a tool call: an
imitable tool call was previously copied by the model forever.

Signature matching alone is not sufficient. A live run showed the model rewriting
`shop/tests/test_ui_contract.py` on every turn with a slightly different body, so
every call had a unique signature while every write was refused. The gateway now
also counts **trailing refusals** of protected writes (`LAB_REFUSAL_LIMIT`, default
3). Reaching the limit returns a continuation that names the destination as
read-only and gives one exact next command. Repeated denials, not command text, are
the reliable progress signal.


## Thinking is disabled for the agent loop

MiniCPM5 spends its entire output budget inside `<think>`, returning empty content
and no tool call. Each such turn used to cost a continuation nudge, and with a
4096-token budget it happened constantly.

Two changes fixed it:

1. `reasoning_effort: "none"` and `chat_template_kwargs.enable_thinking=false`
   are sent on the wire (the server's `--reasoning-budget` is a cap, not a switch).
2. The agent output budget was raised to 8192 tokens, and the prompt asks for at
   most two sentences before a tool call.

Measured effect: tool-call rate went from ~36% (with 7 nudges per run) to 100% with
zero nudges.

The same `reasoning_effort: "none"` is what a hosted reasoning model needs in order
to accept function tools at all; only the llama.cpp-only
`chat_template_kwargs` field is local. See
[Hosted OpenAI-compatible models](#hosted-openai-compatible-models-eg-gpt-6-luna).

### Weak-model progress guards
Several guards exist because a 2B model loops, echoes and regresses. They are
generic, not model-specific, and a capable model simply never trips them —
`gpt-6-luna` builds the whole project in 10 tool calls with
`loops_broken=0`, `calls_blocked=0`, `nudges=0`, `upstream_errors=0`.
They are documented under [Loop guard](#loop-guard) and
[Spec-test protection](#spec-test-protection); `checks/progress_guards.py` and
`checks/write_guard.py` regression-test them (`54 + 12` assertions).

## Supervised (foreground/background) execution

`LAB_ASYNC_TOOLS=true` (the default in `compose.yaml`) turns on the SDK's supervised
execution path and registers two lab-owned capabilities:

| Name | Kind | Purpose |
| --- | --- | --- |
| `deep_check` | tool, `background_supported=True` | multi-phase verification sweep with pauses; crosses the foreground threshold every time |
| `read-checklist` | skill, instructions-only | must be rejected for `execution_mode="background"` |

The shipped executor answers in milliseconds, so a supervisor whose foreground
threshold is never crossed would be untested. Two knobs make the boundary real:

```yaml
LAB_FOREGROUND_YIELD_SECONDS: 6    # threshold
LAB_TOOL_DELAY_SECONDS: 9          # artificial delay on matching commands
LAB_TOOL_DELAY_MATCH: pytest
LAB_FAKE_DELAY_SECONDS: 20         # per-phase pause inside deep_check
```

`harness/async_tools.py::wrap_executor` sleeps *before* dispatching a matching
command, so the work itself is unchanged and only the latency is synthetic. The
result: a `pytest` call now genuinely crosses the threshold, is answered with a job
envelope, and the run pauses with `awaiting_background_jobs` until the job completes.

### What the report proves

`async_jobs_used`, `async_jobs_terminal`, `async_results_retrieved`,
`async_background_exercised`, `async_delivery_observed`, `async_no_orphaned_jobs`.

Measured on a luna run (`20261107-033438-f273`, 622 s, 70 tool calls):

| Metric | Value |
| --- | --- |
| jobs | 70 (`completed` 65, `failed` 5) |
| uncertain / queued / still running | 0 / 0 / 0 |
| unretrieved | 0 |
| automatic background deliveries | 48 |
| domain failures | 0 |
| task verdict | `task_ok=true`, 17/17 spec tests, `task_complete` accepted |

An earlier run of the same configuration (`20261107-025805-f646`, 372 s) recorded 40
jobs with 8 explicit `foreground_wait_exceeded` handoffs, which is the path that only
triggers when a call crosses the 6-second threshold.

`deep_check` itself is optional for the model: the handoff path is exercised by the
deliberate delay, not by model cooperation, so the experiment is reproducible with any
model — including one that never chooses `execution_mode="background"` on its own.

### Chaos and lifecycle probes

`chaos.py` runs live experiments against the real stack. Each one asserts an invariant
that depends on a process boundary, so it cannot live in a unit test:

```powershell
python chaos.py all          # crash + cancel + retention (12 assertions)
python chaos.py crash        # expired ownership -> uncertain, never replayed
python chaos.py cancel       # queued cancellation is immediate and certain
python chaos.py retention    # dry-run vs real cleanup, archive vs purge
```

Measured on the lab stack: **12/12**. The load-bearing assertions:

| Scenario | Assertion |
| --- | --- |
| crash | a started attempt becomes `uncertain`, `attempts` stays 1 (no replay) |
| crash | `side_effects_certain` is false and the job is not cleanup-eligible |
| cancel | a queued job reaches `cancelled` with `cancellation=confirmed` |
| retention | `--dry-run` never mutates and reports `not_retrieved` for unread work |
| retention | an archived row survives until its archive window elapses |

Probes execute their SDK code **inside** the lab network (`docker compose run --rm
runner`), because the host has neither the lab's secrets nor necessarily the same
PostgreSQL on port 5432.

### Bugs this experiment found

1. **Byte-vs-character coverage.** Delivery ranges are character offsets, but the
   completeness check compared them with UTF-8 `result_bytes`. Any result containing
   multi-byte characters (arrows, box drawing) stayed `unretrieved` forever. Fixed to
   compare character lengths.
2. **Foreground results were never acknowledged.** A foreground result travels in its
   own tool reply, so nothing called `acknowledge_retrieval`, and the report counted
   every completed call as unread work. Fixed by acknowledging the full range once the
   tool reply commits.
3. **Invalid PostgreSQL for the wakeup query.** `retry_at <= X if sqlite else Y` is a
   Python conditional expression, so PostgreSQL received a bare numeric expression as
   an `AND` operand and rejected every scheduler iteration (`DatatypeMismatch`). SQLite
   was fine, which is why the deterministic suite missed it. Fixed, and
   `tests/integration/test_live_services.py::test_postgres_supervised_execution_persistence`
   now exercises that query against real PostgreSQL.
4. **Acknowledge-then-resume lost wakeups.** The scheduler marked work handled before
   the resume ran, so a `ConversationBusy` (a live runner holding the lease — the exact
   case the scheduler exists for) silently dropped the completion. Now it resumes first
   and defers on failure.
5. **Env-only processes disagreed about the memory profile.** `SDKConfig.from_env()`
   ignored `chunk_chars`/`overlap_chars` and the retention windows, so an operational
   CLI computed a different index fingerprint and a different cleanup policy than the
   service. Both are now environment-driven.
6. **Materialization and its delivery links were two transactions.** A reader could
   observe a delivered payload with no `async_job_deliveries` row, so it could neither
   deduplicate nor prove retrieval for it. Found by a flaky notification assertion that
   was reproduced with a probe rather than fixed by retrying the test. Both now commit
   through `append_delivery_message`.
7. **A new wakeup could be hidden by an older deferral.** A revision bump left
   `retry_at` in the future, so a completion that landed while a run was still live was
   invisible for a full retry interval — indistinguishable from a lost wakeup. Bumping
   now clears the delay, and pausing re-arms the row.
8. **`manual` delivery deadlocked in `paused`.** The pause check counted terminal but
   unretrieved work as outstanding, so every resume landed back on the same draft and
   no model turn ever ran. The draft is now consumed on resume.
9. **A page read acknowledged the whole payload.** `get_background_job` acknowledged
   `0..len(result)` after returning only the first page, marking unread text as
   retrieved and making it purge-eligible. It now acknowledges the returned range only.
10. **Delivery and the pause check observed different moments.** A job could finish
    between "nothing to deliver yet" and "nothing in flight", completing a run whose
    result the model had never been shown. The boundary is retried once before
    completing.

The first five were invisible to unit tests and obvious in a live run. Items 6–10 were
found by treating an intermittent test failure as a product bug and driving it to a
deterministic reproduction — an intermittent failure is a scheduling bug report.

### What the 2026-11-07 audit added

A structured audit of the supervised-execution lifecycle found further lifecycle
defects that unit tests could not see, because SQLite serializes writes and the tests
never exercised the failure boundaries. Each is now pinned by a regression test in
`tests/test_async_hardening.py`:

11. **Oversized results were replaced by a truncated copy.** `trim_job_result` ran
    after the terminal commit and kept only `max_result_bytes`, so a background
    result's tail existed nowhere: the transcript had never received the full text.
    The operational copy is now authoritative and never trimmed; growth is bounded by
    refusing admission at `max_retained_result_bytes`.
12. **Cancellation was confirmed without telling the backend.** `cancel_job` set a
    local token, `_invoke_adapter` raised `JobCancelled`, and the job was stored as
    `cancelled` — while `adapter.cancel()` had never been called and the process was
    still alive. A false assurance that external work stopped is worse than a delayed
    cancellation, so the backend is now invoked and its termination observed.
13. **A new user message was answered with someone else's result.** A scheduler resume
    racing a host `run(conversation, new_message)` returned the scheduler's result and
    silently dropped the new text. Only an equivalent `resume()` may join now.
14. **The execution deadline subtracted incompatible clocks.** `deadline_at` is a
    database epoch timestamp; supervision subtracted `time.monotonic()`, producing an
    enormous timeout. A 0.12 s deadline let a 0.32 s handler finish. One clock domain
    is now used, and the budget starts at dispatch rather than at registration.
15. **Job leases expired while the job was alive.** `job_heartbeat` had no caller, so
    a second SDK instance classified running work as abandoned. A heartbeat/control
    task now renews only the current generation and observes cross-process
    cancellation.
16. **Terminal writes were not fenced.** The `generation` column was written but never
    checked, so an expired attempt could overwrite a successor's outcome. A claim token
    `(owner, claim_generation)` now gates every terminal, progress, and lease write.
17. **Wakeup revisions could be lost.** `_bump_work` read then wrote a literal `+1`,
    which loses a concurrent completion on PostgreSQL. The increment is now in SQL, and
    acknowledge/defer require the claim generation.
18. **Retrieval coverage used endpoints, not a union.** Acknowledging `[0,1)` and
    `[9,10)` marked ten characters read. Coverage is now a contiguous union from zero
    for the current revision, excluding notices and older revisions.
19. **A preview acknowledged the entire result.** Automatic delivery truncated the
    body but acknowledged `len(result)`, making the unread tail purge-eligible.
20. **Backend verdicts were flattened.** An adapter's `uncertain` became `failed` with
    `side_effects_certain=True`. A typed outcome now preserves state and certainty.
21. **Shutdown could hang forever.** After the grace period `close()` awaited an
    unbounded gather, so a handler that suppresses cancellation blocked the process.
    Every stage is now bounded.
22. **The subprocess reference adapter could deadlock on its own pipe.** Output was
    read only after exit, so a chatty child filled the buffer and never exited. Output
    is now drained concurrently into a bounded buffer.
23. **Hidden tools were executable.** Schema exposure was not an allowlist: a
    `cleanup_background_jobs` call was accepted even with cleanup disabled. The
    effective registry is now enforced before a tool is marked running.
24. **Foreground-only tools were promoted to background.** The capability flag was
    only checked for an explicit background request, so a foreground-only handler
    still handed off. Capability now travels with the dispatch.
25. **An uncertain job was re-delivered every boundary.** It can never become a
    retrieved result, so the loop burned model turns until the step limit.
26. **Cursors lost precision and crashed on malformed input.** A six-decimal float
    skipped or repeated rows; `NaN|`/`Infinity|` raised into the run. Cursors are now
    versioned, validated, and never raise.
27. **Notices linked jobs they did not name.** Omitted jobs were recorded as notified
    and then never named again.
28. **Purge could erase an owed event.** Outbox rows had no publisher and were deleted
    with the job. Publication is now a real sweep that purge respects.
29. **Registration accepted impossible tools.** A handler was required even for an
    adapter-only tool, and provider-incompatible names were accepted.

Items 11–29 are permanent regression tests, and the two PostgreSQL-only ones run in
the lab network against the real database, where the fencing and claim races are
observable at all.

### Two defects the live run found that the audit could not

30. **The controller inside `ToolContext` broke every executor callback.** Making the
    context carry the live `AsyncJobController` meant `json.dumps(context)` raised
    `TypeError: Object of type AsyncJobController is not JSON serializable`, and every
    job failed. `ToolContext` is application data that hosts log and transmit; it must
    stay plain. The controller is now an **optional third callback parameter**: a
    callback that declares one receives it, everything else is unchanged.
31. **A looping model was prompted forever.** 518 continuation prompts in a single run,
    because each unusable (`length`, empty) response appended a reminder and asked
    again. Consecutive unusable responses are now bounded by
    `agent.max_stalled_responses`, after which the run pauses with reason
    `model_stalled` for the host to inspect.

Both were only visible in a live run with a real model: one needed an application that
serializes the context, the other needed a model that repeats itself.

### The history-search variant (`--no-history-search`)

`LAB_HISTORY_SEARCH=false` (or `live.py up --no-history-search`) runs the same shop
task with the per-conversation retrieval opt-out: no chunking, no BM25, no embedding
jobs, and `search_history`/`read_history` absent from the model's surface. Running it
exposed two defects that the always-on configuration could not:

32. **One empty `stop` response destroyed a 30-step run.** A hosted endpoint
    occasionally returns `finish_reason="stop"` with no content and no tool calls. That
    was treated as a protocol violation and failed the whole run. It is now
    bounded-retried like a truncated response, and only repeated unusable responses
    pause the run (`model_stalled`).
33. **A deferred wakeup could be stranded for a full lease.** `defer_work` bundled
    "release the claim" and "set a retry delay" into one conditional update. When a
    newer revision arrived the predicate failed and *neither* happened, so the row
    stayed claimed for the whole lease — up to a minute of apparent lost wakeup. The
    claim is now always released; only the delay is generation-guarded.

The variant's own verification is the absence of work: `no_history_index_built`,
`no_embedding_jobs`, and `history_tools_absent` are `required`, so a run that quietly
indexed anyway would fail rather than pass.

34. **An empty `length` turn was diagnosed as truncation when it was not.** The gateway
    answers on the model's behalf when the model emits no tool call: it returns
    `content=""`, `finish_reason="length"`, usage zeros, and relies on the SDK's
    continuation path. The SDK counted those as truncated responses, so a *healthy* run
    paused after three nudges with `output_budget_exhausted`. The two shapes are now
    separated by evidence: only an endpoint that *reports* spending the budget
    (`completion_tokens` at `max_output_tokens`) counts as output-budget exhaustion and
    uses the tighter bound; an unreported empty `length` stays on the generic
    `model_stalled` path. Tests cover both, plus the lab-side fix below.
35. **The loop guard manufactured the stall it was meant to prevent.** It refused the
    model's third `wc -l shop/*.py ...`, redirected it into a directive it never
    followed, and the model then returned empty `stop` turns until the SDK paused.
    Repeating a read is harmless and is how a model re-checks its own edit, so
    read-only inspection rounds (`wc/ls/find/grep/head/tail/cat/sed/…` with no output
    redirect) are never refused and get exactly one redirect if the streak is long. The
    counter `inspection_loops_broken` makes those redirects visible.
36. **The task text and the grader disagreed, so an honest model refused to finish.** Run
    `20261107-211353-128e` built the whole shop, passed 17/17 tests and `--self-test`,
    then answered "I still need to complete the required `deep_check` before I can
    declare the task finished" **forty times** without ever calling a tool. `TASK.md`
    called one completed `deep_check` part of the definition of done; the verification
    treats it as optional. The model behaved correctly and the run failed anyway. The
    task text now says plainly that `deep_check` is an optional extra and that finishing
    depends on the tests plus `--self-test` — and that the completion notes must state
    whether it was run.
37. **A green suite with a narrating model got "run the tests" nudges.** The
    green-suite push toward `task_complete` only existed on the tool-call path, so a
    model that stopped calling tools while every test passed was nudged back into the
    loop it was stuck in. That path now receives a completion directive, bounded by
    `completion_prompt_turns` because it does not consume the `nudges` budget.
38. **`jobs cleanup --dry-run` hid the rows an operator most needs named.** The dry run
    asked for "eligible" rows and then explained why each was blocked, but the query
    itself required `retrieved_at <= cutoff`, and that comparison is false for NULL. A
    job that had never been retrieved produced `{"archived": [], "skipped": []}` — no
    output at all, which reads as "nothing to do". The dry run now classifies *every*
    terminal unarchived job (`include_blocked=True`) and reports `not_retrieved`,
    `stale_retrieval`, or `no_permanent_copy`.
39. **The retention chaos probe was failing for a bad reason.** Its seeded job had no
    `transcript_message_id` and `retrieved_revision = 0`, so it was never archivable:
    the scenario named "archive requires retrieval" could not reach the archive step at
    all. The seed now inserts the message its `transcript_message_id` points at (a
    composite foreign key, not a bare integer) and sets the revisions consistently, so
    failure 38 and 39 are now separately observable — the dry run names the blocker, and
    the real sweep archives once the row is genuinely eligible.

**Final variant result.** `20261107-212518-ef1c`, `--no-history-search`, 16k output
tokens, 134 s: `status=passed task_ok=true`, all five opt-out checks green
(`history_search_disabled`, `no_history_index_built`, `no_embedding_jobs`,
`history_tools_absent`, `indexing_skipped_event_observed`), plus `required_files_present`,
`implementation_markers`, `smoke_test`, and `async_results_retrieved`. The remaining
non-ok entries are the `task_complete`-mode compaction warnings, which that mode does not
require by design.


## Resume on step-limit pauses

A 200-step limit pauses a long build rather than finishing it. The runner now calls
`AgentSDK.resume()` up to `LAB_MAX_RESUMES` times, so the run continues instead of
reporting a premature pause.

## Real token counting (using the full context window)

The SDK's default `ConservativeTokenCounter` measures serialized UTF-8 **bytes**. A
`context_window` of 65536 therefore compacts at roughly 12–16k real tokens — about
an eighth of what MiniCPM5-2B holds. That is what caused **135 compactions in a
single run**, not model weakness.

The lab now installs a `ServerTokenCounter` (`harness/token_counter.py`) that asks
the chat server to render the conversation with its own chat template
(`/apply-template`) and then tokenize it (`/tokenize`). Measured on the same
messages: **797 exact tokens vs 3160 at the byte estimate**.

| Setting | Before | Now |
| --- | --- | --- |
| `MODEL_CONTEXT_WINDOW` | 65536 (bytes ≈ 12k tokens) | **131072** (the model's trained max) |
| Counter | byte estimate | server chat-template + tokenizer |
| `LAB_MAX_TOOL_CONTEXT_CHARS` | 6000 | 12000 (real tokens, so this is affordable) |

Both GPU servers fit comfortably: chat ~7 GB (weights + f16 KV at 131072), embeddings
~0.2 GB, against 16 GB of VRAM.

If the tokenizer endpoint is unreachable the counter falls back to the byte estimate
and records `tokenizer_ready source=byte-fallback` in the event stream, so the
regression is visible rather than silent.

In `task_complete` mode the compaction count is no longer a required check: the
pass criterion is that the agent finishes the project. Compaction correctness stays
required whenever it *does* happen (paired events, committed summaries, intact chain).

## Recommended sequence

1. **Control run (fast, deterministic).** Validates the whole harness and leaves a
   complete shop in `/workspace`:

   ```powershell
   python launch.py up --model-mode scripted --summary-mode deterministic
   ```

2. **Real-model run (slower).** Uses MiniCPM5-2B, with the deterministic plan only
   as a transparent fallback when the small model does not emit a tool call:

   ```powershell
   python launch.py up --model-mode guided
   ```

   The lab's required checks (compaction, summary chain, transcript integrity,
   cancellation, Qdrant) pass independently of whether the 2B model finishes the
   shop. The report shows `task_ok` separately; a small model may stop mid-build
   after the second compaction.

## What it proves

- The autonomous tool loop survives repeated foreground compaction.
- Each compaction is `started → history indexed → summary committed → completed`.
- The original transcript stays permanent; `summary_until` and the summary chain
  advance correctly.
- No tool call is left half-executed, no tool result is orphaned, and no event IDs
  are missing.
- A forced cancellation after the second compaction exits cleanly as `cancelled`.
- The workspace is still usable after the agent stops.

The dashboard shows the event stream, the live project tree, file previews, the
latest handoff summary, and the pass/fail verification table in real time.

## Architecture

```mermaid
flowchart LR
    UI[dashboard :adaptive] -->|read-only| DATA[(data/runs)]
    UI -->|stop.json| DATA
    RUNNER[agent runner] -->|SDK| PG[(PostgreSQL)]
    RUNNER --> QD[(Qdrant)]
    RUNNER -->|tool callbacks| EXEC[executor]
    RUNNER -->|chat + embeddings| GW[model gateway]
    GW -->|proxy| LLM[llama.cpp / MiniCPM5-2B]
    EXEC -->|commands| WS[(workspace)]
    RUNNER -->|events JSONL| DATA
    UI -->|tree + preview| WS
```

The SDK itself only exposes `run_command` and `execute_skill` as application
callbacks. The lab implements those callbacks through the executor container.

## Quick start (Windows)

1. Start the local model described in
   [`install-and-start-local-minicpm5-2b.bat`](../install-and-start-local-minicpm5-2b.bat):

   ```bat
   install-and-start-local-minicpm5-2b.bat
   ```

   The script serves `minicpm5-2b-local` at `http://127.0.0.1:8080/v1`.

2. Start the lab. The launcher finds a free port for the dashboard and writes a
   per-run env file:

   ```powershell
   cd local-test-lab
   python launch.py up --model-mode guided
   ```

   Or with the PowerShell wrapper:

   ```powershell
   .\launch.ps1 up --model-mode guided
   ```

3. Open the URL printed by the launcher (it also opens a browser by default).

4. The runner seeds `/workspace`, starts the agent, and cancels it automatically
   after the second `compaction_completed` event. The right-hand panel turns from
   “in progress” to a verification result. The JSON report is saved under
   `data/runs/<run-id>/report.json`.

### No local model? Use the deterministic plan

```powershell
python launch.py up --model-mode scripted
```

This still runs the real SDK, real PostgreSQL, real Qdrant, real compaction, real
summaries, and real executor commands. Only the chat responses come from the
deterministic plan instead of the local model. It is the fastest way to validate
the harness and is what you should use in CI.

### Want the local model to be mandatory?

```powershell
python launch.py up --model-mode local
```

`local` refuses to start if `http://127.0.0.1:8080/v1/models` is unreachable and
returns upstream errors to the SDK instead of falling back.

## Completion protocol (task_complete + continuation nudges)

A small local model often stops with a plain text answer long before the project
is finished. Two lab mechanisms keep the run honest without changing the SDK.

### 1. `task_complete` tool

The gateway injects one extra tool into the **upstream** request only:

```json
{"name": "task_complete", "parameters": {"notes": "what you implemented and verified"}}
```

The SDK still sees exactly its four documented tools. When the model calls
`task_complete`, the gateway rewrites that call into
`execute_skill({"skill": "task_complete", ...})`, so it passes the SDK's strict
argument validation unchanged.

The executor then **re-runs the real verification** (`pytest` + `--self-test`) and
returns one of:

- `TASK_COMPLETE_OK` — verification passed; the runner records acceptance.
- `TASK_COMPLETE_FAIL` — verification failed; the claim is rejected and the run
  continues. A model cannot end the run just by saying it is done.

### 2. Automatic continuation nudge

The SDK ends a run when an assistant message has no tool calls. Rather than accept
that, the gateway converts a premature stop into one legal tool round:

```text
assistant -> execute_skill({"skill": "continue_task"})
tool      -> "NOT FINISHED. Keep working... call the `task_complete` tool when done."
```

The model therefore receives the same instruction an extra user prompt would give,
while the transcript stays valid (every tool call keeps a matching result). Nudges
are capped by `LAB_MAX_NUDGES` (default 40) and counted in the report. Once a
completion claim has been **accepted**, nudging stops so the agent can write its
final handoff and the run can end.

### Stop modes

| `LAB_STOP_MODE` | Behaviour |
| --- | --- |
| `task_complete` (default) | Run until the model's completion claim passes verification (or wall clock / manual stop). Compactions are observed, not a stop condition. |
| `compactions` | Original behaviour: cancel after N compactions, to measure compaction in isolation. |

After an accepted completion the runner allows `LAB_TASK_COMPLETE_GRACE_SECONDS`
(default 120) for the final handoff, then cancels if the model keeps going.

### Diagnosing summary fallbacks

The gateway now records **why** it rejected a local handoff instead of only a
counter: `too_long(N>max)`, `missing_summary_block`, `sections:...`,
`finish_reason=length`. The reason appears in `/stats`, the report check
`model_fallbacks`, and the dashboard warning banner.

## Modes

| Setting | Values | Meaning |
| --- | --- | --- |
| `--model-mode` | `guided` (default) | Use the local model. If it returns no usable tool call, the gateway issues a continuation nudge. The deterministic plan is **not** injected into live-model runs unless `LAB_PLAN_FALLBACK=true`. |
| | `local` | Strict pass-through. No plan fallback. |
| | `scripted` | No local model. Deterministic inspect → write → test plan. |
| `--summary-mode` | `local-fallback` (default) | Ask the local model first; if its handoff is invalid, use a deterministic 8-section summary so compaction can commit. |
| | `local` | Local model only. Invalid summaries fail compaction. |
| | `deterministic` | Always use the deterministic summary. |

The gateway is transparent: `/stats` and the report include
`guided_fallbacks`, `summary_local_ok`, `summary_fallback`, and
`upstream_errors`.

## Ports

The launcher never assumes a free port:

- The dashboard binds a **free host port** selected at launch time.
- PostgreSQL, Qdrant, the gateway, and the executor are **not published** on the
  host, so they cannot collide with an existing 5432/6333.
- Pass `--ui-port 9000` to pin the dashboard if you need to.

The model upstream is the one fixed external endpoint (`8080` by default). Use
`--model-url` if your llama.cpp server listens elsewhere:

```powershell
python launch.py up --model-url http://127.0.0.1:9090/v1
```

`127.0.0.1`/`localhost` model URLs are rewritten to
`host.docker.internal` for the gateway container. On Linux, bind llama.cpp to
`0.0.0.0` (not only loopback) so the container can reach it.

## Lifecycle

```text
seed workspace
  → AgentSDK migrations + Qdrant profile
  → agent run (inspect, write, pytest, self-test)
  → compaction #1..#N (index prefix → summarize → commit)
  → model answers without a tool call too early
      → gateway issues continue_task nudge → agent resumes
  → model calls task_complete
      → executor re-runs verification
          fail → TASK_COMPLETE_FAIL → agent keeps working
          pass → TASK_COMPLETE_OK
  → agent prints its final handoff → SDK completes the run
  → runner drains events, smoke test, verification report + UI update
```

With `--stop-mode compactions` the flow is instead: cancel right after the Nth
`compaction_completed` event, which is what isolates compaction behaviour.

The stop is deliberately a **task cancellation**, not a database edit or a
container kill, so it exercises the SDK's real cancellation path. `docker compose
stop runner` also sends SIGTERM and triggers the same graceful stop.

### Tuning the trigger

The default config uses half of MiniCPM5's 131k window and is designed to produce
several meaningful inspect/edit/test rounds before compacting. For a faster run,
use `--context-window 32768` (the earlier tuning value); it compacts sooner but may
stop before the scripted plan has written every file:

| Variable | Default | Effect |
| --- | --- | --- |
| `MODEL_CONTEXT_WINDOW` | `65536` | Context budget used by the SDK's conservative byte counter |
| `MODEL_OUTPUT_TOKENS` | `4096` | Generation reserve |
| `SUMMARY_OUTPUT_TOKENS` | `4096` | Summary reserve |
| `MODEL_SAFETY_TOKENS` | `1024` | Safety margin |
| `COMPACTION_RATIO` | `0.72` | Compact at 72% of the remaining input budget |
| `LAB_STOP_AFTER_COMPACTIONS` | `2` | Target compaction count (required only in `compactions` mode) |
| `LAB_STOP_MODE` | `task_complete` | `task_complete` or `compactions` |
| `LAB_MAX_TOOL_CALLS` | `4` | Per-response tool-call limit, shared by the SDK and the gateway clamp |
| `LAB_MAX_TOOL_CONTEXT_CHARS` | `6000` | Tool-result preview size used in the prompt and token count |
| `LAB_MAX_NUDGES` | `40` | Continuation nudge cap |
| `LAB_PLAN_FALLBACK` | `false` | Inject deterministic plan steps into a live-model run |
| `LAB_TASK_COMPLETE_GRACE_SECONDS` | `120` | Allowance for the final handoff after acceptance |
| `LAB_SUMMARY_MAX_CHARS` | `6000` | Reject an over-long local summary and use the compact deterministic handoff |

The SDK's default counter counts serialized UTF-8 bytes, not model tokens, so the
real trigger is conservative. Do not “fix” this with a characters/4 estimate; use
the real tokenizer in production (`HuggingFaceTokenCounter`).

### Interrupted tool recovery

If the cancellation lands while a `run_command` is in flight, the SDK correctly
marks the external action **uncertain** instead of retrying it. The runner then uses
the SDK's documented host recovery path:

1. ask the executor for the durable result under the tool's idempotency key;
2. if confirmed, call `AgentSDK.resolve_tool(...)` with that result;
3. otherwise record a non-execution error result and tell the agent to inspect the
   workspace before retrying.

That is why the report can still show every tool round paired after a forced stop.

## What the report checks

**Required** (fails the lab):

- `compaction_completed >= stop_after`
- every `compaction_started` is accounted for and `compaction_failed == 0`
- committed summaries equal completed compactions
- summary `previous_id` chain is intact
- `conversation.summary_until` and `summary_id` point at the newest summary
- transcript message IDs are contiguous
- every tool call round has matching tool results (active and full transcript)
- no `failed`/`needs_recovery` event
- event IDs are contiguous
- BM25 lexical chunks are present in Qdrant
- a clean forced stop (`cancelled`) or a completion after the target

**Task** (reported separately, does not fail the compaction lab):

- required shop files exist
- implementation markers (`/api/checkout`, cart, pricing constants, etc.)
- `python -m pytest -q shop/tests` and `python shop/server.py --self-test`
  both exit 0

**Warnings** (informational): dense embeddings still pending, summarization
fallback attempts, guided plan fallbacks, paused run, uncertain tools, embedding
dead letters.

## Files

```
local-test-lab/
  run-live-minicpm.bat                 one-click real-model run (live)
  live.py                              model ensure/reuse + stack + log streaming
  launch.py / launch.ps1 / launch.sh   adaptive-port launcher
  compose.yaml                         postgres + qdrant + gateway + executor + runner + UI
  Dockerfile.lab                       lab image (SDK + FastAPI + pytest)
  harness/
    runner.py                          seeds, runs, stops, verifies
    model_gateway.py                   OpenAI-compatible proxy + hash embeddings + fallbacks
    executor_service.py                application-owned run_command / execute_skill
    ui_service.py                      dashboard API
    verification.py                    pass/fail checks + markdown report
    scripted_plan.py                   long deterministic plan
  ui/                                  no-build dashboard
  scenario/
    TASK.md                            the user message
    seed/                              deliberately incomplete shop
    solution/                          files the scripted plan writes
    skills/                            skill instructions + executor manifest
  workspace/                           live project tree (gitignored)
  data/                                events, logs, reports, idempotency (gitignored)
```

## Useful commands

```powershell
python launch.py up --model-mode guided
python launch.py status
python launch.py logs runner
python launch.py logs model-gateway
python launch.py down
python launch.py purge        # also deletes volumes, workspace, and run data
```

Inspect the transcript directly:

```powershell
docker compose -f compose.yaml --env-file .env.generated exec postgres `
  psql -U agent -d agent -c "select id, status, summary_until, summary_id from conversations;"
docker compose -f compose.yaml --env-file .env.generated exec postgres `
  psql -U agent -d agent -c "select through_id, length(text), created_at from summaries order by through_id;"
```

The UI’s “Raw runner log” disclosure tails `data/runs/<run-id>/runner.log`. The SDK
event log is `sdk.log`; the dashboard’s machine-readable stream is
`events.jsonl`.

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `local model upstream unavailable` | Start the `.bat` first, or use `--model-mode guided`/`scripted`. |
| No compaction happened | The run finished before the byte budget was crossed. Use `--context-window 16384` (with smaller output reserves) or `scripted` mode. |
| Both summarization modes failed | Use `--summary-mode local-fallback`; check `summary_attempts` and `sdk.log` in the report. The gateway caps local summaries at `LAB_SUMMARY_MAX_CHARS` and falls back to a compact deterministic handoff. |
| Report says `task_ok=false` in `local` mode | The 2B model did not finish the shop. Compaction checks can still pass; use `scripted` for a known-good task. |
| Dashboard port busy | Omit `--ui-port`; the launcher picks a free one. |
| Docker build is slow | First build installs the SDK and FastAPI wheels. Later runs reuse `continuum-agent-lab:local`. |
| On Linux, model unreachable | Start llama.cpp with `--host 0.0.0.0`, not `127.0.0.1`. |

## Security

This is a disposable local lab, **not a sandbox for untrusted input**:

- The executor runs shell commands from the model inside a container. It is
  confined to the workspace and its own `/data/executor` volume, but it has
  network access and no seccomp/AppArmor policy beyond Docker defaults.
- PostgreSQL and Qdrant are unauthenticated and not host-published. Do not expose
  the lab stack to other machines.
- The dashboard has no authentication and binds `127.0.0.1` only.
- The model gateway logs counts and status, not prompts or tool output.

Use a dedicated machine or an isolated Docker context for experiments.
