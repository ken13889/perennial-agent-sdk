# Vendors, keys and the platform object

`Perennial` is one object per application. It owns the model vendors and their keys in the
SDK database, and builds agents on them. An agent is an `AgentSDK`: one vendor, model and
tool set, serving many conversations.

```python
async with Perennial(SDKConfig.from_env()) as platform:
    await platform.vendors.add("openai-work", base_url="https://api.openai.com/v1",
                               api_style="responses")
    await platform.vendors.add_key("openai-work", "main", api_key)
    await platform.vendors.refresh_models("openai-work")

    coder = await platform.agent("coder", vendor="openai-work", model="gpt-6-luna")
    await coder.as_owner("user-1").run("conversation-1", "Hello")
```

The vendor setup is stored: do it once. Declare the agents at every start, under the same
names, so unfinished runs can be resumed.

## Master key

API keys are sealed with envelope encryption under a master key that stays outside the
database. Create it once and point the application at it:

```bash
python -m perennial_agent.manage secrets-key secrets.key
export PERENNIAL_SECRETS_KEY_FILE=secrets.key
```

In Docker, mount it as a secret:

```yaml
services:
  app:
    secrets: [perennial_key]
    environment:
      PERENNIAL_SECRETS_KEY_FILE: /run/secrets/perennial_key
secrets:
  perennial_key:
    file: ./secrets.key
```

The container's user must be able to read the file. Keep it out of git, images and database
backups. Without it the stored API keys cannot be recovered.

To change the master key, put a new `id:key` line first in the file, restart, call
`platform.vendors.rewrap_secrets()`, then remove the old line.

A sealed key is bound to its vendor's URL: to change `base_url`, remove the keys and enter
them again. Keys are never returned; `list_keys` shows the last four characters.

## Vendors

- `openai_compatible` (default): `base_url` and `api_style` `chat` or `responses`. A vendor
  without keys is called without authentication (a local model server).
- `claude_subscription`: the accounts of the [Claude Code backend](claude-code.md). Takes
  `settings` (`ClaudeCodeSettings` fields) instead of a URL and keys.

`refresh_models` reads `GET {base_url}/models`. Not every provider offers it, and most do
not state a context window: `set_model` adds a model or corrects one, and a later refresh
keeps what you set.

## Several keys

Each conversation stays on one key, which keeps the provider's prompt cache working. When
that key answers 429, the request moves to another key at once and the first is left alone
for the time the provider asked (60 seconds if it did not say). A key answering 401 or 403
is left for an hour; `update_key(..., release=True)` lifts either hold. Many providers count
limits per organization, so two keys of one organization add no capacity.

## Agents

- `fallbacks=[("other-vendor", "model")]` are tried when the endpoint is unavailable.
  Keys rotate only within a vendor.
- `tools`, hooks and other `AgentSDK` arguments are passed through. Bump
  `profile_revision` when they change.
- `endpoint_options` are `EndpointConfig` fields such as timeouts or `extra_body`.
- A conversation belongs to the agent that created it. `platform.move(conversation_id,
  source=a, target=b)` hands an idle one to another agent, for example on another model.
- Agents share the database; each has its own connections and clients.

Embeddings are still configured with `EmbeddingConfig`, not through vendors.

## Token usage

Every model call adds its tokens to running totals, in the same transaction as its
`model.usage.recorded` event. The totals hold no money and stay when conversations are
archived or deleted. They are estimates: calls in flight during a crash are missed, and
embedding, transcription and timeline-description calls are not counted.

Say which project a run belongs to with a dot path; a query includes everything below it:

```python
await coder.as_owner("user-1").run("conversation-1", "Hi", project="acme.web.checkout")

await platform.usage.totals(project="acme", group_by=("project", "model"))
# [{"project": "acme.web.checkout", "model": "gpt-6-luna",
#   "tokens": {"input": 10, "cache_read": 2000, "cache_write": 100, "output": 40}}]
```

- `run`, `enqueue` and `answer` take `project`. A resumed or queued run keeps it, as do its
  summaries; a run the SDK starts itself (a background job finishing) takes the project of
  the conversation's previous run. Without one, usage is unassigned (`""`).
- `group_by` takes `project`, `vendor`, `key`, `model`, `service_tier`, `prompt_band` and
  `day` (UTC). `depth=1` rolls subprojects up into their first name.
- `since` and `until` apply to 15-minute UTC buckets.
- Token types do not overlap: `input`, `cache_read`, `cache_write` (or `cache_write_5m`,
  `_30m`, `_1h`, `_12h`), `output`, `reasoning`, `input_audio`, `output_audio`.
  `unreported` counts calls whose provider sent no usage.
- `prompt_band` is the highest of 32k, 128k, 200k, 256k, 272k and 512k that the call's
  prompt exceeded, for providers that price long prompts differently.

## Prices and costs

Prices are rules of their own; the usage totals hold only tokens. Costs are computed when
you ask, so adding or correcting a price needs no rewrite.

```python
# USD per million tokens. Without valid_from the rule also prices past usage.
await platform.prices.add("openai-work", "gpt-6-luna",
                          {"input": "1.25", "cache_read": "0.125", "output": "10"})

# A new price from a date, and a nightly discount.
await platform.prices.add("openai-work", "gpt-6-luna", {"input": "1.00"},
                          valid_from=datetime(2027, 1, 1, tzinfo=UTC))
await platform.prices.add("openai-work", "gpt-6-luna", {"input": "0.50"},
                          recurrence={"start": "22:00", "end": "06:00", "timezone": "Europe/Rome"})

await platform.usage.costs(project="acme", group_by=("project",))
# [{"project": "acme.web", "tokens": {...}, "cost": {"USD": "0.0421"},
#   "unpriced": {}, "unreported_calls": 0}]
```

