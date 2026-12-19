# Third-party notices

This document covers third-party material and software that this project derives from,
targets, or integrates with. They remain subject to their own licenses and terms.

## Microsoft VS Code

Portions of `src/perennial_agent/compaction.py` and the prompt in
`src/perennial_agent/prompts/vscode_summary.txt` are adapted from Microsoft VS Code.
Copyright (c) Microsoft Corporation. Licensed under the MIT License; the full
notice is reproduced in `vendor/vscode/LICENSE.txt` and included in wheel metadata.

`vendor/vscode/SummaryPrompt.rendered.txt` is a normalized text rendering of the
upstream JSX `SummaryPrompt`. `docs/upstream.md` identifies the files, symbols,
ports, deliberate changes, retrieval date, and limitations of the source snapshot.

This project is independent. It is not an official GitHub Copilot SDK, does not
bundle Copilot's backend or model weights, and is not endorsed by Microsoft or
GitHub.

## Anthropic Claude Code

The optional `claude_code` API style (`pip install '.[claude-code]'`) uses the
third-party `claude-agent-sdk` Python package (MIT) to run Anthropic's Claude Code CLI
with the user's own Claude subscription. The Claude Code CLI, Claude services and
model weights are not part of this repository or distributed by this project, and
are governed by Anthropic's own terms. This project is independent and is not
affiliated with or endorsed by Anthropic.

## Python dependencies

The direct runtime dependencies are `google-re2` (BSD), `httpx` (BSD-3-Clause),
`pydantic` (MIT), `SQLAlchemy` (MIT), `jsonschema` (MIT), `cryptography`
(Apache-2.0 OR BSD-3-Clause), and `tzdata` (Apache-2.0) on Windows. Optional extras
and development dependencies include, among others, `psycopg` (LGPL-3.0-only),
`opentelemetry-api`, `boto3`, `transformers`, `claude-agent-sdk`, `keyring`,
`uvicorn`, `python-multipart`, `websockets`, `openai`, `PyYAML`, `pytest`, `ruff`,
and `mypy`. Each dependency is an independent project distributed under its own
license and is not copied into this repository or wheel; review its package metadata
for the exact terms.

## External services

Python, PostgreSQL, Qdrant, PostgreSQL/Qdrant client software, S3-compatible storage
such as MinIO, and model or embedding servers are independent software or services.
They retain their own licenses and terms and are not copied into this project.
