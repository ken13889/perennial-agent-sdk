"""OpenAI-compatible Responses API: an inbound adapter around :class:`AgentSDK`.

This is **optional**. Importing ``AgentSDK`` never imports it, it adds no dependency
(the HTTP layer is a plain ASGI application you can serve with any ASGI server), and it
does not replace the Chat Completions client the SDK uses to talk to the model.

What a client gets: ``POST /v1/responses``, ``GET /v1/responses/{id}`` and
``POST /v1/responses/{id}/cancel``. A client keeps only the last response ID; the
conversation, its permanent transcript and its Qdrant memory live in the SDK. What it
does **not** get, by design: tools, instructions, history supplied by the client, or any
way to reach another principal's conversations. ``docs/responses-api.md`` has the
compatibility matrix.

Layers:

* :class:`ResponsesService` — transport independent; validation, lineage, persistence,
  background execution. Test it or embed it without HTTP.
* :func:`create_responses_app` — the ASGI application: authentication, size limits,
  routing, JSON, error format.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import parse_qs
from uuid import uuid4

from .attachments import AttachmentUnavailable
from .errors import AgentError, ConfigurationError, ConversationBusy, PendingRun
from .responses_store import TERMINAL_RESPONSE_STATES
from .sdk import AgentSDK
from .types import JSON, Attachment, ExecutionIdentity, json_text

logger = logging.getLogger("continuum_agent")

_ID = re.compile(r"^resp_[0-9a-f]{48}$")
_IDEMPOTENCY = re.compile(r"^[\x21-\x7e]{1,128}$")
# Everything the adapter understands. Anything else is refused by name, never ignored.
_SUPPORTED_FIELDS = frozenset({"model", "input", "previous_response_id", "background",
                               "metadata", "store", "instructions", "stream", "user"})
_REFUSED_FEATURES = {
    "tools": "Tools are configured by the platform; a client cannot add them.",
    "tool_choice": "Tools are configured by the platform; a client cannot choose them.",
    "conversation": "Use previous_response_id; the conversation is managed by the server.",
    "reasoning": "Reasoning controls are not supported.",
    "temperature": "Sampling parameters are not supported.",
    "top_p": "Sampling parameters are not supported.",
    "max_output_tokens": "Output limits are configured by the platform.",
    "max_tool_calls": "Tools are configured by the platform.",
    "parallel_tool_calls": "Tools are configured by the platform.",
    "text": "Structured output formats are not supported.",
    "truncation": "Context management is performed by the server.",
    "include": "Optional output expansions are not supported.",
    "prompt": "Prompt templates are not supported.",
    "service_tier": "Service tiers are not supported.",
    "safety_identifier": "Not supported.",
    "prompt_cache_key": "Not supported.",
    "stream_options": "Streaming is not supported.",
}


class ResponsesError(Exception):
    """An error with an HTTP status and an OpenAI-shaped body."""

    def __init__(self, status: int, code: str, message: str, *, param: str | None = None,
                 error_type: str = "invalid_request_error") -> None:
        super().__init__(message)
        self.status, self.code, self.message = status, code, message
        self.param, self.error_type = param, error_type

    def body(self) -> JSON:
        return {"error": {"message": self.message, "type": self.error_type,
                          "param": self.param, "code": self.code}}


@dataclass(frozen=True, slots=True)
class Principal:
    """An authenticated caller. Every response and conversation is bound to ``id``.

    ``identity`` is the trusted execution context (agent, project, sandbox) stamped on the
    conversations this principal creates; it comes from your authentication layer, never
    from the request. ``models`` narrows the service's model list for this caller.
    """

    id: str
    identity: ExecutionIdentity | None = None
    models: frozenset[str] | None = None

    def __post_init__(self) -> None:
        if not 1 <= len(self.id) <= 128:
            raise ValueError("Principal.id must contain 1..128 characters")


Authenticator = Callable[[Mapping[str, str]], Awaitable[Principal | None]]


class BearerTokenAuthenticator:
    """Static bearer tokens mapped to principals, compared in constant time.

    Tokens are kept as SHA-256 digests, never logged, and never echoed. Replace it with
    your own :data:`Authenticator` (JWT, mTLS identity, ...) for anything beyond a
    single-host deployment.
    """

    def __init__(self, tokens: Mapping[str, Principal]) -> None:
        if not tokens:
            raise ValueError("At least one API token is required")
        self._entries = [(hashlib.sha256(token.encode()).digest(), principal)
                         for token, principal in tokens.items()]

    async def __call__(self, headers: Mapping[str, str]) -> Principal | None:
        value = headers.get("authorization", "")
        scheme, _, token = value.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None
        digest = hashlib.sha256(token.strip().encode()).digest()
        match: Principal | None = None
        for stored, principal in self._entries:  # no early exit: constant work
            if hmac.compare_digest(stored, digest):
                match = principal
        return match


@dataclass(frozen=True, slots=True)
class ResponsesConfig:
    models: frozenset[str] = frozenset({"continuum-local"})
    max_body_bytes: int = 1_000_000
    max_input_chars: int = 100_000
    max_metadata_items: int = 16
    # ``reject`` refuses a request that carries `instructions`; ``ignore`` drops them. The
    # agent's instructions come from its trusted profile either way, never from a client.
    instructions: Literal["reject", "ignore"] = "reject"
    cancel_wait_seconds: float = 5.0
    # How often a response whose conversation is leased by someone else (typically a server
    # that was killed and whose lease has not expired yet) retries taking it over.
    busy_retry_seconds: float = 1.0
    required_content_type: str = "application/json"

    def __post_init__(self) -> None:
        if not self.models:
            raise ValueError("At least one public model name is required")
        if self.max_body_bytes < 1024 or self.max_input_chars < 1 or self.busy_retry_seconds <= 0:
            raise ValueError("Limits are too small")


@dataclass(frozen=True, slots=True)
class _Parsed:
    model: str
    input_text: str
    previous_response_id: str | None
    background: bool
    metadata: JSON
    request_hash: str
    attachments: tuple[Attachment, ...] = ()


class ResponsesService:
    """Create, retrieve and cancel responses on top of an open :class:`AgentSDK`."""

    def __init__(self, sdk: AgentSDK, config: ResponsesConfig | None = None) -> None:
        self.sdk = sdk
        self.config = config or ResponsesConfig()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closed = False
        attachments = sdk.config.attachments
        if attachments.enabled:
            # The body limit must leave room for one base64-encoded maximum-size file,
            # or the largest legal attachment is rejected before its own limits apply.
            required = (attachments.max_bytes_per_file * 4 + 2) // 3 + 1024
            if self.config.max_body_bytes < required:
                logger.warning("responses_body_limit_too_small", extra={
                    "operation": "responses", "max_body_bytes": self.config.max_body_bytes,
                    "required_bytes": required})

    # -- lifecycle ----------------------------------------------------------- #
    async def start(self) -> None:
        """Re-drive responses that were unfinished when a previous process stopped."""
        for row in await self.sdk.store.responses.unfinished():
            self._launch(row["id"])

    async def close(self) -> None:
        self._closed = True
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    # -- validation ------------------------------------------------------------ #
    def parse(self, body: Any, principal: Principal) -> _Parsed:
        if not isinstance(body, dict):
            raise ResponsesError(400, "invalid_request", "The request body must be a JSON object")
        for name in body:
            if name in _REFUSED_FEATURES:
                if body[name] in (None, [], {}) and name in {"tools", "include"}:
                    continue
                raise ResponsesError(400, "unsupported_parameter",
                                     f"'{name}' is not supported. {_REFUSED_FEATURES[name]}",
                                     param=name)
            if name not in _SUPPORTED_FIELDS:
                raise ResponsesError(400, "unknown_parameter",
                                     f"Unknown parameter: '{name}'.", param=name)
        if body.get("stream") not in (None, False):
            raise ResponsesError(
                400, "unsupported_stream",
                "Streaming is not supported: the underlying model client returns complete "
                "responses, and token deltas are not fabricated. Use background=true and "
                "poll GET /v1/responses/{id}.", param="stream")
        if body.get("store") not in (None, True):
            raise ResponsesError(400, "unsupported_parameter",
                                 "Responses are always stored; 'store' must be true.",
                                 param="store")
        if body.get("instructions") is not None and self.config.instructions == "reject":
            raise ResponsesError(
                400, "unsupported_parameter",
                "Per-request instructions are not accepted: the agent's instructions come from "
                "its trusted profile.", param="instructions")
        if body.get("user") is not None and not isinstance(body["user"], str):
            raise ResponsesError(400, "invalid_type", "'user' must be a string", param="user")
        model = body.get("model")
        if not isinstance(model, str) or not model:
            raise ResponsesError(400, "missing_required_parameter",
                                 "'model' is required", param="model")
        allowed = self.config.models if principal.models is None \
            else self.config.models & principal.models
        if model not in allowed:
            raise ResponsesError(404, "model_not_found",
                                 f"The model '{model[:80]}' does not exist or you do not have "
                                 "access to it.", param="model")
        previous = body.get("previous_response_id")
        if previous is not None and (not isinstance(previous, str) or not _ID.match(previous)):
            raise ResponsesError(404, "previous_response_not_found",
                                 "The previous response was not found.",
                                 param="previous_response_id")
        background = body.get("background", False)
        if not isinstance(background, bool):
            raise ResponsesError(400, "invalid_type", "'background' must be a boolean",
                                 param="background")
        metadata = body.get("metadata") or {}
        if (not isinstance(metadata, dict) or len(metadata) > self.config.max_metadata_items
                or any(not isinstance(k, str) or not 1 <= len(k) <= 64
                       or not isinstance(v, str) or len(v) > 512 for k, v in metadata.items())):
            raise ResponsesError(
                400, "invalid_metadata",
                f"'metadata' must hold at most {self.config.max_metadata_items} string pairs "
                "(keys up to 64 characters, values up to 512).", param="metadata")
        text, attachments = self._input_text(body.get("input"))
        request_hash = hashlib.sha256(json_text({
            "model": model, "input": text, "previous": previous,
            "background": background, "metadata": metadata,
            "attachments": [hashlib.sha256(item.data).hexdigest()
                            for item in attachments]}).encode()).hexdigest()
        return _Parsed(model, text, previous, background, metadata, request_hash,
                       tuple(attachments))

    def _input_text(self, value: Any) -> tuple[str, list[Attachment]]:
        attachments: list[Attachment] = []
        if isinstance(value, str):
            parts = [value]
        elif isinstance(value, list) and value:
            parts = []
            for index, item in enumerate(value):
                param = f"input[{index}]"
                if not isinstance(item, dict):
                    raise ResponsesError(400, "invalid_input", "Input items must be objects",
                                         param=param)
                if item.get("type", "message") != "message":
                    raise ResponsesError(
                        400, "unsupported_content_type",
                        f"Input item type '{str(item.get('type'))[:40]}' is not supported.",
                        param=param)
                if item.get("role") != "user":
                    raise ResponsesError(
                        400, "unsupported_role",
                        "Only user input is accepted. System, developer and assistant "
                        "messages cannot be supplied by a client.", param=param + ".role")
                content = item.get("content")
                if isinstance(content, str):
                    parts.append(content)
                elif isinstance(content, list):
                    for part in content:
                        if not isinstance(part, dict):
                            raise ResponsesError(400, "invalid_input",
                                                 "Content parts must be objects",
                                                 param=param + ".content")
                        kind = part.get("type")
                        if kind == "input_text" and isinstance(part.get("text"), str):
                            parts.append(part["text"])
                            continue
                        if kind == "input_image" and isinstance(part.get("image_url"), str):
                            media_type, data = self._decode_data_url(
                                part["image_url"], param + ".content")
                            attachments.append(Attachment(data, media_type))
                            continue
                        if kind == "input_file":
                            if part.get("file_id") is not None:
                                raise ResponsesError(
                                    400, "unsupported_file_reference",
                                    "file_id references are not supported; send file_data.",
                                    param=param + ".content")
                            file_data = part.get("file_data")
                            if not isinstance(file_data, str):
                                raise ResponsesError(
                                    400, "invalid_input", "input_file requires file_data",
                                    param=param + ".content")
                            media_type, data = self._decode_data_url(
                                file_data, param + ".content")
                            attachments.append(Attachment(
                                data, media_type,
                                part.get("filename") if isinstance(part.get("filename"), str)
                                else None))
                            continue
                        raise ResponsesError(
                            400, "unsupported_content_type",
                            "Only input_text, input_image and input_file are supported.",
                            param=param + ".content")
                else:
                    raise ResponsesError(400, "invalid_input", "Message content is required",
                                         param=param + ".content")
        else:
            raise ResponsesError(400, "missing_required_parameter",
                                 "'input' must be a non-empty string or list", param="input")
        text = "\n\n".join(parts)
        if not text.strip():
            raise ResponsesError(400, "invalid_input", "Input must not be empty", param="input")
        if len(text) > self.config.max_input_chars:
            raise ResponsesError(
                413, "input_too_large",
                f"Input exceeds {self.config.max_input_chars} characters", param="input")
        return text, attachments

    @staticmethod
    def _decode_data_url(value: str, param: str) -> tuple[str, bytes]:
        """Decode a strict ``data:<type>;base64,<payload>`` URL.

        The server never fetches a URL: a remote reference would make the endpoint an
        SSRF primitive. Invalid padding and characters are rejected rather than ignored.
        """
        if not value.startswith("data:"):
            raise ResponsesError(
                400, "url_not_allowed",
                "This server does not fetch URLs; send a base64 data URL.", param=param)
        header, _, payload = value.partition(",")
        if ";base64" not in header or not header.startswith("data:"):
            raise ResponsesError(400, "invalid_data_url",
                                 "A base64 data URL is required.", param=param)
        media_type = header[len("data:"):].split(";", 1)[0].strip().lower()
        if not media_type:
            raise ResponsesError(400, "invalid_data_url",
                                 "A data URL must declare a media type.", param=param)
        try:
            data = base64.b64decode(payload, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ResponsesError(400, "invalid_base64",
                                 "The data URL payload is not valid base64.",
                                 param=param) from exc
        return media_type, data

    # -- operations ------------------------------------------------------------- #
    async def create(self, principal: Principal, body: Any, *,
                     idempotency_key: str | None = None) -> JSON:
        parsed = self.parse(body, principal)
        repo = self.sdk.store.responses
        if parsed.previous_response_id is not None:
            previous = await repo.get(parsed.previous_response_id)
            if previous is None or previous["principal_id"] != principal.id:
                raise ResponsesError(404, "previous_response_not_found",
                                     "The previous response was not found.",
                                     param="previous_response_id")
            conversation_id = previous["conversation_id"]
        else:
            conversation_id = "rc_" + uuid4().hex
            await self.sdk.as_owner(principal.id).create_conversation(conversation_id, identity=principal.identity)
        created = await repo.create(
            principal_id=principal.id, conversation_id=conversation_id, model=parsed.model,
            input_text=parsed.input_text, background=parsed.background,
            metadata=parsed.metadata, request_hash=parsed.request_hash,
            previous_response_id=parsed.previous_response_id, idempotency_key=idempotency_key)
        outcome = created["outcome"]
        if outcome == "replayed":
            return await self._present(await self._refresh(created["row"]))
        if outcome == "idempotency_mismatch":
            raise ResponsesError(409, "idempotency_key_reused",
                                 "This Idempotency-Key was already used with a different request.")
        if outcome == "unknown_previous":
            raise ResponsesError(404, "previous_response_not_found",
                                 "The previous response was not found.",
                                 param="previous_response_id")
        if outcome == "previous_not_completed":
            raise ResponsesError(
                409, "previous_response_not_completed",
                "The previous response has not completed; wait for it before continuing.",
                param="previous_response_id")
        if outcome == "fork":
            raise ResponsesError(
                409, "conversation_fork_unsupported",
                "This response already has a continuation. Conversations are linear: continue "
                "from the latest response.", param="previous_response_id")
        if outcome != "created":
            raise ResponsesError(400, "invalid_request", "The request could not be created")
        row = created["row"]
        try:
            run = await self.sdk.as_owner(principal.id).enqueue(
                conversation_id, parsed.input_text, request_id=row["id"],
                correlation_id=row["id"], attachments=parsed.attachments)
        except PendingRun:
            # Nothing ran: release the response's place in the lineage so a retry works.
            await repo.discard(row["id"])
            raise ResponsesError(
                409, "conversation_busy",
                "The conversation has an unfinished run; retry after it completes.") from None
        except (ValueError, ConfigurationError) as exc:
            await repo.discard(row["id"])
            raise ResponsesError(400, "invalid_attachment", str(exc),
                                 param="input") from None
        except (AttachmentUnavailable, OSError):
            # Attachment storage is unavailable or corrupt. Nothing ran, so release the
            # response's place in the lineage and report the storage failure cleanly
            # instead of leaking a traceback to the caller.
            await repo.discard(row["id"])
            raise ResponsesError(
                503, "attachment_storage_unavailable",
                "Attachment storage is unavailable; retry later.", param="input") from None
        await repo.update(row["id"], run_id=run.run_id)
        task = self._launch(row["id"])
        if parsed.background:
            return await self._present(await self._row(row["id"]))
        if task is not None:
            # The execution is its own task: if this HTTP call is cancelled (the client
            # disconnected), `wait` stops waiting and the task keeps running.
            await asyncio.wait({task})
        return await self._present(await self._refresh(await self._row(row["id"])))

    async def get(self, principal: Principal, response_id: str) -> JSON:
        return await self._present(await self._refresh(await self._owned(principal, response_id)))

    async def cancel(self, principal: Principal, response_id: str) -> JSON:
        row = await self._owned(principal, response_id)
        if not row["background"]:
            raise ResponsesError(
                400, "cannot_cancel_synchronous_response",
                "Only responses created with background=true can be cancelled.")
        row = await self._refresh(row)
        if row["status"] in TERMINAL_RESPONSE_STATES:
            return await self._present(row)
        await self.sdk.store.responses.update(row["id"], cancel_requested=True)
        try:
            await self.sdk.as_owner(principal.id).cancel(row["conversation_id"], reason="response cancelled")
        except AgentError:
            logger.warning("response_cancel_failed", extra={"operation": "response_cancel"})
        deadline = time.monotonic() + self.config.cancel_wait_seconds
        while time.monotonic() < deadline:
            row = await self._refresh(await self._row(row["id"]))
            if row["status"] in TERMINAL_RESPONSE_STATES:
                break
            await asyncio.sleep(0.05)
        return await self._present(row)

    # -- execution ----------------------------------------------------------------- #
    def _launch(self, response_id: str) -> asyncio.Task[None] | None:
        if self._closed or response_id in self._tasks:
            return self._tasks.get(response_id)
        task = asyncio.create_task(self._drive(response_id), name=f"response-{response_id[:12]}")
        self._tasks[response_id] = task
        task.add_done_callback(lambda t: (self._tasks.pop(response_id, None),
                                          t.cancelled() or t.exception()))
        return task

    async def _drive(self, response_id: str) -> None:
        """Run the response's run to its next resting point, independent of any HTTP call."""
        repo = self.sdk.store.responses
        row = await self._row(response_id)
        if row["status"] in TERMINAL_RESPONSE_STATES:
            return
        await repo.update(response_id, status="in_progress", only_if=("queued", "in_progress"))
        try:
            if row["run_id"] is None:
                # A crash between creating the response and creating its run. The request
                # ID makes this idempotent: it finds the run if one was in fact created.
                run = await self.sdk.as_owner(row["principal_id"]).enqueue(row["conversation_id"], row["input_text"],
                                             request_id=row["id"], correlation_id=row["id"])
                await repo.update(response_id, run_id=run.run_id)
            result = await self._resume_when_free(response_id, row["conversation_id"])
            if result is None:
                return  # finished (or failed) elsewhere while we waited
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("response_run_failed", extra={
                "operation": "response", "error_type": type(exc).__name__})
            await self._fail(response_id, "server_error",
                             f"The run failed ({type(exc).__name__}). The response is terminal.")
            return
        if result.status == "completed":
            await self._refresh(await self._row(response_id))

    async def _resume_when_free(self, response_id: str, conversation_id: str) -> Any:
        """Resume the run, waiting out a lease held by another (possibly dead) worker.

        A server that was killed keeps its conversation lease until the TTL expires, so a
        restarted server's first attempt is refused. Giving up there would strand the
        response, so retry until the run is ours, or the response ends elsewhere. A live
        worker that really owns it simply finishes it; ``_refresh`` then reports the result.
        """
        while True:
            try:
                row = await self._row(response_id)
                return await self.sdk.as_owner(row["principal_id"]).resume(conversation_id)
            except ConversationBusy:
                row = await self._refresh(await self._row(response_id))
                if row["status"] in TERMINAL_RESPONSE_STATES:
                    return None
                await asyncio.sleep(self.config.busy_retry_seconds)

    async def _fail(self, response_id: str, code: str, message: str) -> None:
        await self.sdk.store.responses.update(
            response_id, status="failed", error={"code": code, "message": message},
            completed_at=time.time())

    async def _refresh(self, row: JSON) -> JSON:
        """Derive a non-terminal response's state from its run, so progress made by any
        worker (including an external scheduler) is reflected without a callback."""
        if row["status"] in TERMINAL_RESPONSE_STATES:
            return row
        run_id = row["run_id"]
        if run_id is None:
            run = await self.sdk.store.call(lambda conn: _find_run(conn, row), write=False)
            if run is None:
                return row
            run_id = run["id"]
            await self.sdk.store.responses.update(row["id"], run_id=run_id)
        else:
            run = await self.sdk.store.get_run(run_id)
        status = run["status"]
        if status == "completed":
            usage = await self._usage(run_id)
            output = await self._output(row, run)
            updated = await self.sdk.store.responses.update(
                row["id"], status="completed", output=output, usage=usage,
                completed_at=time.time())
            return updated or await self._row(row["id"])
        if status == "cancelled":
            updated = await self.sdk.store.responses.update(
                row["id"], status="cancelled", completed_at=time.time())
            return updated or await self._row(row["id"])
        if row["status"] == "queued" and status not in {"queued"}:
            await self.sdk.store.responses.update(row["id"], status="in_progress")
            row = await self._row(row["id"])
        # Derived on every read and never stored: the run is host-resumable, so the
        # response must stay non-terminal and report the pause only while it lasts.
        if status in {"paused", "needs_recovery", "failed"}:
            reason = run.get("reason") or status
            if not (status == "paused" and reason == "awaiting_background_jobs"):
                return {**row, "_paused_reason": reason}
        return row

    async def _output(self, row: JSON, run: JSON) -> list[JSON]:
        message_id = run.get("final_message_id")
        text = ""
        if message_id is not None:
            messages = await self.sdk.store.read_messages(
                row["conversation_id"], message_id, message_id)
            text = messages[0].content if messages else ""
        return [{"type": "message",
                 "id": "msg_" + hashlib.sha256(row["id"].encode()).hexdigest()[:48],
                 "status": "completed", "role": "assistant",
                 "content": [{"type": "output_text", "text": text, "annotations": []}]}]

    async def _usage(self, run_id: str) -> JSON | None:
        """Sum provider-reported usage only; never report an estimate as usage."""
        totals = {"input": 0, "output": 0, "total": 0, "cached": 0, "reasoning": 0}
        reported = False
        for record in await self.sdk.store.responses.run_usage(run_id):
            if record.get("usage_source") != "provider":
                continue
            reported = True
            for key, field_name in (("input", "input_tokens"), ("output", "output_tokens"),
                                    ("total", "total_tokens"), ("cached", "cached_tokens"),
                                    ("reasoning", "reasoning_tokens")):
                value = record.get(field_name)
                if isinstance(value, int):
                    totals[key] += value
        if not reported:
            return None
        return {"input_tokens": totals["input"],
                "input_tokens_details": {"cached_tokens": totals["cached"]},
                "output_tokens": totals["output"],
                "output_tokens_details": {"reasoning_tokens": totals["reasoning"]},
                "total_tokens": totals["total"] or totals["input"] + totals["output"]}

    # -- rows --------------------------------------------------------------------------- #
    async def _row(self, response_id: str) -> JSON:
        row = await self.sdk.store.responses.get(response_id)
        if row is None:
            raise ResponsesError(404, "response_not_found", "The response was not found.")
        return row

    async def _owned(self, principal: Principal, response_id: str) -> JSON:
        # A malformed ID, a missing one and another principal's are indistinguishable.
        if not _ID.match(response_id):
            raise ResponsesError(404, "response_not_found", "The response was not found.")
        row = await self.sdk.store.responses.get(response_id)
        if row is None or row["principal_id"] != principal.id:
            raise ResponsesError(404, "response_not_found", "The response was not found.")
        return row

    async def _present(self, row: JSON) -> JSON:
        """The public Responses object. Internal IDs and reasoning are never included."""
        completed = row["status"] == "completed"
        return {
            "id": row["id"], "object": "response", "created_at": int(row["created_at"]),
            "status": row["status"], "background": bool(row["background"]),
            "completed_at": int(row["completed_at"]) if row["completed_at"] else None,
            "error": row["error"],
            # Deliberate extension: while a run is paused for host action the response
            # stays in_progress and names why, so a client can tell it from progress.
            "incomplete_details": ({"reason": row["_paused_reason"]}
                                   if row.get("_paused_reason") else None),
            "instructions": None,
            "max_output_tokens": None, "max_tool_calls": None,
            "metadata": dict(row["metadata"] or {}), "model": row["model"],
            "output": row["output"] if completed and row["output"] else [],
            "parallel_tool_calls": False, "previous_response_id": row["previous_response_id"],
            "reasoning": {"effort": None, "summary": None}, "store": True,
            "temperature": None, "text": {"format": {"type": "text"}}, "tool_choice": "auto",
            "tools": [], "top_p": None, "truncation": "disabled",
            "usage": row["usage"] if completed else None, "user": None,
        }


