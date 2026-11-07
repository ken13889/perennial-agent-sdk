from __future__ import annotations

import json
import logging
from datetime import datetime, timezone


class JsonEventFormatter(logging.Formatter):
    """Metadata-only SDK logging. Does not serialize exception objects or arbitrary locals."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in ("agent_event", "event_id", "error_type"):
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
