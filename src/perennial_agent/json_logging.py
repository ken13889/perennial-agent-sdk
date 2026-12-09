from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime

from .errors import AgentError

# Error metadata is an allowlist. Exception strings are deliberately excluded: an
# ORM/provider exception can embed SQL parameters, prompt fragments, tool output, or
# credentials, and truncating it does not sanitize it.
_SAFE_SQLSTATE = re.compile(r"^[A-Z0-9]{5}$")
_SAFE_SDK_CODES = frozenset({"ExecutionIdentityMismatch"})
# Correlation fields are stable, non-content values (identifiers and reason codes).
# They are part of the logging contract: a warning without its job, stage, or reason
# cannot be correlated with the work it describes.
_SAFE_FIELDS = ("agent_event", "event_id", "error_type", "error_code", "error_class",
                "status_code", "sqlstate", "operation", "conversation_id", "run_id",
                "job_id", "job_execution_key", "reason", "stage", "generation_id")


def safe_error_metadata(exc: BaseException, *, operation: str | None = None,
                        error_type: str | None = None) -> dict[str, object]:
    """Serialize only stable, non-content error metadata.

    Callers may add correlation IDs (job/conversation) but must never add ``str(exc)``.
    Hosts that need detailed diagnostics must opt into a separate, explicitly
    sensitive diagnostic hook.
    """
    payload: dict[str, object] = {"error_type": type(exc).__name__}
    if error_type:
        payload["error_type"] = error_type
    code = getattr(exc, "code", None)
    if isinstance(exc, AgentError) and isinstance(code, str) and code in _SAFE_SDK_CODES:
        payload["error_code"] = code
    status = getattr(exc, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool) and 100 <= status <= 599:
        payload["status_code"] = status
    sqlstate = getattr(exc, "sqlstate", None) or getattr(exc, "pgcode", None)
    if sqlstate is None:
        sqlstate = getattr(getattr(exc, "orig", None), "sqlstate", None)
    if isinstance(sqlstate, str) and _SAFE_SQLSTATE.fullmatch(sqlstate):
        payload["sqlstate"] = str(sqlstate)
    if operation:
        payload["operation"] = operation
    return payload


class JsonEventFormatter(logging.Formatter):
    """Metadata-only SDK logging. Does not serialize exception objects or arbitrary locals."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in _SAFE_FIELDS:
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
