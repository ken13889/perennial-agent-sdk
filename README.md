# Perennial Agent SDK

A durable agent runtime for Python that you import into your own application. You supply
the model endpoint and the code that runs commands; it keeps the conversation, survives
crashes and restarts, and compacts long contexts without losing the original transcript.

## Features

- **Durable agent runs that survive crashes and restarts.** Every turn is checkpointed;
  the same request id returns the same run; a command that may have run is never retried
  blindly.
- **Async tool calls that wake the model up.** A tool can hand back a job and the model
  keeps working; the SDK tells it when the job finishes, stalls or fails, so it never
  sleeps forever or has to poll with a timeout. A call waiting on another service
  releases the worker and resumes when the result arrives.
- **Results from outside the agent.** Other services or nested child agents can complete
  a tool call later, with duplicate, conflicting and late results handled safely.
- **Human approval inside a run.** Pause before a tool call, resolve it from anywhere
  and resume where the run stopped; suspend, cancel and external signals work the same
  way ([orchestration](docs/orchestration.md), [events](docs/events.md)).
- **Compaction that keeps the original transcript.** Long conversations are summarized
  in the style of VS Code's agent ([provenance](docs/upstream.md)); the full transcript
  stays stored and open background jobs are never forgotten.
- **One timeline per conversation.** History, files, retries, forks and host-written
  turns are one durable record, with background derivations (transcript, description,
  extraction) and [realtime voice calls](docs/multimodal-conversations.md).
- **Bring your own timeline.** If your application already stores its own turns, the SDK
  answers a turn in place, accepts changing turn context and links results back to your
  records ([host runs](docs/host-runs.md)).
- **Search across conversation history.** BM25 and embedding search in Qdrant over a
  permanent PostgreSQL or SQLite transcript.
- **Files of any type, stored securely.** Images, PDFs, text and binary files, local or
  on S3, encrypted at rest and described or extracted for the model
  ([attachments](docs/attachments.md)).
- **Cold storage for old history.** Summarized turns move to sealed archive segments and
  page back transparently.
- **Any model, several at once.** OpenAI-compatible chat or responses endpoints with
  failover and Redis [admission queues](docs/admission.md); your own Claude subscription
  through the [Claude Code backend](docs/claude-code.md); multiple
  [vendors and keys](docs/vendors.md) with rotation.
