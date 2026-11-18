# VS Code/Copilot source provenance

This implementation builds upon Microsoft's actual compaction implementation,
not a freshly invented generic summarizer. It is a **Python adaptation**, not an
editor-host shim, TypeScript transpilation, or claim of complete Copilot parity.

## Inspected upstream files

Inspected on **2026-11-06**, from the `main` branch:

- https://github.com/microsoft/vscode/blob/main/extensions/copilot/src/extension/prompts/node/agent/summarizedConversationHistory.tsx
- https://github.com/microsoft/vscode/blob/main/extensions/copilot/src/extension/prompts/node/agent/simpleSummarizedHistoryPrompt.tsx
- License: https://github.com/microsoft/vscode/blob/main/LICENSE.txt

The repository references are mutable branch URLs. An immutable upstream commit
SHA could not be verified in the delivery environment, so none is fabricated.
`vendor/vscode/source_manifest.json` records the exact local normalized prompt
hash and source URLs. The local prompt hash pins the shipped bytes, **not the
complete upstream repository revision**. Review the mapping and tests when
rebasing on a later upstream implementation.

## Direct derivation map

| Upstream symbol/behavior | Python adaptation |
| --- | --- |
| JSX `SummaryPrompt` | Normalized rendered text in `prompts/vscode_summary.txt`; matching snapshot under `vendor/vscode/`. |
| `SummarizedConversationHistoryPropsBuilder.getProps` | `select_boundary`: retain the newest complete current tool round when multiple rounds exist; otherwise retain the latest user turn and summarize older completed turns. |
| `ConversationHistorySummarizationPrompt` | `Compactor.full_prompt`: chronological native role/tool messages and previous handoff, followed by the summary request. Tool schemas are available for interpreting calls, but execution is disabled. |
| Full-to-simple fallback | `Compactor.compact`: full attempt, then `simple_prompt` if it fails or does not fit. |
| `SimpleSummarizedHistory` | Highest-priority first entry plus fitting recent entries; a text-only history block; abbreviated tool arguments (200 characters) and reduced tool-result previews. No recursive background summary chain. |
| `extractSummary` | `extract_summary`: extracts the handoff from `<summary>...</summary>`, excluding the preceding analysis. |
| Stable uncompacted-transcript hint | `append_transcript_hint`: an ID range and history-tool guidance appended once when the new summary is committed. |
| Conversation-summary history rendering | `render_context`: handoff reinserted as historical user content; original system instructions remain unchanged. |

The rendered summary prompt retains the eight upstream handoff sections:
Conversation Overview, Technical Foundation, Codebase Status, Problem Resolution,
Progress Tracking, Active Work State, Recent Operations, and Continuation Plan.
It emphasizes the most recent commands, tool results, immediate state, and next
steps. Its analysis section and raw summarizer response are kept for audit, but
only the summary body and transcript hint enter the next generation's context.

## Deliberate changes requested for this SDK

- Foreground automatic compaction only. No background preparation or manual command.
- Permanent SQL transcript replaces VS Code's editor/file transcript integration.
- Conversation-scoped search/read tools replace editor-specific transcript access.
- BM25 readiness is a prerequisite to committing a summary; dense embeddings are
  independent durable background jobs.
- Five built-in tools plus optional job and application tools; no VS Code UI, extension host, telemetry backend, notebook
  tools, provider-specific server compaction, or editor permissions infrastructure.
- Input/output token reservations are explicit; a configurable tokenizer replaces
  VS Code's endpoint/prompt-tsx token budgeting and priorities.

## Hardening beyond the source reference

The upstream extractor tolerates some incomplete formats. This port rejects a
missing closing summary tag, `finish_reason=length`, a tool call from the
summarizer, omitted/reordered section headings, and a summary that does not reduce
context or fit the configured window. A failure does not advance the summary
cursor. Full attempts and failures are auditable in `summary_attempts`.

The SDK adds transactional cursor changes, lease fencing, a durable tool journal,
non-blind external-effect recovery, persisted embedding job generations, and
strict conversation ownership checks. These are new infrastructure, not claims
that the entire persistence design is copied from VS Code.

The matching prompt snapshot test, boundary tests, full/simple fallback tests,
repeated-compaction tests, and crash tests guard this derivation. The upstream
MIT notice is preserved in `vendor/vscode/LICENSE.txt` and wheel license metadata.
