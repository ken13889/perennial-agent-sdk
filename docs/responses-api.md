# OpenAI-compatible Responses endpoint

Conversation operations live on `sdk.as_owner(owner_id)`. The host obtains the owner
from its authenticated session; ownership is immutable and checked on every call.
`SystemScope` is for trusted schedulers and operators and bypasses owner checks.
System creation requires `owner_id=`. Host callbacks receive the stored `owner_id`.


An **optional inbound adapter** around Continuum: `continuum_agent.responses`. It is a plain
ASGI application — no new dependency, no bundled server — and importing `AgentSDK` never loads
it. It does not replace the Chat Completions client the SDK uses to reach the model.

```python
service = ResponsesService(sdk, ResponsesConfig(models=frozenset({"continuum-local"})))
app = create_responses_app(service, BearerTokenAuthenticator({
    token: Principal("team-a", identity=ExecutionIdentity(agent_id="architect"))}))
# serve `app` with any ASGI server, e.g. uvicorn (see examples/orchestration/serve_responses.py)
```

```python
from openai import OpenAI
client = OpenAI(base_url="http://localhost:8000/v1", api_key="local-api-token")
first = client.responses.create(model="continuum-local", input="Inspect the project architecture.")
second = client.responses.create(model="continuum-local", previous_response_id=first.id,
                                 input="Now propose improvements.")
```

The second request continues the **same durable conversation**. The client sent only the new
input and an ID; the server restored the history, context policy and memory itself.

## Endpoints

| Endpoint | Behaviour |
| --- | --- |
| `POST /v1/responses` | Create a response (synchronous, or `background: true`). Honors `Idempotency-Key`. |
| `GET /v1/responses/{id}` | Retrieve it, durably; works after a restart. |
| `POST /v1/responses/{id}/cancel` | Cancel a `background` response. Idempotent. |

## Compatibility matrix

