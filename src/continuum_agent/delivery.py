"""Map final rendered message prefixes to immutable result character ranges."""
from __future__ import annotations

import json

from .types import JSON, Message


def result_span(job: JSON, text: str, content: str, *, start: int = 0,
                field: str | None = None) -> JSON:
    if field:
        encoded = json.dumps(text, ensure_ascii=False, separators=(",", ":"))
        marker = json.dumps(field) + ":" + encoded
        position = content.index(marker) + len(json.dumps(field)) + 2
    else:
        position = content.index(text) if text else len(content)
    return {"job_id": job["id"], "revision": int(job["result_revision"]),
            "start": start, "end": start + len(text), "position": position,
            "text": text, "encoding": "json" if field else "plain"}


def rendered_coverage(messages: list[Message], max_chars: int) -> list[JSON]:
    """Only acknowledge payload characters surviving Message.wire's prefix preview.

    JSON escapes consume more message characters than result characters. Empty
    results count only when their terminal payload position survives rendering.
    """
    coverage: list[JSON] = []
    for message in messages:
        if message.raw.get("context_hidden"):
            continue
        bounded = message.role == "tool" or bool(message.raw.get("sdk_generated"))
        visible = min(len(message.content), max_chars) if bounded else len(message.content)
        for span in message.raw.get("result_spans", []):
            position = int(span["position"])
            if position > visible:
                continue
            text = str(span["text"])
            available = visible - position
            if span.get("encoding") == "json":
                shown = 0
                for char in text:
                    width = len(json.dumps(char, ensure_ascii=False)) - 2
                    if width > available:
                        break
                    available -= width
                    shown += 1
            else:
                shown = min(len(text), available)
            if shown or not text:
                coverage.append({"job_id": span["job_id"],
                                 "revision": int(span["revision"]),
                                 "start": int(span["start"]),
                                 "end": int(span["start"]) + shown})
    return coverage

