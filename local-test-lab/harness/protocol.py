"""Shared completion protocol constants for the gateway and the executor.

Kept in one module so the two services can never drift.
"""
from __future__ import annotations

COMPLETION_TOOL = "task_complete"
CONTINUE_SKILL = "continue_task"
COMPLETE_OK = "TASK_COMPLETE_OK"
COMPLETE_FAIL = "TASK_COMPLETE_FAIL"

# Every gateway-issued continuation carries this prefix so the runner and the
# dashboard can count nudges without guessing from prose.
CONTINUATION_MARKER = "[lab-continuation]"

