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
