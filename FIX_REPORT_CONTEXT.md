# Context recovery implementation review and fixes

Review completed 2026-11-08 (Asia/Riyadh).

Reviewed the supplied implementation report and the current uncommitted implementation
of `plan_fix3.md`. Existing user changes were retained. No commit or production database
migration was performed.

## Additional findings fixed

1. **Same-boundary refinement was blocked by SQL.** The `summaries` table still had
   `UNIQUE(conversation_id, through_id)`, although the new store API allowed replacing
   a summary at the same boundary. Schema **v7** removes that constraint. SQLite
   rebuilds the table transactionally; PostgreSQL drops the constraint. IDs, rows,
   transcript pointers, and indexes remain intact. Tests exercise real refinement,
   stale-writer rejection, migration replay, and rollback after interrupted DDL.
2. **Refinement compared against the wrong handoff.** It used the predecessor's text
   when measuring the current context. It now compares against the active summary,
   rejects a larger replacement, and avoids feeding an ancestor's already-covered
   transcript range into refinement again.
3. **Summary acceptance could underestimate the retained tail.** It rendered the tail
   with the summary's reduced preview size, even though the next agent request used a
   different preview. Acceptance now uses the actual agent projection.
4. **One rejection could spend two recovery reductions.** The catch path and retry loop
   both reduced the policy without checking whether the first reduction already made
   the next request smaller. Retries now compare total input plus reserved output
   against the rejected request. This also enables output-only reductions when the
   prompt cannot shrink. The step limit applies inside recovery, and refinement does
   not replenish the retry allowance.
5. **Small successful calls forgot useful learning.** Success reset the preview depth
   and eventually raised the learned ceiling without evidence that larger requests
   fit. Learned previews and ceilings now survive success and restart. Expiry uses the
   last overflow observation, including in a long-lived SDK instance; routine success
   writes do not indefinitely postpone expiry. The experimental automatic-promotion
   setting has been removed and documented.
6. **Learning could be lost before the first successful response.** Overflow decisions
   are now checkpointed before retry/pause. A new run reloads checkpoints under its run
   lease, so an SDK instance cannot reuse stale cached decisions after another process
   owned the conversation. Malformed advisory checkpoint data is ignored safely.
7. **The recovery floor could increase a small configured window.** The floor is now
   clamped to the configured/current capacity and uses the minimum recovery output
   reservation. The initial request preserves its configured output reservation;
   recovery only reduces it after evidence of overflow.
8. **Full-summary overflow skipped a potentially fitting simple request.** Full and
   simple mode have different payload sizes and tool schemas. Simple mode is now
   attempted before reducing the summary target. Overflow remains visible to the
   caller even if the subsequent simple prompt fails its local budget check.
9. **Trimming could remove the original task.** Full-summary trimming now keeps the
   earliest complete unit alongside recent complete rounds. It refuses an impossible
   projection rather than silently replacing the original request with a fitting suffix.
10. **Profile identity missed tokenizer/template configuration.** The profile now
    includes qualified counter/adapter identity, optional custom `context_profile`,
    request options, and reasoning replay configuration. The Hugging Face counter
    fingerprints its local tokenizer path, chat template, and options. Profile keys
    use structured serialization and 128-bit hashes.
11. **Error normalization and request overrides had gaps.** A generic `code` no longer
    hides a supported overflow `type`; singular nested `detail` is supported. Auth and
    rate-limit errors retain their classification, and invalid context-setting messages
    do not trigger overflow recovery. Conflicting `extra_body.max_tokens` and
    `extra_body.max_output_tokens` are rejected.
12. **Diagnostics did not always describe the actual request.** Truncation detection
    now uses the output reservation actually sent. Summary checkpoint counts describe
    the summary request, not the post-summary agent context. Estimated counts remain
    distinct from provider-reported usage. Response persistence precedes advisory
    success checkpoint writes. The full Ruff ruleset also caught and fixed an overly
    broad exception assertion missed by the implementation report's selected rules.

## Validation

- Full Python 3.13 container suite with PostgreSQL and Qdrant: **319 passed**,
  including all **9 integration tests**, with **86.42% branch-inclusive coverage**
  (85% required). No integration tests were skipped.
- Unit-only Python 3.13 CI coverage gate, with networking disabled: **310 passed,
  9 deselected**, **86.11% coverage** (85% required).
- Full local Python 3.12 suite: **310 passed, 9 integration tests skipped** because
  service URLs were intentionally absent from that local process.
- All Ruff rules configured in the project pass; mypy passes for all 20 source files.
- Lab checks pass: **45 store**, **28 registration/contracts**, **54 progress guards**,
  and **12 write guards** (139 checks total).
- Isolated installed-wheel smoke passes from `site-packages`, with networking disabled:
  schema v7 imports and successful calls preserve learned preview limits.
- `git diff --check` passes; only informational Windows line-ending notices remain.

New regression coverage is in `tests/test_context_hardening.py`, with a real PostgreSQL
v6-to-v7 migration/rollback test in `tests/integration/test_async_atomic.py`.

## Upgrade

Back up the database and stop older workers. Run:

```text
python -m continuum_agent.manage migrate
```

Use the application's intended database configuration, then restart the updated workers.
See `docs/operations.md` for the v7 migration details. All migrations exercised during
this review used isolated test databases. No production database was modified.

Context recovery remains bounded: an irreducible system prompt, user request, tool
schema set, or server limit below the configured recovery floor produces an actionable
pause. A successful previous agent call is a candidate source boundary, not proof that
the summarizer's instructions and output reservation fit. Original transcript and tool
results remain durable; recovery does not re-execute completed external effects.

No live-model inference scenario or production load test was performed. These results
cover deterministic endpoint-limit simulations and the exercised database/service paths,
not every possible endpoint error shape or distributed interleaving.
