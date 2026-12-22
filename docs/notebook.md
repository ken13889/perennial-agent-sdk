# The notebook

The notebook is the agent's memory across conversations: short notes the model writes
with the built-in `memory` tool and reads back later. It is off by default
(`SDKConfig(notebook=NotebookConfig(enabled=True))`). Turning it on adds the `memory` tool,
so the agent profile changes: use a new `profile_revision` and `move_all` (see
[tools](tools.md#changing-an-agents-tools)).

A fingerprint proves the cited code has **not changed since the note was written**. It does
not prove the note was right.

## Scope

Notes belong to an owner and are shared by the conversations of one project
(`ExecutionIdentity.project_id`). A conversation without a project has a private notebook
that is deleted with the conversation. A note id from another owner or scope gets the same
answer as an unknown id.

## The tool

`memory` has five actions: `list`, `read`, `write`, `edit` and `delete`. `edit` and `delete`
need `expected_revision` from the last read, so two conversations cannot overwrite each
other. Ids may be shortened to the first 8 characters, as notices show them. Categories come
from `NotebookConfig.categories`; notes in `protected_categories` (default `final_report`)
cannot be deleted or moved by the model, but the host can delete them.

Every write is one transaction and is idempotent by the tool call's execution key, so a
crash and re-run writes one version. Every revision is kept in `notebook_versions`.
Notes are data: they are never placed in the system prompt.

## Citing code

A note may cite code inline. Paths are relative to the workspace, with forward slashes:

- `[[file:shop/README.md]]` the whole file
- `[[symbol:shop/pricing.py#Cart.total]]` a Python class, function or method
- `[[text:shop/pricing.py#"TAX = 0.22"]]` an exact quoted text

Never cite line numbers. A malformed citation, a path outside the workspace, or a citation
that points at nothing refuses the write with a message the model can act on.

When a note is written the **resolver** fingerprints each citation. When the note is read,
the citations are checked again and each one is marked `OK` (not shown), `CHANGED`,
`MISSING` or `UNVERIFIED` (the check could not run). Symbol fingerprints follow the code,
not the formatting; file fingerprints ignore line endings.

## The resolver

```python
class CitationResolver(Protocol):
    async def resolve(self, citations: Sequence[Citation],
                      context: ResolveContext) -> Sequence[CitationState]: ...
```

It must answer for the workspace of `context.identity.sandbox_id`, in order, one answer per
citation, within `NotebookConfig.resolve_timeout_seconds`. A wrong-length answer, an
exception or a timeout counts as "unavailable": a write is then accepted without a
fingerprint, and a read shows `UNVERIFIED`. Without a resolver every citation is unavailable.
Network and resolver calls never happen inside a database transaction.

Two resolvers ship:

- `LocalCitationResolver(root)` for a workspace that is a local directory. It never follows a
  path out of `root`.
- `ScriptCitationResolver(run, root=".")` for sandboxes: `run(script, stdin, context)` must
  run the given Python script with `stdin` in the sandbox of `context` and return its stdout.
  The script is stdlib-only and works on Python 3.9 and later.

Fingerprints carry a scheme (`py3.12:…`). A different scheme, for example another Python
version, is reported as `UNVERIFIED`, never as `CHANGED`.

## What the model is told

Two built-in hooks (ids `perennial.notebook.index` and `perennial.notebook.staleness`)
send notices, once per conversation and key:

- at the start of a run, the titles of the notes (`index_limit`), again after compaction;
- when code cited by a note this conversation used has changed or disappeared: at the start
  of a run, and after a call to an application tool. `UNVERIFIED` is never announced.

## Host API

On an owner scope: `list_notes(project_id=… | conversation_id=…, category=, limit=)`,
`read_note(note_id)` (with versions and citations) and `delete_note(note_id)`, which may
delete protected notes and keeps every version. A note of another owner raises `UnknownNote`.

## Events and storage

`notebook.changed` carries `entry_id`, `revision`, `action` and `category`, never the title
or body. Tables: `notebook_entries`, `notebook_versions`, `notebook_citations`,
`notebook_watch` (which notes a conversation used, so only those are checked).