| Feature | Status |
| --- | --- |
| `model` | **Supported.** Must be in `ResponsesConfig.models` (and the principal's list). Selects nothing: the SDK's configured model serves the request. Unknown/unauthorized → 404 `model_not_found`. |
| `input` (string) | **Supported.** |
| Request body size | `ResponsesConfig.max_body_bytes` (default 1 000 000) is applied before attachment validation. A base64 data URL is about 4/3 the file size, so the default rejects a file larger than roughly 750 KB. Raise `max_body_bytes` when you enable larger attachments; `ResponsesService` logs `responses_body_limit_too_small` at construction when the limit cannot carry one maximum-size file. |
| `input` (item list) | **Supported for user content:** `{"role":"user","content": str \| [{"type":"input_text","text":...}]}`. When attachments are enabled, `input_image` (`image_url` must be a base64 `data:` URL) and `input_file` (`file_data` must be a base64 `data:` URL) are accepted. Remote URLs → 400 `url_not_allowed`; `file_id` → 400 `unsupported_file_reference`; invalid base64 → 400 `invalid_base64`. System / developer / assistant roles → 400 `unsupported_role`; other parts → 400 `unsupported_content_type`. |
| `previous_response_id` | **Supported**, linear only. See lineage below. |
| `background` | **Supported.** Returns `queued`; the run continues without the connection. |
| `metadata` | **Supported** (≤16 string pairs; keys ≤64, values ≤512), stored and echoed. |
| `store` | `true` only. Responses are always stored (400 otherwise). |
| `instructions` | **Refused** (400) by default; `ResponsesConfig(instructions="ignore")` drops them. The agent's instructions always come from its trusted profile, never from a client. |
| `tools`, `tool_choice`, `parallel_tool_calls`, `max_tool_calls` | **Refused.** A client cannot add tools; the platform configures them. |
| `stream: true` | **Not supported (400 `unsupported_stream`).** See *Streaming*. |
| `temperature`, `top_p`, `max_output_tokens`, `reasoning`, `text`, `truncation`, `include`, `conversation`, `prompt`, `service_tier`, `safety_identifier`, `prompt_cache_key`, `stream_options`, ... | **Refused by name** (400). Nothing is silently ignored. |
| `user` | Accepted and ignored: the caller is identified by authentication, not by this field. |
| Unknown fields | 400 `unknown_parameter`. |
| `GET` query parameters | Only `stream=false`; others are refused. |
| `DELETE`, `input_items` listing | Not implemented (404). |
| Response object | `object: "response"`, `status` ∈ `queued`, `in_progress`, `completed`, `failed`, `cancelled`; `output` holds one assistant `message` with `output_text` content; `usage` is present only when the model server reported it (provider-reported sums, never estimates). Parses with the official client. |

Errors use the OpenAI shape: `{"error": {"message", "type", "param", "code"}}`.

## Identifiers and lineage

Public IDs are opaque (`resp_` + 48 hex) and globally unique. They are **never** the
conversation-local message IDs (`1, 2, 3, ...`), and no conversation, run or message ID appears
in a response.

The `responses` table maps each ID transactionally to conversation, SDK run, `previous_response_id`,
sequence, status, input, output items, usage, error and timestamps. Lineage is **linear**,
enforced by unique constraints:

* continuing from a response that already has a continuation → 409 `conversation_fork_unsupported`;
* two clients continuing the same response concurrently → exactly one succeeds, the rest get 409
  (the database arbitrates; history is never mutated by the loser);
* continuing a response that is not `completed` (still running, failed, cancelled) → 409
  `previous_response_not_completed`;
* continuing while the conversation has another unfinished run → 409 `conversation_busy`; the
  refused attempt leaves nothing behind, so retrying works.

## Background and durability

A response is created `queued`, its run is created durably (`enqueue`, with the response ID as the
run's request ID), and a task owned by the **service** — not the HTTP call — drives it. A
disconnected client changes nothing; `GET` shows `in_progress` and then the terminal response.
`ResponsesService.start()` (run by the ASGI lifespan) re-drives any response left unfinished by a
crash, and a crash between creating the response and its run is repaired idempotently.

**Server crash.** If the whole server process is killed, the restarted server re-drives the unfinished response itself. A killed server's conversation lease lasts until its TTL (`AgentConfig.lease_ttl`, default 90 s), so the restarted server retries every `ResponsesConfig.busy_retry_seconds` (default 1 s) until it can take the run over, or the response finishes elsewhere; the response reads `in_progress` meanwhile. Tested by killing a real server process mid-model-call and mid-tool-wait (`tests/test_responses_crash.py`): the prompt is not duplicated, the tool is not dispatched again, and an `Idempotency-Key` retry returns the same response.

Progress made by *anyone* is reflected: if a run is `waiting_tool` and your scheduler later
submits the result and resumes it with the SDK directly, the next `GET` derives `completed` from the
run. Background Responses execution and detached background **tool** execution are separate
concepts and are modelled separately.

**Paused for host action.** A run can pause for a reason the SDK will not resolve by itself. The
response is then **not** terminal: it keeps `status: "in_progress"` and reports the reason in
`incomplete_details.reason` (a deliberate extension — the field exists in the Responses schema, but
OpenAI only populates it for `incomplete` responses). The possible reasons are
`context_configuration_required`, `step_limit`, `output_budget_exhausted`, `model_stalled`,
`awaiting_result_read` and `awaiting_reconciliation`; a run in `needs_recovery` or `failed` is
reported the same way, with the run's stored reason or the state name. `awaiting_background_jobs`
is not reported, because the scheduler resumes it. The reason is derived from the run on every
`GET` and never stored, so once the host resolves the pause and the run finishes (on any worker) the
response completes normally and `incomplete_details` returns to `null`.

If the run itself fails (model error, unrecoverable tool outcome) the response becomes a terminal
`failed` with a generic `server_error` — no provider or stack details. Cancellation of a live
response requests the SDK cancellation (`docs/lifecycle.md`) and waits up to `cancel_wait_seconds`;
a response whose model call is in flight reaches `cancelled` as soon as that call returns.

## Streaming

**Not implemented, deliberately.** The SDK's model client is non-streaming (`complete()` returns a
whole `Completion`) and the agent loop commits a message only after it is whole. A faithful
Responses event stream needs token deltas, and fabricating deltas from a finished answer would
misrepresent timing and partial output. Requests with `stream: true` therefore return a clear 400.
This is a separate follow-up phase: it needs a streaming `ChatModel` protocol, partial-message
semantics in the transcript, and SSE framing; background + polling is the supported alternative.

## Security

* **Authentication is mandatory** — `create_responses_app` requires an `Authenticator`; there is no
  open mode. `BearerTokenAuthenticator` compares SHA-256 digests in constant time and never logs or
  echoes tokens; bring your own for JWT/mTLS. 401 carries `WWW-Authenticate: Bearer`.
* **Everything is bound to the principal.** A response from another principal, a malformed ID and a
  missing one are indistinguishable 404s, for `GET`, `cancel` and `previous_response_id` alike. A
  principal cannot reach another's conversation.
* **Privilege is not client-controlled.** No tools, no instructions, no system/developer/assistant
  input, no model outside the allow-list. The execution identity comes from the `Principal`.
* **Private reasoning is never returned**; neither are tool calls, tool output, or credentials.
* **Limits:** request body (`max_body_bytes`, default 1 MB → 413), input size
  (`max_input_chars`, 413), JSON object required, `Content-Type: application/json` required (415).
* **Retries:** with an `Idempotency-Key` a retried request returns the original response (scoped to
  the principal); the same key with a different body is 409 `idempotency_key_reused`. Without a key a
  retry is a new request, as with OpenAI.
* Put TLS and rate limiting in front (reverse proxy); neither is the adapter's job.


Generation gates pause runs with `awaiting_generation_gate`. The pause and retry
wakeup commit atomically, including for summary requests and foreground-only
configurations. No model invocation or step is charged to a refusing hook. Manual
`scope.resume(conversation_id)` retries immediately. The Responses adapter keeps the
response non-terminal and exposes `incomplete_details.reason` while the gate is closed.
