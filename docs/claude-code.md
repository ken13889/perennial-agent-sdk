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
python -m perennial_agent.manage claude-code login     # browser sign-in, once
python -m perennial_agent.manage claude-code status    # account, plan, sign-in end
```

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
            data_dir=".perennial/claude-code",
        ),
    ),
    agent=AgentConfig(context_window=200_000),  # Perennial compacts within this
)
```

| `auth` | Credential | CLI config folder |
| --- | --- | --- |
| `login` | Claude Code's own sign-in | the default (`~/.claude`), because the sign-in lives there |
| `keyring` | the `setup-token` token, passed as `CLAUDE_CODE_OAUTH_TOKEN` | `data_dir/config`, isolated from your interactive Claude Code |
| `environment` | `CLAUDE_CODE_OAUTH_TOKEN` already in the environment | `data_dir/config` |

Every credential that would outrank the subscription is hidden from the CLI:
`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, and the cloud-provider switches. An empty
value hides an inherited one.

The endpoint accepts text input only, takes no `api_key`, and cannot be an embeddings
endpoint. Run memory on its own embeddings server, or with `MemoryConfig(enabled=False)`.

## How a conversation maps onto Claude sessions

Perennial sends its rendered context on every request, exactly as for an HTTP endpoint,
and stores every reply. A **Claude session is a cache of one segment** of that
conversation:

- **The request extends the previous one** (the last reply plus a new user message or a
  tool result): the adapter resumes the session and sends only what is new.
- **Anything else** (after Perennial's compaction, a smaller tool preview, a branch, a
  failed turn, a missing session file): it starts a new session seeded with the rendered
  context. The system prompt is passed as the session's system prompt. The summary,
  earlier turns and earlier tool calls go into the first prompt as restored record.

A small file per conversation under `data_dir/sessions/` records which session holds
which segment. It lives next to Claude's session files because both are local to this
machine. Losing either costs only one seeded request.

Claude Code deletes its own session files after `cleanupPeriodDays`. This backend sets
`cleanup_period_days` (default 3650) for the sessions it starts. A session that is gone
anyway is detected before any model call ("No conversation found") and replaced in the
same request. Each reply's `raw["claude_code"]["mode"]` records `seeded`, `resumed`,
`reseeded` or `one_shot`.

## Tools

Claude never runs a tool body. A `PreToolUse` hook **defers** every call, which ends the
Claude turn, and the adapter returns that call as an ordinary tool call. Perennial then
journals and executes it: foreground, background or pending on an external system, across
restarts. The next request resumes the session, the hook allows that one call, and the
in-process MCP handler returns Perennial's result.

Claude keeps only the **last** of several calls deferred in one turn and drops the
others. The adapter therefore reports exactly that one, and the model issues the others
in later turns. Parallel tool rounds do not happen with this backend.

Background-job deliveries reach Claude as text notices, because a session cannot accept
an assistant tool call it did not make.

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
| rate limit rejected (`RateLimitEvent` or `rate_limit` error) | `GenerationDeferred("provider_rate_limited", seconds until reset)`: the run waits durably, or fails over to the next endpoint |
| `authentication_failed` | `ProviderError` 401 naming `claude-code login` |
| `billing_error` | `ProviderError` 402 |
| prompt too long | `ProviderContextOverflow`: the usual recovery |
| `server_error` | `ProviderError` 503: transient, counts toward the circuit breaker |
| `max_tokens`, `refusal` | `finish_reason` `length`, `content_filter` |

`usage.prompt_tokens` is the real context of the last API call (input + cache reads +
cache writes), so learned budgets see the actual size. `raw["claude_code"]` keeps the
session ID, turn count, `total_cost_usd` and the latest rate-limit status, including the
weekly utilization. Thinking runs, but Claude Code returns no thinking text.

## Checking it

- `tests/test_claude_code.py` covers the behaviour offline, replaying the CLI's message
  types through the adapter's real hooks and handlers.
- `python scripts/claude_code_live.py` runs it against your subscription (default model
  `haiku`, a few cents of allowance). It covers:
  - a deferred tool call resumed in the same session;
  - a pending tool result delivered after a process restart;
  - a deleted session file;
  - Perennial's own compaction, triggered by the calibrated counter.

  It also checks that every CLI start offered exactly the request's tools.
