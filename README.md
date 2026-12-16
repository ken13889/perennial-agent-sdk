# Perennial Agent SDK

A durable agent runtime for Python that you import into your own application. You supply
the model endpoint and the code that runs commands; it keeps the conversation, survives
crashes and restarts, and compacts long contexts without losing the original transcript.

## Features

**Agent loop and memory**

- Tool-calling loop with built-in history, result, command and skill tools, plus your own
  registered tools, parallel tool calls and background jobs.
- Automatic context compaction, derived from VS Code's agent
  ([provenance](docs/upstream.md)). Open background jobs are never forgotten by a summary.
- Permanent SQL transcript (PostgreSQL or SQLite) with BM25 and embedding search over
  history in Qdrant.
- Files of any type, with local or S3 storage ([attachments](docs/attachments.md)).

**Durability and control**

- Resumable runs, idempotent requests, and no blind retry of a command that may have run.
- Suspend, resume, cancel, approval hooks, external tool results and a replayable event
  log for your own scheduler ([orchestration](docs/orchestration.md)).
- Owner isolation, conversation branching and deletion, cold storage for old history.

**Models**

- OpenAI-compatible endpoints (`chat/completions` or `responses`) with failover and
  optional Redis [admission queues](docs/admission.md).
- [Claude Code backend](docs/claude-code.md): run on your own Claude subscription.
- [Model vendors](docs/vendors.md): several providers and API keys, stored encrypted, with rotation.
- Token usage per project and model, costs from your own price rules, and budget alerts.
- A local [administration page and HTTP API](docs/vendors.md#administration-page-and-http-api)
  for all of it.

**Also** timelines and [realtime voice calls](docs/multimodal-conversations.md), an optional
[OpenAI-compatible Responses endpoint](docs/responses-api.md), and
[OpenTelemetry](docs/observability.md) with operator commands.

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
| [Tools](docs/tools.md), [events](docs/events.md), [admission](docs/admission.md) | Execution, events and signals, queues |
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
