# Plan: platform layer, model vendors, usage and costs

Status: phases 1 to 4 implemented ([vendors.md](../vendors.md)); phase 5 not started. Budget
alerts are kept in the database, not in the Claude accounts' feed file; the HTTP API of phase
5 lists both.
The SDK runs in Docker.

## 1. Platform layer

`AgentSDK` stays the runtime for one agent profile. A new `Perennial` object owns what
agents share: database, storage, vendors, secrets, usage, prices and budgets.

```python
platform = Perennial(database=...)
coder = platform.agent("coder", vendor="openai-work", model="gpt-6-luna", tools=[...])
await coder.run(conversation_id, text, project="acme.website.checkout")
```

- Agents are named and declared at startup, so unfinished runs can resume after a restart.
- Changing an agent's model moves its idle conversations with the existing `reconfigure`.

## 2. Vendors, keys and models

- **Vendor:** a user label with a type (`openai_compatible` or `claude_subscription`),
  base URL and API style.
- **Keys:** one or more per vendor. Rotation happens only inside a vendor, and a
  conversation stays on its key while it can (prompt cache).
- **Models:** listed from `GET /models` or added by hand, with context window and input
  types, which that list usually lacks.
- Falling back to another vendor stays explicit (`model_fallbacks`).

## 3. Secrets

- API keys are stored in the database with envelope encryption: a random data key per
  secret (AES-256-GCM), wrapped by a master key.
- The master key never enters the database or the image. It is read from a mounted secret
  file (Docker or Kubernetes secrets): `PERENNIAL_SECRETS_KEY_FILE`.
- Each ciphertext is bound to its vendor and base URL, so changing the URL requires
  entering the key again. A stolen API session cannot redirect a stored key elsewhere.
- Keys are write-only in the API (only the last 4 characters are shown) and never logged.
- Master keys have ids, so they can be rotated by re-wrapping the data keys.
- The key source is an interface, so a KMS or Vault can be added later.
- Claude logins stay in the CLI's own config folders, on a private volume.
- Not protected against: someone with both the database and the master key, or root in
  the running container.

## 4. Usage

One table of running totals, no money in it:

| Key | Value |
|---|---|
| 15-minute UTC bucket, project, vendor, key, model, service tier, prompt size band, token type | tokens |

- **Written per response**, in the same transaction that already records that call. Both
  commit or neither does, so there is no half-written state and no double counting. Only
  calls in flight during a crash are missed.
- **Project** is passed per run as a dot path (`acme.website.checkout`). A query on `acme`
  includes everything below it. Summaries, background jobs and resumed runs keep the run's
  project. A run without one is unassigned.
- **Token types** do not overlap: `input`, `cache_read`, `cache_write` (with lifetime
  variants), `output`, `reasoning`, `input_audio`, `output_audio`. Each provider has a
  mapping into them; unknown fields are logged.
- **Prompt size band** is fixed at write time from standard boundaries (32k, 128k, 200k,
  256k, 272k, 512k).
- Figures are estimates. Embedding calls are not counted.

## 5. Prices and costs

A price rule: vendor, model, service tier, token type, minimum prompt size (one of the band
boundaries), currency, price per 1M tokens, `valid_from`, optional `valid_to`, and an
optional **recurrence** (weekdays, start and end time, time zone) for off-peak discounts.
Times fall on 15-minute steps.

- Cost = tokens × matching price, computed at query time. Price changes never rewrite usage.
- Precedence: recurring before plain, then the latest `valid_from`.
- A missing lifetime variant uses the `cache_write` price, and `reasoning` uses `output`.
  Anything else without a rule is reported as unpriced.
- No currency conversion: totals are per currency.

## 6. Budgets

A limit per day, week or month on a project subtree, vendor or key. Crossing 50, 80 or 100%
sends one notification through the existing feed and webhook. Alerts only, nothing is blocked.

## 7. API and UI

- `/api/vendors`, `/api/vendors/{id}/keys`, `/api/vendors/{id}/models` (and `/refresh`)
- `/api/prices`, `/api/budgets`
- `/api/usage?from&to&project&group_by=project|vendor|key|model|day`

The Claude accounts page becomes the general accounts page; the old names are removed.

**Docker:** today the page accepts only loopback clients, so it is unreachable through a
published port. It needs a configured list of allowed hosts, the token kept, and TLS at a
reverse proxy.

## 8. Phases

Each schema change follows the upgrade rules in `AGENTS.md`.

1. `Perennial`, vendors, secrets, key rotation, model listing.
2. Usage totals, token mappings (including cache writes, lost today), project paths.
3. Prices and cost queries.
4. Budgets and notifications.
5. HTTP API, UI, Docker access, documentation.
