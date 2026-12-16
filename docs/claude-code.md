# Claude Code backend (`api_style="claude_code"`)

Runs the Claude Code CLI as Perennial's model, signed in with **your own Claude
subscription** instead of an API key. Perennial keeps everything it owns (the permanent
transcript, its own compaction and summaries, durable tool execution, deferral). Claude
Code only generates.

## Who may use this

Anthropic's terms allow ordinary, individual use of the unmodified Claude Code binary
with your own subscription. They do not allow a product to offer Claude.ai sign-in to
others, or to route other people's requests through a subscription
([legal and compliance](https://code.claude.com/docs/en/legal-and-compliance)).

So this backend is for **your own projects on your own machine**. A deployment that
serves other people uses an API-key endpoint (`chat` or `responses`). Plan limits assume
individual use, and long autonomous runs use up the weekly allowance.

## Set up

```powershell
pip install "perennial-agent-sdk[claude-code]"   # bundles the Claude Code CLI
python -m perennial_agent.manage claude-code login     # browser sign-in for this backend, once
python -m perennial_agent.manage claude-code status    # account, plan, sign-in end
```

The backend never uses your own `~/.claude`. Its CLI runs with its own config folder,
`config_dir` (default `~/.perennial/claude-code`, one per user), which holds its
sign-in, its Claude session files and their cleanup. Your interactive Claude Code and
this backend never refresh the same sign-in or delete each other's sessions. `data_dir`
(default `.perennial/claude-code`, one per project) holds the session records, working
folders and token calibration. When the backend creates either folder it puts a
`.gitignore` in it that ignores everything, so neither the sign-in nor replies can be
committed to a project's repository. A folder that already exists is left as it is.

For unattended runs, `claude-code setup-token` creates a one-year token in the browser
and saves it in the OS credential store (Windows Credential Manager, macOS Keychain).
Then select it with `auth="keyring"`. The token never goes into Perennial's database or
logs.

```python
from perennial_agent import AgentConfig, ClaudeCodeSettings, EndpointConfig, SDKConfig

config = SDKConfig(
    model=EndpointConfig(
        api_style="claude_code",
        model="opus",                       # a Claude alias or model ID
        timeout_seconds=900,                # bounds one whole Claude turn
        claude_code=ClaudeCodeSettings(
            auth="login",                   # or "keyring" / "environment"
            effort="high",
            data_dir=".perennial/claude-code",     # per project
            config_dir="~/.perennial/claude-code", # per user: sign-in and sessions
        ),
    ),
    agent=AgentConfig(context_window=200_000),  # Perennial compacts within this
)
```

| `auth` | Credential |
| --- | --- |
| `login` | the `claude-code login` sign-in, kept in `config_dir` and refreshed by the CLI |
| `keyring` | the `setup-token` token, passed as `CLAUDE_CODE_OAUTH_TOKEN` |
| `environment` | `CLAUDE_CODE_OAUTH_TOKEN` already in the environment |

Every credential that would outrank the subscription is hidden from the CLI:
`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, and the cloud-provider switches. An empty
value hides an inherited one.

The endpoint takes no `api_key` and cannot be an embeddings endpoint. Run memory on its
own embeddings server, or with `MemoryConfig(enabled=False)`.

### Images and PDFs

Set `input_modalities=frozenset({"text", "image", "document"})` on the endpoint (and
enable `SDKConfig.attachments`) to send attachments to Claude:

- images (JPEG, PNG, GIF, WebP) become Claude `image` blocks, and `https` image URLs
  are passed as URL images;
- PDFs become `document` blocks, titled with the file name;
- anything else stays a text marker (`[image]`, `[document name]`), so the model knows
  something was there.

The prompt is sent as one streamed user message of content blocks. A seeded session
keeps earlier images and documents in place inside the restored record. A tool result
can carry images too: they reach Claude as MCP image content. A different image in the
history is a different conversation, so it seeds a new session.

## How a conversation maps onto Claude sessions

Perennial sends its rendered context on every request, exactly as for an HTTP endpoint,
and stores every reply. A **Claude session is a cache of one segment** of that
conversation:

- **The request answers the last reply's tool calls**: their results go to the CLI
  process that is still open and waiting for them (see [Tools](#tools)).
- **The request adds a user message after a finished reply**: the adapter resumes the
  session in a new process and sends only what is new.
- **Anything else** (after Perennial's compaction, a smaller tool preview, a branch, a
  failed turn, a missing session file, tool results for a process that is gone): it
  starts a new session seeded with the rendered context. The system prompt is passed as the session's system prompt. The summary,
  earlier turns and earlier tool calls go into the first prompt as restored record.

A small file per conversation under `data_dir/sessions/` records which session holds
which segment. It lives next to Claude's session files because both are local to this
machine. Losing either costs only one seeded request.

Claude Code deletes its own session files after `cleanupPeriodDays`. This backend sets
`cleanup_period_days` (default 3650) for the sessions it starts. A session that is gone
anyway is detected before any model call ("No conversation found") and replaced in the
same request. Each reply's `raw["claude_code"]["mode"]` records `seeded`, `continued`,
`resumed`, `reseeded` or `one_shot`.

## Tools

Claude never runs a tool body. Each request reads **one model reply** from the CLI. A
reply that calls tools is returned with all its calls, and its CLI process stays open:

1. The CLI streams the reply. Its end (`stop_reason: tool_use`, then `message_stop`)
   marks the point where every call of the reply is known. The adapter returns them as
   ordinary tool calls, `finish_reason="tool_calls"`.
2. Claude starts running the first call. The `PreToolUse` hook allows it, and its
   in-process MCP handler waits for a result.
3. Perennial journals and executes the calls like any endpoint's: parallel-safe calls in
   one concurrent batch, a call slower than `foreground_yield_after_seconds` handed off
   to a background job (the model gets its handle and can check on it with the job
   tool), approvals and pending results durable across restarts.
4. The next request carries the results. The adapter delivers them to the waiting
   process; Claude runs the remaining calls (each handler answers at once) and writes
   the next reply, which the same request returns (`mode: "continued"`).

The process waits at most `ClaudeCodeSettings.hold_seconds` (default 300; a 320-second
wait was verified live). Only the idle CLI process is stopped; Perennial's calls and jobs
go on. Since a slow call becomes a background job after `foreground_yield_after_seconds`,
results normally return well within the hold. Results that come later (a tool pending on
a person, an approval, a restart of the Python process) find the process gone, and the
next request seeds a new session from Perennial's record instead (`mode: "reseeded"`):
nothing is lost, but that request reads the whole record without Claude's prompt cache.
`hold_seconds` has no upper bound. A longer hold keeps one CLI process (roughly 100 to
200 MB) running per waiting conversation, and only waits up to 320 seconds have been
tested live.

### Background jobs that finish later

A session cannot accept an assistant tool call it did not make. So a finished job
reaches Claude as Perennial's text notice ("Background job … finished with state …"),
never as a synthetic `background_jobs` call, and Claude reads the result with
`background_jobs` (`status`):

- finished **during another tool call**: the notice is added to that call's result
  ("[Message received while the tool ran]") and goes to the open process, in the same
  run;
- finished **while the conversation is idle**: the wake run's notice resumes Claude's
  session (`mode: "resumed"`).

### Only the request's tools

Every start of the CLI gets:

- `tools=[]`: no built-in tools (Bash, Read, Write, WebSearch, Task, ...).
- One in-process MCP server, `perennial`, built from this request's tool schemas.
  Tools appear to Claude as `mcp__perennial__<name>`.
- `strict_mcp_config=True` and `ENABLE_CLAUDEAI_MCP_SERVERS=false`. Without them, your
  account's claude.ai connectors (Google Drive, Claude Docs, ...) attach to the session,
  especially on resumed turns.
- `setting_sources=[]` (no user or project settings, CLAUDE.md, hooks, plugins or
  skills) and `permission_mode="dontAsk"`.

Enforcement:
- Each CLI start reports its tool list, and anything beyond the request's tools fails the
  generation with `ToolIsolationError`.
- A catch-all hook denies any other tool, and an attempt fails the generation the same
  way.

## Compaction

Perennial's own compaction stays primary, so its summaries, archive and history search
are unchanged. Its summary call runs as a one-shot Claude turn, with no tools and no
saved session.

After a compaction the next request no longer extends the old segment, so a new session
starts from the summary.

Claude's auto-compaction is **off**, so there is one compaction logic and it can't fire
behind Perennial's back. It is switched off with `autoCompactEnabled: false` in the
settings passed inline to each CLI process this backend starts. Your own Claude Code (its
settings files and your interactive sessions) is not changed. A request that still
overflows comes back as `ProviderContextOverflow`, and Perennial's recovery compacts.

### Counting tokens

Perennial decides when to compact from its own estimate of the request size. The default
`ConservativeTokenCounter` counts UTF-8 bytes, which is about three times Claude's
token count for English, so it would compact at a third of the real window.

When every endpoint (fallbacks and `tool_results.summary_endpoint` included) is a Claude
Code endpoint and no `token_counter` is passed to `AgentSDK`, the SDK counts with the
model's `CalibratedTokenCounter` instead:

- each successful request records the byte estimate and the prompt size Claude reported;
- the count is the byte estimate times the ratio of their sums over the last 32 requests,
  plus a 15% margin;
- the scale never goes above 1 (the byte estimate) or below 0.2;
- until a request has been observed, the count is the byte estimate;
- the samples are kept in `data_dir/calibration.json`, so a restart keeps the scale.

The CLI's own framing (tool schemas, scaffolding) is part of each reported prompt, so it
is part of the scale. A live run learned 0.41 of the byte estimate for English text.

## Limits, usage and errors

| Claude Code reports | Perennial sees |
| --- | --- |
| plan usage limit reached (`RateLimitEvent` `rejected`, or a usage-limit error) | `GenerationDeferred("provider_usage_limit")`: the run waits durably as `awaiting_usage_limit`, or fails over to the next endpoint |
| short-term `rate_limit` error | `GenerationDeferred("provider_rate_limited")`: retried with backoff |
| `authentication_failed` | `ProviderError` 401 naming `claude-code login` |
| `billing_error` | `ProviderError` 402 |
| prompt too long | `ProviderContextOverflow`: the usual recovery |
| `server_error` | `ProviderError` 503: transient, counts toward the circuit breaker |
| `max_tokens`, `refusal` | `finish_reason` `length`, `content_filter` |

### Several accounts

For **one person's own** subscriptions on their own machine (see
[who may use this](#who-may-use-this)); it needs `auth="login"`.

```powershell
python -m perennial_agent.manage claude-code add "Second plan"     # prints its ID
python -m perennial_agent.manage claude-code login --account second-plan
python -m perennial_agent.manage claude-code accounts              # limits and usage
```

`remove`, `enable` and `disable` take an ID. In Python the same is
`perennial_agent.claude_accounts.ClaudeAccounts`.

- The list is per user (`config_dir/accounts.json`). The account `default` is
  `config_dir` itself; others live under `config_dir/accounts/<id>`.
- **A conversation stays on its account**, because the prompt cache is there. It moves,
  with a new session seeded from the transcript, when that account is held, signed out,
  disabled, or reports `switch_threshold` (0.95) of a limit used while another has room.
- **A new conversation** goes to the account with the fewest requests running, then the
  most room, then the weekly limit that resets soonest.
- Spreading adds no allowance. It runs the accounts' 5-hour windows side by side.
- Usage figures are those the CLI reports with requests (`Account.usage()`): an idle
  account's are old or absent.

### Accounts page, API and notifications

```powershell
python -m perennial_agent.manage serve --accounts-only   # needs uvicorn; prints the address
```

Without `--accounts-only` it is one tab of the
[administration page](vendors.md#administration-page-and-http-api), which needs a database.
It shows each account's state, sign-in time left, usage and reset times, and can add, sign in
and out, enable, remove and retry accounts.

To build it into your own local app:

```python
from perennial_agent import AdminApp
from perennial_agent.claude_service import ClaudeAccountsService

async def send_email(notice):   # {"id", "kind", "level", "account", "message", "created_at"}
    ...

service = ClaudeAccountsService(settings, sdk=sdk, on_notification=send_email,
                                webhook_url=None)
app = AdminApp(accounts=service, token=my_token)    # ASGI; routes in admin_http's docstring
```

- **Local only by default.** The app refuses other machines and non-local host names unless
  you list `allowed_hosts`, and every API call needs `Authorization: Bearer <token>`.
- **Component.** `/perennial-admin.js` defines `<perennial-admin base="..." token="...">`.
  It fires `perennial-updated`. The API sends no CORS headers: serve the page from the same
  origin, or proxy it.
- **Sign-in** is `claude auth login`: the browser opens on the machine running the
  service, so it does not work from a browser elsewhere.
- **Notifications**: `login_expiring` (a day or less), `login_expired`,
  `all_accounts_exhausted`, `capacity_restored`, `account_exhausted`,
  `weekly_usage_high` (90%), `overage_used`, `no_enabled_account`, and, with `sdk`,
  `runs_need_attention`. Read them from `GET /api/notifications`, follow
  `GET /api/events`, or receive them in `on_notification` / `webhook_url`. Each is raised
  once while its condition lasts; a failed delivery is tried again. They are checked
  only while the service runs (`service.start()`, which the app does on ASGI startup).
  The SDK sends no email itself.

### When the plan's limit is reached

- **One hold per account, for all conversations and projects.** It is kept in the
  account's config folder, so it survives a restart. While it is in force no CLI is
  started for that account; the others are used. Runs wait only when every account is
  held.
- **Waiting runs are not forgotten.** They are `paused` with reason `awaiting_usage_limit`
  (`as_system().list_runs(reason="awaiting_usage_limit")`), and there is no give-up: with
  or without a reported reset time they keep waiting until the limit lifts.
- **Early lifting is detected.** Every `limit_probe_seconds` (900) one request is let
  through. When it succeeds the hold is removed and all waiting runs resume.
- **After a manual reset**, `await sdk.as_system().retry_usage_limited()` removes the hold
  and resumes them at once. From a shell, `python -m perennial_agent.manage claude-code
  retry [--account ID]` removes the hold, and the runs try again within
  `limit_probe_seconds`. `resume(conversation_id)` alone respects the hold.
- **Pay-as-you-go is off by default** (`allow_overage=False`). When a reply reports that
  extra usage served it, the reply is kept (it is already billed) and nothing further is
  sent until the reset, with no probes. The backend only learns this from a reply, so one
  request per limit window can still be billed: to rule out charges, also turn extra
  usage off in your Claude account.

The automatic resume needs a running SDK; after a restart see
[lifecycle](lifecycle.md#after-a-restart-or-crash).

`usage.prompt_tokens` is the real context of the reply's API call (input + cache reads +
cache writes), and `completion_tokens` its output, so learned budgets see the actual
size. `raw["claude_code"]` keeps the session and message IDs, the stop reason and the
latest rate-limit status, including the weekly utilization; a reply that ends the CLI
process also has its turn count and `total_cost_usd`. Thinking runs, but Claude Code returns no thinking text.

## Checking it

- `tests/test_claude_code.py` covers the behaviour offline, replaying the CLI's message
  types through the adapter's real hooks and handlers.
- `python scripts/claude_code_live.py` runs it against your subscription (default model
  `haiku`, a few cents of allowance). It covers:
  - a tool call answered in the same open process;
  - three calls in one reply, run as one parallel batch and answered in the same process;
  - a pending tool result delivered after a restart (a new session is seeded);
  - a deleted session file;
  - Perennial's own compaction, triggered by the calibrated counter;
  - a detached job that wakes an idle conversation, and one that finishes during
    another tool call.

  `--only 1b 5` runs only the scenarios named. It also checks that every CLI start offered exactly the request's tools.
