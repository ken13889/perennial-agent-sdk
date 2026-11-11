# Current status

This page is the pointer for what has actually been verified in the current checkout.
Historical review and audit documents remain scoped to their own revisions; they are
not refreshed by changing dates.

## Verified in this checkout

- Unit and integration-marked suites: run `python -m pytest -q -m 'not integration'`
  and the Compose integration stack. The current suite is the authority; counters in
  archived reports are evidence for their own commit only.
- Lint: `python -m ruff check src tests examples`.
- Types: `python -m mypy src/continuum_agent`.
- Installed-package validation: the `wheel` CI job builds the wheel, installs it into a
  clean directory outside the checkout, checks the import origin, and exercises public
  imports, prompt resources, schema initialization, and closure. The Compose test image
  installs the wheel without copying `src`, so its suite is also an installed-package
  check. Source-tree tests do not substitute for either.
- Release evidence: `RELEASE_MANIFEST.json` is produced by
  `python scripts/build_release.py`, which builds the wheel and records its SHA-256,
  size, the source commit, and a content-addressed digest of the source tree. Verify
  the artifact digest before distributing it; a mismatch means the manifest does not
  describe the wheel you have. `--allow-dirty` records an uncommitted tree explicitly
  instead of implying a release commit. The manifest ships with the container test
  image so release validation does not depend on a host checkout.

## Distributed orchestration (this checkout)

The orchestration layer is documented in [orchestration](orchestration.md) with a per-capability
status table. It is covered by `tests/test_pending_tools.py`, `test_tool_hooks.py`,
`test_run_control.py`, `test_signals.py`, `test_events_contract.py`, `test_responses.py`,
`test_responses_http.py` (real `uvicorn` socket and the official `openai` client),
`test_orch_persistence.py`, `test_orch_ops.py`, `test_background_pending.py` and
`test_examples.py` (the six examples, including a real two-process crash), and by
`tests/integration/test_orchestration_live.py` against real PostgreSQL (row locks, real
races). Streaming for the Responses endpoint is deferred; see [responses-api](responses-api.md).

## Documents

- [2026-11-08 structure audit](audits/2026-11-08-structure.md)
- [Architecture](architecture.md)
- [Operations](operations.md)
- [Public API](api.md)
- [Orchestration](orchestration.md), [lifecycle](lifecycle.md), [tools/hooks/usage](tools.md),
  [events/signals](events.md), [Responses endpoint](responses-api.md)

The historical `STRUCTURE_AUDIT.md` and `FINAL_REVIEW.md` describe earlier revisions.
Their findings were addressed or superseded by the current code and tests, and they
must not be read as an open-defect list.