def _find_run(conn: Any, row: JSON) -> JSON | None:
    """Recover the run of a response whose mapping write was lost to a crash."""
    from sqlalchemy import select

    from . import schema as s
    found = conn.execute(select(s.runs).where(
        s.runs.c.conversation_id == row["conversation_id"],
        s.runs.c.request_id == row["id"])).mappings().first()
    return dict(found) if found else None


# --------------------------------------------------------------------------- #
# ASGI application
# --------------------------------------------------------------------------- #
Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


@dataclass
class _Request:
    method: str
    path: str
    headers: dict[str, str]
    query: dict[str, list[str]] = field(default_factory=dict)
    body: bytes = b""


def create_responses_app(service: ResponsesService, authenticator: Authenticator
                         ) -> Callable[[Scope, Receive, Send], Awaitable[None]]:
    """Build the ASGI application. Authentication is mandatory: there is no open mode."""
    config = service.config

    async def respond(send: Send, status: int, payload: JSON,
                      headers: list[tuple[bytes, bytes]] | None = None) -> None:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
        await send({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"), *(headers or [])]})
        await send({"type": "http.response.body", "body": body})

    async def read_body(receive: Receive, declared: int | None) -> bytes:
        if declared is not None and declared > config.max_body_bytes:
            raise ResponsesError(413, "request_too_large", "The request body is too large")
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                raise ResponsesError(400, "client_disconnected", "The client disconnected")
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > config.max_body_bytes:
                raise ResponsesError(413, "request_too_large", "The request body is too large")
            chunks.append(chunk)
            if not message.get("more_body"):
                return b"".join(chunks)

    async def handle(request: _Request, receive: Receive) -> tuple[int, JSON, list[tuple[bytes, bytes]]]:
        principal = await authenticator(request.headers)
        if principal is None:
            return 401, ResponsesError(
                401, "invalid_api_key", "Invalid or missing credentials.",
                error_type="authentication_error").body(), [
                (b"www-authenticate", b"Bearer")]
        path = request.path.rstrip("/") or "/"
        parts = path.split("/")
        if path == "/v1/responses":
            if request.method != "POST":
                return 405, ResponsesError(405, "method_not_allowed",
                                           "Use POST for this endpoint").body(), [
                    (b"allow", b"POST")]
            content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if content_type != config.required_content_type:
                return 415, ResponsesError(
                    415, "unsupported_media_type",
                    f"Content-Type must be {config.required_content_type}").body(), []
            declared = request.headers.get("content-length")
            body = await read_body(receive, int(declared) if declared and declared.isdigit()
                                   else None)
            try:
                payload = json.loads(body)
            except (ValueError, UnicodeDecodeError):
                raise ResponsesError(400, "invalid_json", "The body is not valid JSON") from None
            key = request.headers.get("idempotency-key")
            if key is not None and not _IDEMPOTENCY.match(key):
                raise ResponsesError(400, "invalid_idempotency_key",
                                     "Idempotency-Key must be 1..128 printable characters")
            return 200, await service.create(principal, payload, idempotency_key=key), []
        if len(parts) == 4 and parts[:3] == ["", "v1", "responses"]:
            if request.method != "GET":
                return 405, ResponsesError(405, "method_not_allowed",
                                           "Use GET for this endpoint").body(), [
                    (b"allow", b"GET")]
            for name, values in request.query.items():
                if name == "stream" and values == ["false"]:
                    continue
                raise ResponsesError(400, "unsupported_parameter",
                                     f"Query parameter '{name[:40]}' is not supported.",
                                     param=name[:40])
            return 200, await service.get(principal, parts[3]), []
        if len(parts) == 5 and parts[:3] == ["", "v1", "responses"] and parts[4] == "cancel":
            if request.method != "POST":
                return 405, ResponsesError(405, "method_not_allowed",
                                           "Use POST for this endpoint").body(), [
                    (b"allow", b"POST")]
            return 200, await service.cancel(principal, parts[3]), []
        raise ResponsesError(404, "not_found", "Unknown endpoint")

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    try:
                        await service.start()
                        await send({"type": "lifespan.startup.complete"})
                    except Exception as exc:  # pragma: no cover - startup failure
                        await send({"type": "lifespan.startup.failed",
                                    "message": type(exc).__name__})
                        return
                elif message["type"] == "lifespan.shutdown":
                    await service.close()
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        query = parse_qs(scope.get("query_string", b"").decode("latin-1"),
                         keep_blank_values=True)
        request = _Request(scope["method"].upper(), scope["path"], headers, query)
        try:
            status, payload, extra = await handle(request, receive)
            await respond(send, status, payload, extra)
        except ResponsesError as exc:
            await respond(send, exc.status, exc.body())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("responses_request_failed", extra={
                "operation": "responses", "error_type": type(exc).__name__})
            await respond(send, 500, ResponsesError(
                500, "server_error", "The server could not process the request.",
                error_type="server_error").body())

    return app
