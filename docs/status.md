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
- Installed-wheel validation: the `wheel` CI job builds the wheel, installs it into a
  clean directory outside the checkout, checks the import origin, and exercises public
  imports, prompt resources, schema initialization, and closure. Source-tree tests do
  not substitute for that check.
- Release evidence: `RELEASE_MANIFEST.json` is generated from this checkout and records
  the source commit, environment, and artifact identity. Verify hashes against the
  commit named in the manifest; a manifest mismatch means it does not describe the
  bytes you have.

## Documents

- [2026-11-08 structure audit](audits/2026-11-08-structure.md)
- [Architecture](architecture.md)
- [Operations](operations.md)
- [Public API](api.md)

The historical `STRUCTURE_AUDIT.md` and `FINAL_REVIEW.md` describe earlier revisions.
Their findings were addressed or superseded by the current code and tests, and they
must not be read as an open-defect list.
