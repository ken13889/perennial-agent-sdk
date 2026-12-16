# Plan: several Claude accounts

Scope: **one person, their own subscriptions, on their own machine.** Not a way for a
product to sign its users in to Claude.ai (see
[who may use this](../claude-code.md#who-may-use-this)). Anthropic's pages do not say
anything about one person pooling several subscriptions; it could be judged as getting
around usage limits, with the accounts suspended.

| Step | What | State |
| --- | --- | --- |
| 1 | Accounts: list, one config folder each, per-account limit hold | done |
| 2 | Routing: sticky conversations, spreading, failover | done |
| 3 | Management API | planned |
| 4 | Sign-in from a UI | planned |
| 5 | UI component and local demo page | planned |
| 6 | Notifications | planned |

No step changes the database schema.

## 3. Management API

Framework-neutral Python calls, plus an optional plain ASGI app like the Responses
endpoint. Bound to localhost and protected by a token the host supplies.

- Accounts: list, add, rename, enable, disable, remove, clear hold.
- Per account: email, plan, **sign-in expiry and time left** (`claude auth status --json`
  reports `loginExpiresAt`), limit state, next try, usage per window with reset time and
  the time the figure was observed.

## 4. Sign-in

The API starts `claude auth login` for the account; Anthropic's page opens in the browser
on the same machine; the UI polls the status. No password, code or token passes through
the SDK or the UI. To verify first: that the CLI completes the browser flow when started
without a terminal. Also: sign out, cancel a pending sign-in.

## 5. UI

One dependency-free web component in one file, shipped as package data, and a demo page
under `examples/`. As in [claude-swap](https://github.com/realiti4/claude-swap): a row per
account with usage bars, countdown to each reset, **login time left** (highlighted under
a day), plan, state (available, limit reached, signed out, disabled), "updated N minutes
ago", and buttons to sign in, enable, disable and retry. Unknown figures show as unknown,
never as zero.

## 6. Notifications

| Kind | When | Level |
| --- | --- | --- |
| `login_expiring` | 1 day or less of sign-in left | warning |
| `login_expired` | expired, or a request found the account signed out | error |
| `all_accounts_exhausted` | no enabled account can take a request; runs are waiting | error |
| `capacity_restored` | an account is usable again after the above | info |
| `account_exhausted` | one account reached its limit, others remain | info |
| `weekly_usage_high` | a weekly window reports 90% or more | warning |
| `overage_used` | a reply was billed as extra usage | warning |
| `runs_need_attention` | a run is `failed` or `needs_recovery` | warning |

- **Delivery**, all from one feed: `GET /notifications?after=<cursor>` for polling, a
  server-sent event stream for the UI, and an `on_notification` callback in Python (with
  an optional webhook URL) that the host uses to send email or anything else. The SDK
  sends no email itself.
- **Once each:** keyed by kind, account and the window or expiry it concerns, so a
  restart or a second process does not repeat it. A failed callback is retried.
- **Storage:** a file in the per-user config folder.
- **Expiry needs a clock:** a periodic check in the running SDK; nothing is sent while no
  process runs.
- Acknowledge and dismiss per notification, so the UI can show what is still open.

## Open limits

- Usage figures come only from requests: an idle account's are old or absent. A manual
  refresh would cost a small request.
- Not yet tried with two real accounts.
