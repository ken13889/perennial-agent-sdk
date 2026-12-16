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
| 3 | Management API | done |
| 4 | Sign-in from a UI | done |
| 5 | UI component and local demo page | done |
| 6 | Notifications | done |

No step changes the database schema.

What was built is described in [the backend's notes](../claude-code.md#accounts-page-api-and-notifications).

## Not verified

- A real sign-in through the page from start to finish. The CLI starts its browser flow
  without a terminal and waits; completing it needs a person.
- Two real accounts: routing, holds and usage figures are tested with a fake CLI.
- Usage figures come only from requests: an idle account's are old or absent. A manual
  refresh would cost a small request.