(The prices above are examples, not the provider's.)

- Prices are decimal strings, not floats. Times are aware datetimes on 15-minute steps.
- A rule can name `service_tier`, `min_prompt_tokens` (a `prompt_band` boundary, applied
  to the whole call), `valid_to`, and a `recurrence` with `start`, `end`, `timezone` and
  optional `weekdays` (0 is Monday; a window over midnight belongs to the day it began).
- When several rules apply: the exact token type before its parent, the call's service tier
  before any tier, the largest prompt size, a recurring window before a plain rule, then the
  latest `valid_from`. A recurring discount for long prompts therefore needs the same
  `min_prompt_tokens` as the long-prompt price.
- `cache_write_5m` and the other lifetimes fall back to `cache_write`, `reasoning` to
  `output`. Tokens no rule covers appear under `unpriced`, never as free.
- `prices.end(rule_id, when)` stops a rule; `prices.remove(rule_id)` deletes a mistake and
  changes past costs with it.
- Currencies are never converted. Figures are estimates, not the provider's invoice.

## Budgets

A budget raises an alert when the estimated cost of a period crosses 50, 80 or 100% of a
limit. Nothing is ever blocked.

```python
async with Perennial(config, on_notification=send_email,
                     webhook_url="https://hooks.example/perennial") as platform:
    await platform.budgets.add(project="acme", limit="200", period="month")
    await platform.budgets.add(vendor="openai-work", key="main", limit="10", period="day")

    await platform.budgets.list()           # limit, spent, fraction, has_unpriced
    await platform.budgets.notifications()  # the alerts raised; acknowledge(id)
```

- A budget watches a project subtree, a vendor, one of its keys, or everything. Periods
  are calendar days, weeks (from Monday) and months in UTC.
- The open platform looks every 60 seconds (`budget_check_seconds`); `check_budgets()`
  looks now. An alert therefore arrives after the spending, not before it.
- Each threshold alerts once per period, however many processes share the database. A
  period that jumps past several raises the highest only. `update` with a new limit
  watches the thresholds again.
- `on_notification` and `webhook_url` get each alert at least once; a failed delivery is
  tried again after five minutes. A webhook body is
  `{"id", "kind": "budget_threshold", "level", "budget", "threshold", "message", "created_at"}`.
- Usage without a price rule is not counted; `has_unpriced` and the message say so.

## Administration page and HTTP API

```bash
pip install 'perennial-agent-sdk[responses,postgres]'
python -m perennial_agent.manage serve      # prints http://127.0.0.1:8766/#token=...
```

The page manages vendors, keys, models, prices and budgets, shows usage and costs, and
lists notifications. With the `claude-code` extra installed it also has the
[Claude accounts](claude-code.md#accounts-page-api-and-notifications) (`--no-claude` leaves
them out; `--accounts-only` serves only them and needs no database). Run
`manage initialize` first; `serve` takes the database settings from the
environment like the other commands, and:

| Variable | Meaning |
| --- | --- |
| `PERENNIAL_SECRETS_KEY_FILE` | Master key; without it API keys cannot be stored |
| `PERENNIAL_ADMIN_TOKEN_FILE` | Bearer token, at least 16 characters. Without it a new one is printed at each start |
| `PERENNIAL_ADMIN_ALLOWED_HOSTS` | `Host` values to serve, comma-separated. Required to listen beyond this machine |
| `PERENNIAL_WEBHOOK_URL` | Where notifications are posted |

Whoever holds the token can replace keys and remove vendors: it is for the operator, not for
your application's users. The server speaks plain HTTP. To reach it from another machine,
put it behind a reverse proxy that terminates TLS and name the public host in
`PERENNIAL_ADMIN_ALLOWED_HOSTS`.

To serve it from your own ASGI server, or next to your agents:

```python
from perennial_agent import AdminApp

app = AdminApp(platform, token=token)      # add accounts=ClaudeAccountsService(...) for Claude
```

The routes are listed in the `perennial_agent.admin_http` docstring. `/perennial-admin.js`
defines `<perennial-admin base="..." token="...">`, to place the page inside your own.

## Docker

The Compose file has an `admin` service. It listens on `127.0.0.1:8766` of the host and reads
two files from `secrets/` (ignored by git and the image build):

```bash
mkdir secrets
python -m perennial_agent.manage secrets-key secrets/master.key
python -c "import secrets; print(secrets.token_urlsafe(32), end='')" > secrets/admin.token
docker compose --profile admin up -d --build admin
```

Then open `http://127.0.0.1:8766/#token=` followed by the token.

- The container runs as user 10001, which must be able to read both files. On Linux:
  `sudo chown 10001 secrets/*`.
- `PERENNIAL_ADMIN_PORT` changes the port, `ADMIN_SECRETS_DIRECTORY` the folder.
- Your application container needs the same `DATABASE_URL` and master key to use the
  vendors stored through the page.
- Claude subscriptions: set `PERENNIAL_EXTRAS=postgres,responses,claude-code` and rebuild.
  Accounts are kept in the `claude_config` volume, which an application using them must
  mount too. The page's sign-in button opens a browser on the server, so in a container use
  `docker compose exec admin python -m perennial_agent.manage claude-code login`. Signing
  in inside a container has not been tested.