- **Usage, costs and budgets.** Token totals per project, vendor, key and model; your
  own price rules; budget alerts; a local
  [administration page and HTTP API](docs/vendors.md#administration-page-and-http-api).
- **Credit and quota gates.** Generation hooks can reserve before a model call, defer a
  generation and retry when capacity returns, surviving restarts.
- **Recovery driven by your own scheduler.** List exact recovery work for runs, wakeups
  and nested child-agent tool jobs, and choose whether a failed operation is observed or
  retried ([durable recovery](docs/durable-recovery.md)).
- **In-place schema upgrades** that preserve waiting tool calls, authorizations and
  transcripts ([SDK upgrades](docs/sdk-upgrades.md)).
- **Optional extras:** an OpenAI-compatible [Responses endpoint](docs/responses-api.md)
  and [OpenTelemetry](docs/observability.md) spans and metrics.

The SDK has no built-in shell or sandbox: commands run through your code.

## Quick start

Needs Python 3.12+, Qdrant 1.20+, PostgreSQL (or a SQLite file), a chat model with
function calling and an embeddings endpoint.

```sh
cp .env.example .env                       # models, endpoints, database credentials
docker compose up -d postgres qdrant
docker compose run --build --rm init       # create the schema and the search collection
pip install '.[postgres]'
```

The commands below need those settings in the environment (see the
[guide](docs/guide.md#start-the-dependencies), including PowerShell).

```python
from perennial_agent import AgentSDK, SDKConfig, ToolContext, ToolResult

async def run_command(arguments: dict, context: ToolContext) -> ToolResult:
    result = await your_sandbox.run(arguments["command"], cwd=arguments["cwd"],
                                    timeout=arguments["timeout_seconds"],
                                    idempotency_key=context.idempotency_key)
    return ToolResult(content=result.output, is_error=result.exit_code != 0)

async def main():
    async with AgentSDK(SDKConfig.from_env(), run_command=run_command) as sdk:
        user = sdk.as_owner("user-123")    # every call is checked against the owner
        result = await user.run("project-42", "Fix the failing tests.",
                                request_id="a-stable-id-from-your-app")
        print(result.status, result.content)
```

`your_sandbox` is your service. A full example is in
[examples/imported_app.py](examples/imported_app.py).

## Use your Claude subscription

For **your own projects on your own machine**. Anthropic does not allow a product to offer
Claude sign-in to its users
([who may use this](docs/claude-code.md#who-may-use-this)).

```sh
pip install '.[claude-code,responses]'
python -m perennial_agent.manage claude-code login    # once, in your browser
python -m perennial_agent.manage serve --accounts-only    # accounts page, this machine only
```

Then use `EndpointConfig(api_style="claude_code", model="sonnet")`
([setup](docs/claude-code.md#set-up)).

![The accounts tab: state, sign-in time left, usage bars and reset times for three accounts](docs/images/admin-accounts.png)

<sub>Made-up data. Regenerate with `python scripts/screenshot_admin.py`.</sub>

- **Usage limits:** runs wait and resume by themselves; pay-as-you-go is off by default.
- **Several subscriptions of your own:** conversations are spread across them and move when
  one is exhausted. Pooling accounts may be judged as getting around usage limits.
- **Notifications:** expiring sign-in, exhausted usage and more, by polling, event stream,
  Python callback or webhook.
- **In your own app:** an [HTTP API and web component](docs/claude-code.md#accounts-page-api-and-notifications).

| To | Command or call |
| --- | --- |
| Add an account, then sign it in | `... claude-code add "Second"`, `... claude-code login --account second` |
| See limits and usage | `... claude-code accounts` |
| Retry after resetting a limit by hand | `... claude-code retry` or `await sdk.as_system().retry_usage_limited()` |
| Resume runs after a crash or restart | `await sdk.as_system().resume_unfinished()` |

`...` stands for `python -m perennial_agent.manage`. Usage figures come from requests, so
they can be old or missing. Switching between several accounts is tested only with a
simulated CLI so far.

## Usage, costs and budgets

`python -m perennial_agent.manage serve` needs the database settings above, and a
[master key](docs/vendors.md#master-key) to store API keys. It manages vendors, keys,
models, prices and budgets, and shows usage by project, vendor, key or model.

![The usage tab: tokens and estimated cost by vendor and model](docs/images/admin-usage.png)

With Docker Compose, see [running it in Docker](docs/vendors.md#docker).

## Documentation

| Document | Covers |
| --- | --- |
| [Guide](docs/guide.md) | Setup, configuration and examples in detail |
| [Vendors and keys](docs/vendors.md) | Keys, usage, prices, budgets, administration page, Docker |
| [Claude Code backend](docs/claude-code.md) | Sign-in, accounts, limits, API |
| [API](docs/api.md) | SDK, scopes, hooks and tools |
| [Architecture](docs/architecture.md), [operations](docs/operations.md) | Storage, compaction, recovery, runbook |
| [Orchestration](docs/orchestration.md), [lifecycle](docs/lifecycle.md) | External schedulers and run states |
| [Durable recovery](docs/durable-recovery.md), [host runs](docs/host-runs.md) | Recovery work, host scheduling, host timelines |
| [Notebook](docs/notebook.md), [tool suggestions](docs/suggestions.md), [tools](docs/tools.md), [events](docs/events.md), [admission](docs/admission.md) | Execution, events and signals, queues |
| [Attachments](docs/attachments.md), [multimodal conversations](docs/multimodal-conversations.md) | Files, timelines, derivations, realtime calls |
| [Schemas and upgrades](docs/sdk-upgrades.md), [Responses endpoint](docs/responses-api.md), [observability](docs/observability.md) | Upgrades, OpenAI-compatible API, OpenTelemetry |
| [Status](docs/status.md) | What has actually been verified |

Runnable examples are in [examples/](examples/).

## Development

```sh
pip install -e '.[test,dev]'
pytest -q -m "not integration"
ruff check src tests examples
mypy src/perennial_agent
```

## License

[MIT](LICENSE). The compaction prompt and strategy are derived from Microsoft's VS Code
agent (MIT); see [third-party notices](THIRD_PARTY_NOTICES.md). This is an independent
project, not affiliated with or endorsed by Microsoft or Anthropic.
