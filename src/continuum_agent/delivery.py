"""Map final rendered message prefixes to immutable result character ranges."""
from __future__ import annotations

import hashlib
import json

from .tools import JOB_TOOL
from .types import JSON, Message


def result_span(job: JSON, text: str, content: str, *, start: int = 0,
                field: str | None = None, after: int = 0) -> JSON:
    """Where a job's result text sits in a tool reply. ``after`` skips the part of the
    reply that holds earlier jobs' results (a reply can carry several)."""
    if field:
        encoded = json.dumps(text, ensure_ascii=False, separators=(",", ":"))
        marker = json.dumps(field) + ":" + encoded
        position = content.index(marker, after) + len(json.dumps(field)) + 2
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
        protected = bool(message.raw.get("stored_result_id")) or message.raw.get("sdk_generated") == "background_delivery" or message.name in {
            JOB_TOOL, "read_tool_result"}
        visible = min(len(message.content), max_chars) if bounded and not protected else len(message.content)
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
                                 "end": int(span["start"]) + shown,
                                 "synthetic": message.raw.get("sdk_generated") == "background_delivery"})
    return coverage



def job_payload(job: JSON) -> JSON:
    from .execution import job_summary
    payload = job_summary(job)
    if job["state"] in {"completed", "failed", "cancelled", "uncertain"}:
        payload["result"] = str(job["result"] or "")
    return payload


def synthetic_messages(conversation_id: str, batch: list[JSON]) -> list[Message]:
    from .types import json_text
    calls = []
    outputs = []
    for job in batch:
        call_id = "call_" + hashlib.sha256(f"{job['id']}:{job['result_revision']}".encode()).hexdigest()[:24]
        calls.append({"id": call_id, "type": "function", "function": {
            "name": JOB_TOOL, "arguments": json_text({"action": "status", "ids": [job["code"]]})}})
        content = json_text({"jobs": [job_payload(job)]})
        span = result_span(job, str(job["result"] or ""), content, field="result")
        outputs.append(Message(conversation_id, 0, "tool", content,
            tool_call_id=call_id, name=JOB_TOOL, raw={
                "sdk_generated": "background_delivery", "result_spans": [span]}))
    assistant = Message(conversation_id, 0, "assistant", tool_calls=calls, raw={
        "sdk_generated": "background_delivery", "job_ids": [j["id"] for j in batch],
        "job_codes": [j["code"] for j in batch],
        "tools": [j["tool_name"] for j in batch], "states": [j["state"] for j in batch]})
    return [assistant, *outputs]
