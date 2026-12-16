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
import os
import re
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, MutableMapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial, wraps
from typing import Any, Literal
from urllib.parse import parse_qs, quote
from uuid import uuid4

from . import isolation
from .async_utils import blocking
from .attachments import AttachmentUnavailable
from .errors import (
    AgentError,
    ArchiveUnavailable,
    ConfigurationError,
    ConversationBusy,
    PendingRun,
    UnknownConversation,
)
from .responses_store import TERMINAL_RESPONSE_STATES
from .sdk import AgentSDK
from .types import JSON, Attachment, ExecutionIdentity, FileRef, json_text

logger = logging.getLogger("perennial_agent")

_ID = re.compile(r"^resp_[0-9a-f]{48}$")
_IDEMPOTENCY = re.compile(r"^[\x21-\x7e]{1,128}$")
# Everything the adapter understands. Anything else is refused by name, never ignored.
_SUPPORTED_FIELDS = frozenset({"model", "input", "previous_response_id", "conversation",
                               "background", "metadata", "store", "instructions", "stream",
                               "user"})
_REFUSED_FEATURES = {
    "tools": "Tools are configured by the platform; a client cannot add them.",
    "tool_choice": "Tools are configured by the platform; a client cannot choose them.",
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
    models: frozenset[str] = frozenset({"perennial-local"})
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
    attachments: tuple[Attachment | FileRef, ...] = ()
    conversation_id: str | None = None


def _conversation_access(method):
    @wraps(method)
    async def wrapped(self, principal, conversation_id, *args, **kwargs):
        async with self._access(principal.id, conversation_id):
            return await method(self, principal, conversation_id, *args, **kwargs)
    return wrapped


def _response_access(method):
    @wraps(method)
    async def wrapped(self, principal, response_id, *args, **kwargs):
        row = await self._owned(principal, response_id)
        async with self._access(principal.id, row["conversation_id"], row["_generation"]):
            return await method(self, principal, response_id, *args, **kwargs)
    return wrapped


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

    @asynccontextmanager
    async def _access(self, owner, cid, generation=None):
        current = isolation.access.get()
        guard = (current if current is not None and current.store is self.sdk.store
                 and current.cid == cid and current.owner == owner else
                 isolation.Access(self.sdk.store, cid, owner, generation=generation))
        token = isolation.access.set(guard)
        try:
            yield
        except (UnknownConversation, ConfigurationError):
            raise ResponsesError(404, "conversation_not_found", "The conversation was not found.") from None
        finally:
            isolation.access.reset(token)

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
        conversation_value = body.get("conversation")
        conversation_id: str | None = None
        if conversation_value is not None:
            if previous is not None:
                raise ResponsesError(
                    400, "invalid_request",
                    "'conversation' and 'previous_response_id' are mutually exclusive.")
            if isinstance(conversation_value, str):
                conversation_id = conversation_value
            elif (isinstance(conversation_value, dict)
                  and isinstance(conversation_value.get("id"), str)):
                conversation_id = conversation_value["id"]
            else:
                raise ResponsesError(400, "invalid_type",
                                     "'conversation' must be an ID or {\"id\": ...}.",
                                     param="conversation")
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
        # The definitive request hash is computed asynchronously in ``create`` once a
        # file_id's content digest is known; this placeholder never reaches storage.
        request_hash = hashlib.sha256(json_text({
            "model": model, "input": text, "previous": previous,
            "conversation": conversation_id,
            "background": background, "metadata": metadata,
            "attachments": [hashlib.sha256(item.data).hexdigest()
                            if isinstance(item, Attachment) else "file:" + item.file_id
                            for item in attachments]}).encode()).hexdigest()
        return _Parsed(model, text, previous, background, metadata, request_hash,
                       tuple(attachments), conversation_id)

    def _input_text(self, value: Any) -> tuple[str, list[Attachment | FileRef]]:
        attachments: list[Attachment | FileRef] = []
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
                        if kind == "input_image":
                            file_id = part.get("file_id")
                            if file_id is not None:
                                if not isinstance(file_id, str) or not file_id:
                                    raise ResponsesError(
                                        400, "invalid_input", "file_id must be a string",
                                        param=param + ".content")
                                attachments.append(FileRef(file_id))
                                continue
                            if not isinstance(part.get("image_url"), str):
                                raise ResponsesError(
                                    400, "invalid_input",
                                    "input_image requires image_url or file_id",
                                    param=param + ".content")
                            media_type, data = self._decode_data_url(
                                part["image_url"], param + ".content")
                            attachments.append(Attachment(data, media_type))
                            continue
                        if kind == "input_file":
                            if part.get("file_id") is not None:
                                file_id = part["file_id"]
                                if not isinstance(file_id, str) or not file_id:
                                    raise ResponsesError(
                                        400, "invalid_input", "file_id must be a string",
                                        param=param + ".content")
                                attachments.append(FileRef(file_id))
                                continue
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
    async def _request_hash(self, principal: Principal, parsed: _Parsed) -> str:
        digests: list[str] = []
        for item in parsed.attachments:
            if isinstance(item, FileRef):
                try:
                    row = await self.sdk._get_file(principal.id, item.file_id)
                except ValueError:
                    raise ResponsesError(
                        404, "file_not_found", "The file was not found.",
                        param="input") from None
                digests.append(row["sha256"])
            else:
                digests.append(hashlib.sha256(item.data).hexdigest())
        return hashlib.sha256(json_text({
            "model": parsed.model, "input": parsed.input_text,
            "previous": parsed.previous_response_id,
            "conversation": parsed.conversation_id,
            "background": parsed.background,
            "metadata": parsed.metadata, "attachments": digests}).encode()).hexdigest()

    async def create(self, principal: Principal, body: Any, *,
                     idempotency_key: str | None = None) -> JSON:
        parsed = self.parse(body, principal)
        request_hash = await self._request_hash(principal, parsed)
        repo = self.sdk.store.responses
        created_conversation_here = False
        if parsed.previous_response_id is not None:
            previous = await repo.get(parsed.previous_response_id)
            if previous is None or previous["principal_id"] != principal.id:
                raise ResponsesError(404, "previous_response_not_found",
                                     "The previous response was not found.",
                                     param="previous_response_id")
            conversation_id = previous["conversation_id"]
            generation = previous["_generation"]
        elif parsed.conversation_id is not None:
            selected = await self._owned_conversation(principal, parsed.conversation_id)
            generation = selected["archive_namespace"]
            conversation_id = parsed.conversation_id
        else:
            conversation_id = "conv_" + uuid4().hex
            selected = await self.sdk.as_owner(principal.id).create_conversation(
                conversation_id, identity=principal.identity)
            generation = selected["archive_namespace"]
            created_conversation_here = True

        try:
            prepared, created_files = await self.sdk._resolve_attachments(principal.id, list(parsed.attachments))
        except (ValueError, ConfigurationError, AttachmentUnavailable, OSError) as exc:
            if created_conversation_here:
                await self.sdk.store.delete_conversation_if_empty(conversation_id, principal.id)
            raise ResponsesError(400 if isinstance(exc, (ValueError, ConfigurationError)) else 503,
                "invalid_attachment" if isinstance(exc, (ValueError, ConfigurationError)) else "attachment_storage_unavailable",
                "The input attachments could not be accepted.", param="input") from None

        async def abandon(reason: ResponsesError) -> ResponsesError:
            # A request that produced no response must also remove the conversation it
            # created (a fresh one, or a branch). Otherwise it appears in a list and
            # blocks deletion of its parent.
            if created_conversation_here:
                await self.sdk.store.delete_conversation_if_empty(
                    conversation_id, principal.id)
            await self.sdk._delete_uploaded_files(created_files)
            return reason

        try:
            created = await repo.create(
                principal_id=principal.id, conversation_id=conversation_id,
                model=parsed.model, input_text=parsed.input_text,
                background=parsed.background, metadata=parsed.metadata,
                request_hash=request_hash,
                previous_response_id=parsed.previous_response_id,
                idempotency_key=idempotency_key,
                new_conversation=created_conversation_here, files=prepared, expected_generation=generation)
        except (UnknownConversation, ConfigurationError):
            await self.sdk._delete_uploaded_files(created_files)
            raise ResponsesError(404, "conversation_not_found", "The conversation was not found.") from None
        except ValueError as exc:
            raise await abandon(ResponsesError(
                400, "not_branchable", str(exc), param="previous_response_id")) from exc
        except PendingRun as exc:
            raise await abandon(
                ResponsesError(409, "conversation_busy", str(exc))) from exc
        except BaseException:
            await self.sdk._delete_uploaded_files(created_files)
            raise
        outcome = created["outcome"]
        if outcome != "created":
            await self.sdk._delete_uploaded_files(created_files)
        if outcome in {"replayed", "idempotency_mismatch", "unknown_previous",
                       "previous_not_completed", "not_branchable", "sequence_conflict"}:
            if created_conversation_here:
                await self.sdk.store.delete_conversation_if_empty(
                    conversation_id, principal.id)
        if outcome == "replayed":
            prior = created["row"]
            async with self._access(principal.id, prior["conversation_id"], prior["_generation"]):
                return await self._present(await self._refresh(prior))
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
        if outcome == "not_branchable":
            raise ResponsesError(
                400, "not_branchable",
                "The previous response cannot be branched.", param="previous_response_id")
        if outcome == "sequence_conflict":
            raise ResponsesError(
                409, "conversation_busy",
                "Another response was appended to the conversation; retry.")
        if outcome != "created":
            raise ResponsesError(400, "invalid_request", "The request could not be created")
        row = created["row"]
        async with self._access(principal.id, row["conversation_id"], row["_generation"]):
            return await self._accept(principal, parsed, row, bool(created.get("created_conversation")), created_files)

    async def _accept(self, principal, parsed, row, response_created_conversation, created_files):
        repo = self.sdk.store.responses
        conversation_id = row["conversation_id"]

        async def discard_response() -> None:
            await repo.discard(row["id"])
            await self.sdk._delete_uploaded_files(created_files)
            if response_created_conversation:
                await self.sdk.store.delete_conversation_if_empty(
                    conversation_id, principal.id)

        try:
            run = await self.sdk.as_owner(principal.id).enqueue(
                conversation_id, parsed.input_text, request_id=row["id"],
                correlation_id=row["id"], attachments=[FileRef(fid) for fid in row["input_files"]])
        except (PendingRun, ConversationBusy):
            # Nothing ran: release the response's place in the lineage so a retry works.
            await discard_response()
            raise ResponsesError(
                409, "conversation_busy",
                "The conversation has an unfinished run; retry after it completes.") from None
        except (ValueError, ConfigurationError) as exc:
            await discard_response()
            raise ResponsesError(400, "invalid_attachment", str(exc),
                                 param="input") from None
        except (AttachmentUnavailable, OSError):
            # Attachment storage is unavailable or corrupt. Nothing ran, so release the
            # response's place in the lineage and report the storage failure cleanly
            # instead of leaking a traceback to the caller.
            await discard_response()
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

    @_response_access
    async def get(self, principal: Principal, response_id: str) -> JSON:
        return await self._present(await self._refresh(await self._owned(principal, response_id)))

    # -- files ------------------------------------------------------------------ #
    @staticmethod
    def file_object(row: JSON) -> JSON:
        return {"id": row["id"], "object": "file", "bytes": int(row["byte_size"]),
                "created_at": int(row["created_at"]),
                "filename": row.get("filename"), "purpose": row["purpose"]}

    async def upload_file(self, principal: Principal, *, path: str, sha256: str,
                          byte_size: int, media_type: str, filename: str | None,
                          purpose: str) -> JSON:
        if purpose not in {"user_data", "assistants", "vision"}:
            raise ResponsesError(400, "invalid_purpose",
                                 "purpose must be user_data, assistants or vision",
                                 param="purpose")
        try:
            row = await self.sdk._store_upload(
                principal.id, media_type=media_type, filename=filename,
                purpose=purpose, path=path, sha256=sha256, byte_size=byte_size)
        except ValueError as exc:
            raise ResponsesError(413, "file_too_large", str(exc), param="file") from None
        except ConfigurationError as exc:
            raise ResponsesError(503, "storage_unavailable", str(exc)) from None
        return self.file_object(row)

    async def get_file(self, principal: Principal, file_id: str) -> JSON:
        try:
            row = await self.sdk._get_file(principal.id, file_id)
        except ValueError:
            raise ResponsesError(404, "file_not_found", "The file was not found.") from None
        return self.file_object(row)

    async def list_files(self, principal: Principal, *, limit: int = 20,
                         after: str | None = None, order: str = "desc") -> JSON:
        try:
            rows = await self.sdk._list_files(
                principal.id, limit=limit + 1, after=after, order=order)
        except ValueError:
            raise ResponsesError(400, "invalid_cursor", "Invalid cursor") from None
        has_more = len(rows) > limit
        rows = rows[:limit]
        data = [self.file_object(row) for row in rows]
        return {"object": "list", "data": data,
                "first_id": data[0]["id"] if data else None,
                "last_id": data[-1]["id"] if data else None,
                "has_more": has_more}

    async def file_content(self, principal: Principal, file_id: str):
        """The file row and a bounded async stream of its bytes.

        Integrity is established at upload (a hash while spooling, plus the store's
        checksum); a streamed download is not re-hashed, because the response body
        cannot be recalled after bytes have been sent. The declared
        ``Content-Length`` is the stored size, so a truncated object is detectable by
        the client.
        """
        try:
            row = await self.sdk._get_file(principal.id, file_id)
        except ValueError:
            raise ResponsesError(404, "file_not_found", "The file was not found.") from None
        return row, self.sdk.attachment_store.iter_bytes(row["key"])

    # -- conversations ---------------------------------------------------------- #
    def _validate_metadata(self, value: Any) -> JSON:
        metadata = value or {}
        if (not isinstance(metadata, dict)
                or len(metadata) > self.config.max_metadata_items
                or any(not isinstance(k, str) or not 1 <= len(k) <= 64
                       or not isinstance(v, str) or len(v) > 512
                       for k, v in metadata.items())):
            raise ResponsesError(
                400, "invalid_metadata",
                f"'metadata' must hold at most {self.config.max_metadata_items} string "
                "pairs (keys up to 64 characters, values up to 512).", param="metadata")
        return metadata

    async def _owned_conversation(self, principal: Principal, conversation_id: str) -> JSON:
        try:
            row = await self.sdk.store.conversation(conversation_id)
        except (KeyError, ConfigurationError):
            raise ResponsesError(404, "conversation_not_found",
                                 "The conversation was not found.") from None
        if row["owner_id"] != principal.id:
            raise ResponsesError(404, "conversation_not_found",
                                 "The conversation was not found.")
        return row

    @staticmethod
    def conversation_object(row: JSON) -> JSON:
        result: JSON = {
            "id": row["id"], "object": "conversation",
            "created_at": int(row["created_at"]),
            "metadata": dict(row.get("metadata") or {}),
        }
        if row.get("parent_id"):
            result["parent_id"] = row["parent_id"]
            result["parent_until"] = int(row.get("parent_until") or 0)
        return result

    async def create_conversation(self, principal: Principal, body: Any) -> JSON:
        if not isinstance(body, dict):
            raise ResponsesError(400, "invalid_request", "The body must be a JSON object")
        for name in body:
            if name not in {"metadata", "items"}:
                raise ResponsesError(400, "unknown_parameter",
                                     f"Unknown parameter: '{name}'.", param=name)
        if body.get("items"):
            raise ResponsesError(400, "unsupported_parameter",
                                 "Supplying items at creation is not supported.",
                                 param="items")
        metadata = self._validate_metadata(body.get("metadata"))
        identifier = "conv_" + uuid4().hex
        created = await self.sdk.as_owner(principal.id).create_conversation(
            identifier, identity=principal.identity)
        async with self._access(principal.id, identifier, created["archive_namespace"]):
            row = await self.sdk.store.set_conversation_metadata(identifier, metadata or None)
            return self.conversation_object(row)

    @_conversation_access
    async def get_conversation(self, principal: Principal, conversation_id: str) -> JSON:
        return self.conversation_object(
            await self._owned_conversation(principal, conversation_id))

    @_conversation_access
    async def update_conversation(self, principal: Principal, conversation_id: str,
                                  body: Any) -> JSON:
        await self._owned_conversation(principal, conversation_id)
        if not isinstance(body, dict):
            raise ResponsesError(400, "invalid_request", "The body must be a JSON object")
        for name in body:
            if name != "metadata":
                raise ResponsesError(400, "unknown_parameter",
                                     f"Unknown parameter: '{name}'.", param=name)
        metadata = self._validate_metadata(body.get("metadata"))
        row = await self.sdk.store.set_conversation_metadata(
            conversation_id, metadata or None)
        return self.conversation_object(row)

    async def list_conversations(self, principal: Principal, *, limit: int = 20,
                                 after: str | None = None) -> JSON:
        try:
            rows = await self.sdk.store.list_conversations(
                principal.id, max(1, min(limit, 100)) + 1, after)
        except UnknownConversation:
            raise ResponsesError(400, "invalid_cursor", "Invalid cursor") from None
        has_more = len(rows) > limit
        rows = rows[:limit]
        return {"object": "list", "data": [self.conversation_object(row) for row in rows],
                "first_id": rows[0]["id"] if rows else None,
                "last_id": rows[-1]["id"] if rows else None,
                "has_more": has_more}

    @staticmethod
    def _item_id(conversation_id: str, message_id: int, ordinal: int) -> str:
        raw = f"{conversation_id}\0{message_id}\0{ordinal}".encode()
        return "itm_" + base64.urlsafe_b64encode(raw).decode().rstrip("=")

    def _decode_item_id(self, value: str, conversation_id: str) -> tuple[int, int]:
        try:
            raw = base64.urlsafe_b64decode(value[len("itm_"):] + "===").decode()
            owner, message_id, ordinal = raw.split("\0")
            if owner != conversation_id:
                raise ValueError
            return int(message_id), int(ordinal)
        except Exception:
            raise ResponsesError(400, "invalid_cursor", "Invalid item cursor") from None

    async def _message_items(self, conversation_id: str, message: Any,
                             files: dict[str, JSON]) -> list[JSON]:
        items: list[JSON] = []
        identifier = self._item_id
        if message.role == "user":
            content: list[JSON] = []
            if message.content:
                content.append({"type": "input_text", "text": message.content})
            for file_id in message.attachments:
                row = files.get(file_id)
                if row is None:
                    continue
                kind = row["kind"]
                content.append({
                    "type": "input_image" if kind == "image" else "input_file",
                    "file_id": file_id,
                    "filename": row.get("filename"),
                })
            items.append({"id": identifier(conversation_id, message.id, 0),
                          "type": "message", "status": "completed", "role": "user",
                          "content": content, "_mid": message.id, "_ord": 0})
        elif message.role == "assistant":
            ordinal = 0
            if message.content:
                items.append({
                    "id": identifier(conversation_id, message.id, ordinal),
                    "type": "message", "status": "completed", "role": "assistant",
                    "content": [{"type": "output_text", "text": message.content,
                                 "annotations": []}],
                    "_mid": message.id, "_ord": ordinal})
                ordinal += 1
            for call in message.tool_calls:
                function = call.get("function") or {}
                items.append({
                    "id": identifier(conversation_id, message.id, ordinal),
                    "type": "function_call", "status": "completed",
                    "call_id": call.get("id"), "name": function.get("name"),
                    "arguments": function.get("arguments"),
                    "_mid": message.id, "_ord": ordinal})
                ordinal += 1
        elif message.role == "tool":
            items.append({
                "id": identifier(conversation_id, message.id, 0),
                "type": "function_call_output", "status": "completed",
                "call_id": message.tool_call_id, "output": message.content,
                "_mid": message.id, "_ord": 0})
        return items

    async def _items_for_range(self, conversation_id: str, start: int, end: int,
                               lineage: list[str]) -> list[JSON]:
        messages = await self.sdk.store.read_messages(conversation_id, start, end)
        identifiers = [fid for message in messages for fid in message.attachments]
        rows = await self.sdk.store.attachments_for(
            conversation_id, identifiers, lineage) if identifiers else []
        files = {row["id"]: row for row in rows}
        items: list[JSON] = []
        for message in messages:
            items.extend(await self._message_items(conversation_id, message, files))
        return items

    @_conversation_access
    async def conversation_items(self, principal: Principal, conversation_id: str, *,
                                 limit: int = 20, after: str | None = None,
                                 order: str = "desc") -> JSON:
        conversation = await self._owned_conversation(principal, conversation_id)
        last = int(conversation["last_position"])
        cursor = self._decode_item_id(after, conversation_id) if after else None
        lineage = await self.sdk.store.lineage_ids(conversation_id)
        collected: list[JSON] = []
        batch = 100
        first = True
        if order == "desc":
            message_id = cursor[0] if cursor else last
            while message_id >= 1 and len(collected) < limit + 1:
                start = max(1, message_id - batch + 1)
                items = await self._items_for_range(conversation_id, start, message_id, lineage)
                for item in reversed(items):
                    if first and cursor is not None and (
                            item["_mid"], item["_ord"]) >= cursor:
                        continue
                    collected.append(item)
                    if len(collected) >= limit + 1:
                        break
                first = False
                message_id = start - 1
        else:
            message_id = cursor[0] if cursor else 1
            while message_id <= last and len(collected) < limit + 1:
                end = min(last, message_id + batch - 1)
                items = await self._items_for_range(conversation_id, message_id, end, lineage)
                for item in items:
                    if first and cursor is not None and (
                            item["_mid"], item["_ord"]) <= cursor:
                        continue
                    collected.append(item)
                    if len(collected) >= limit + 1:
                        break
                first = False
                message_id = end + 1
        has_more = len(collected) > limit
        data = []
        for item in collected[:limit]:
            item = dict(item)
            item.pop("_mid", None)
            item.pop("_ord", None)
            data.append(item)
        return {"object": "list", "data": data,
                "first_id": data[0]["id"] if data else None,
                "last_id": data[-1]["id"] if data else None,
                "has_more": has_more}

    @_conversation_access
    async def get_conversation_item(self, principal: Principal, conversation_id: str,
                                    item_id: str) -> JSON:
        await self._owned_conversation(principal, conversation_id)
        message_id, ordinal = self._decode_item_id(item_id, conversation_id)
        lineage = await self.sdk.store.lineage_ids(conversation_id)
        items = await self._items_for_range(
            conversation_id, message_id, message_id, lineage)
        for item in items:
            if item["_ord"] == ordinal:
                item = dict(item)
                item.pop("_mid", None)
                item.pop("_ord", None)
                return item
        raise ResponsesError(404, "item_not_found", "The item was not found.")

    @_response_access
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
            if row["run_id"]:
                await self.sdk.as_owner(principal.id).cancel(row["conversation_id"],
                    reason="response cancelled", run_id=row["run_id"])
            else:
                self._launch(row["id"])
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
        try:
            row = await self._row(response_id)
            async with self._access(row["principal_id"], row["conversation_id"], row["_generation"]):
                await self._drive_owned(response_id, row)
        except ResponsesError as exc:
            if exc.status != 404:
                raise

    async def _drive_owned(self, response_id: str, row: JSON) -> None:
        repo = self.sdk.store.responses
        if row["status"] in TERMINAL_RESPONSE_STATES:
            return
        updated = await repo.update(response_id, status="in_progress", only_if=("queued", "in_progress"))
        if updated is None:
            return
        row = updated
        try:
            while row["run_id"] is None:
                if row["cancel_requested"]:
                    settled = await repo.cancel_staged(response_id)
                    if settled is None or settled["status"] in TERMINAL_RESPONSE_STATES:
                        return
                    row = settled
                    if row["run_id"] is not None:
                        break
                existing = await self.sdk.store.call(partial(_find_run, row=row), write=False)
                if existing is not None:
                    await repo.update(response_id, run_id=existing["id"])
                elif row.get("input_files") is None:
                    await self._fail(response_id, "input_acceptance_unknown",
                        "This pre-upgrade request has no durable attachment inventory; submit a new request.")
                    return
                else:
                    try:
                        run = await self.sdk.as_owner(row["principal_id"]).enqueue(
                            row["conversation_id"], row["input_text"], request_id=row["id"], correlation_id=row["id"],
                            attachments=[FileRef(fid) for fid in row["input_files"]])
                        await repo.update(response_id, run_id=run.run_id)
                    except ConversationBusy:
                        await asyncio.sleep(self.config.busy_retry_seconds)
                row = await self._row(response_id)
                if row["status"] in TERMINAL_RESPONSE_STATES:
                    return
            if row["cancel_requested"]:
                await self.sdk.as_owner(row["principal_id"]).cancel(row["conversation_id"],
                    reason="response cancelled", run_id=row["run_id"])
                await self._refresh(await self._row(response_id))
                return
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
                row = await self._refresh(await self._row(response_id))
                if row["status"] in TERMINAL_RESPONSE_STATES:
                    return None
                # _access carries authenticated owner/profile/generation through the
                # private runner; expected_run_id is checked under its run lease.
                return await self.sdk._resume(conversation_id, expected_run_id=row["run_id"])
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
            run = await self.sdk.store.call(partial(_find_run, row=row), write=False)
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
                last_message_id=run.get("final_message_id"),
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
            result = await self.sdk.as_owner(row["principal_id"]).get_run_result(row["conversation_id"], run["id"])
            text = result.content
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
            "conversation": {"id": row["conversation_id"]},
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


def content_disposition(filename: str | None, fallback: str) -> bytes:
    """RFC 6266 ``attachment`` header with a UTF-8 name and an ASCII fallback."""
    from .attachments import clean_name

    name = clean_name(filename) or fallback
    ascii_name = name.encode("ascii", "replace").decode("ascii")
    ascii_name = ascii_name.replace("\\", "\\\\").replace('"', '\\"')
    encoded = quote(name, safe="")
    value = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"
    return value.encode("latin-1", "replace")


async def parse_multipart_file(receive: Receive, content_type: str, max_bytes: int
                               ) -> tuple[str, str | None, str, str, int, str]:
    """Stream a ``multipart/form-data`` upload to a temporary file.

    The whole body is never buffered. Exactly one ``file`` part is accepted; a second
    is refused. Non-file fields, header lines and the total body are bounded. The size
    limit is enforced while reading and a crossed limit is reported as soon as it
    happens. Cleanup runs in ``finally``, including on cancellation, so no temporary
    file is left behind. Returns
    ``(temporary_path, filename, media_type, sha256, byte_size, purpose)``.
    """
    from urllib.parse import unquote

    from python_multipart.multipart import MultipartParser, parse_options_header

    _, options = parse_options_header(content_type.encode("latin-1"))
    boundary = options.get(b"boundary")
    if not boundary:
        raise ResponsesError(400, "invalid_content_type",
                             "multipart/form-data with a boundary is required")
    header_cap = 8 * 1024
    field_cap = 256
    total_cap = max_bytes + 64 * 1024
    state: dict[str, Any] = {
        "headers": {}, "field": bytearray(), "value": bytearray(),
        "name": None, "file": None, "temporary": None, "hasher": hashlib.sha256(),
        "size": 0, "filename": None, "media_type": None, "purpose": bytearray(),
        "file_started": False, "multiple_files": False, "too_large": False,
        "header_too_large": False, "field_too_large": False, "keep": False, "ended": False,
    }

    def part_begin() -> None:
        state["headers"], state["field"], state["value"] = {}, bytearray(), bytearray()
        state["name"] = None

    def header_field(data: bytes, start: int, end: int) -> None:
        state["field"] += data[start:end]
        if len(state["field"]) > header_cap:
            state["header_too_large"] = True

    def header_value(data: bytes, start: int, end: int) -> None:
        state["value"] += data[start:end]
        if len(state["value"]) > header_cap:
            state["header_too_large"] = True

    def header_end() -> None:
        name = bytes(state["field"]).decode("latin-1").lower()
        state["headers"][name] = bytes(state["value"]).decode("latin-1")
        state["field"], state["value"] = bytearray(), bytearray()

    def decode_filename(raw: bytes) -> str:
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("latin-1")

    def headers_finished() -> None:
        disposition = state["headers"].get("content-disposition", "")
        _, options = parse_options_header(disposition.encode("latin-1"))
        name = options.get(b"name")
        state["name"] = name.decode("latin-1") if name else None
        if state["name"] != "file":
            return
        if state["file_started"]:
            state["multiple_files"] = True
            return
        state["file_started"] = True
        raw_filename = options.get(b"filename")
        state["filename"] = decode_filename(raw_filename) if raw_filename else None
        # RFC 5987: ``filename*=UTF-8''<percent-encoded>`` is authoritative.
        extended = re.search(r"filename\*\s*=\s*[Uu][Tt][Ff]-8''([^;]+)", disposition)
        if extended:
            try:
                state["filename"] = unquote(extended.group(1), encoding="utf-8")
            except (UnicodeDecodeError, ValueError):
                pass
        state["media_type"] = state["headers"].get(
            "content-type", "application/octet-stream").split(";", 1)[0].strip()
        fd, temporary = tempfile.mkstemp()
        state["temporary"] = temporary
        state["file"] = os.fdopen(fd, "wb")
        state["size"] = 0
        state["hasher"] = hashlib.sha256()

    def part_data(data: bytes, start: int, end: int) -> None:
        if state["name"] == "file":
            if state["too_large"] or state["multiple_files"] or state["file"] is None:
                return
            chunk = data[start:end]
            state["size"] += len(chunk)
            if state["size"] > max_bytes:
                state["too_large"] = True
                return
            state["hasher"].update(chunk)
            state["file"].write(chunk)
        elif state["name"] == "purpose":
            state["purpose"] += data[start:end]
            if len(state["purpose"]) > field_cap:
                state["field_too_large"] = True

    def part_end() -> None:
        if state["name"] == "file" and state["file"] is not None:
            state["file"].close()
            state["file"] = None
        state["name"] = None

    def end() -> None:
        state["ended"] = True

    parser = MultipartParser(boundary, {
        "on_part_begin": part_begin, "on_header_field": header_field,
        "on_header_value": header_value, "on_header_end": header_end,
        "on_headers_finished": headers_finished, "on_part_data": part_data,
        "on_part_end": part_end, "on_end": end,
    })

    def cleanup() -> None:
        if state["keep"]:
            return
        if state["file"] is not None:
            state["file"].close()
            state["file"] = None
        if state["temporary"] is not None:
            try:
                os.unlink(state["temporary"])
            except OSError:
                pass
            state["temporary"] = None

    total = 0
    try:
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                raise ResponsesError(400, "client_disconnected", "The client disconnected")
            chunk = message.get("body", b"")
            total += len(chunk)
            if total > total_cap:
                raise ResponsesError(413, "request_too_large",
                                     "The multipart body is too large")
            # Writes and hashing happen off the event loop. Callbacks inspect shared
            # state, but nothing else touches it while this thread runs.
            await blocking(parser.write, chunk)
            if state["multiple_files"]:
                raise ResponsesError(400, "multiple_files",
                                     "Exactly one 'file' part is accepted", param="file")
            if state["too_large"]:
                raise ResponsesError(
                    413, "file_too_large",
                    f"The file exceeds the {max_bytes}-byte per-file limit", param="file")
            if state["header_too_large"]:
                raise ResponsesError(400, "invalid_multipart", "A multipart header is too large")
            if state["field_too_large"]:
                raise ResponsesError(400, "invalid_field", "A multipart field is too large")
            if not message.get("more_body"):
                break
        await blocking(parser.finalize)
        if not state["ended"]:
            raise ResponsesError(400, "invalid_multipart", "The multipart body is incomplete")
        state["keep"] = True
    except ResponsesError:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise ResponsesError(400, "invalid_multipart",
                             "The multipart body could not be parsed") from exc
    finally:
        cleanup()
    if state["temporary"] is None:
        raise ResponsesError(400, "missing_file", "A 'file' part is required")
    purpose = bytes(state["purpose"]).decode("utf-8", "replace").strip() or "user_data"
    return (state["temporary"], state["filename"], state["media_type"],
            state["hasher"].hexdigest(), int(state["size"]), purpose)


def create_responses_app(service: ResponsesService, authenticator: Authenticator
                         ) -> Callable[[Scope, Receive, Send], Awaitable[None]]:
    """Build the ASGI application. Authentication is mandatory: there is no open mode."""
    config = service.config

    async def respond(send: Send, status: int, payload: Any,
                      headers: list[tuple[bytes, bytes]] | None = None) -> None:
        if hasattr(payload, "__aiter__"):
            await send({"type": "http.response.start", "status": status,
                        "headers": [(b"cache-control", b"no-store"), *(headers or [])]})
            async for chunk in payload:
                await send({"type": "http.response.body", "body": bytes(chunk),
                            "more_body": True})
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return
        if isinstance(payload, (bytes, bytearray)):
            body = bytes(payload)
            base = [(b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"), *(headers or [])]
        else:
            body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
            base = [(b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                    (b"cache-control", b"no-store"), *(headers or [])]
        await send({"type": "http.response.start", "status": status, "headers": base})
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

    async def handle(request: _Request, receive: Receive) -> tuple[int, JSON | bytes, list[tuple[bytes, bytes]]]:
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

        async def json_body() -> Any:
            content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
            if content_type != config.required_content_type:
                raise ResponsesError(
                    415, "unsupported_media_type",
                    f"Content-Type must be {config.required_content_type}")
            declared = request.headers.get("content-length")
            body = await read_body(
                receive, int(declared) if declared and declared.isdigit() else None)
            try:
                return json.loads(body)
            except (ValueError, UnicodeDecodeError):
                raise ResponsesError(400, "invalid_json", "The body is not valid JSON") from None

        if path == "/v1/conversations":
            if request.method == "POST":
                return 200, await service.create_conversation(principal, await json_body()), []
            if request.method == "GET":
                for name in request.query:
                    if name not in {"limit", "after"}:
                        raise ResponsesError(
                            400, "unknown_parameter",
                            f"Unknown query parameter: '{name[:40]}'.", param=name[:40])
                try:
                    limit = int(request.query.get("limit", ["20"])[0])
                except ValueError:
                    raise ResponsesError(400, "invalid_parameter",
                                         "limit must be an integer", param="limit") from None
                if not 1 <= limit <= 100:
                    raise ResponsesError(400, "invalid_parameter",
                                         "limit must be between 1 and 100", param="limit")
                after = request.query.get("after", [None])[0]
                return 200, await service.list_conversations(
                    principal, limit=limit, after=after), []
            return 405, ResponsesError(405, "method_not_allowed",
                                       "Use GET or POST for this endpoint").body(), [
                (b"allow", b"GET, POST")]
        if len(parts) == 4 and parts[:3] == ["", "v1", "conversations"]:
            if request.method == "GET":
                return 200, await service.get_conversation(principal, parts[3]), []
            if request.method == "POST":
                return 200, await service.update_conversation(
                    principal, parts[3], await json_body()), []
            return 405, ResponsesError(405, "method_not_allowed",
                                       "Use GET or POST for this endpoint").body(), [
                (b"allow", b"GET, POST")]
        if len(parts) == 5 and parts[:3] == ["", "v1", "conversations"] and parts[4] == "items":
            if request.method != "GET":
                return 405, ResponsesError(405, "method_not_allowed",
                                           "Use GET for this endpoint").body(), [
                    (b"allow", b"GET")]
            for name in request.query:
                if name not in {"limit", "after", "order"}:
                    raise ResponsesError(
                        400, "unknown_parameter",
                        f"Unknown query parameter: '{name[:40]}'.", param=name[:40])
            try:
                limit = int(request.query.get("limit", ["20"])[0])
            except ValueError:
                raise ResponsesError(400, "invalid_parameter",
                                     "limit must be an integer", param="limit") from None
            if not 1 <= limit <= 100:
                raise ResponsesError(400, "invalid_parameter",
                                     "limit must be between 1 and 100", param="limit")
            order = request.query.get("order", ["desc"])[0]
            if order not in {"asc", "desc"}:
                raise ResponsesError(400, "invalid_parameter",
                                     "order must be asc or desc", param="order")
            after = request.query.get("after", [None])[0]
            return 200, await service.conversation_items(
                principal, parts[3], limit=limit, after=after, order=order), []
        if len(parts) == 6 and parts[:3] == ["", "v1", "conversations"] and parts[4] == "items":
            if request.method != "GET":
                return 405, ResponsesError(405, "method_not_allowed",
                                           "Use GET for this endpoint").body(), [
                    (b"allow", b"GET")]
            return 200, await service.get_conversation_item(
                principal, parts[3], parts[5]), []
        if path == "/v1/files":
            if request.method == "POST":
                content_type = request.headers.get("content-type", "")
                if not content_type.lower().startswith("multipart/form-data"):
                    return 415, ResponsesError(
                        415, "unsupported_media_type",
                        "Content-Type must be multipart/form-data").body(), []
                temporary, filename, media_type, sha256, byte_size, purpose = \
                    await parse_multipart_file(
                        receive, content_type,
                        service.sdk.config.attachments.max_bytes_per_file)
                try:
                    payload = await service.upload_file(
                        principal, path=temporary, sha256=sha256, byte_size=byte_size,
                        media_type=media_type or "application/octet-stream",
                        filename=filename, purpose=purpose)
                finally:
                    try:
                        os.unlink(temporary)
                    except OSError:
                        pass
                return 200, payload, []
            if request.method == "GET":
                for name in request.query:
                    if name not in {"limit", "after", "order"}:
                        raise ResponsesError(
                            400, "unknown_parameter",
                            f"Unknown query parameter: '{name[:40]}'.", param=name[:40])
                try:
                    limit = int(request.query.get("limit", ["20"])[0])
                except ValueError:
                    raise ResponsesError(400, "invalid_parameter", "limit must be an integer",
                                         param="limit") from None
                if not 1 <= limit <= 100:
                    raise ResponsesError(400, "invalid_parameter",
                                         "limit must be between 1 and 100", param="limit")
                order = request.query.get("order", ["desc"])[0]
                if order not in {"asc", "desc"}:
                    raise ResponsesError(400, "invalid_parameter",
                                         "order must be asc or desc", param="order")
                after = request.query.get("after", [None])[0]
                return 200, await service.list_files(
                    principal, limit=limit, after=after, order=order), []
            return 405, ResponsesError(405, "method_not_allowed",
                                       "Use GET or POST for this endpoint").body(), [
                (b"allow", b"GET, POST")]
        if len(parts) == 4 and parts[:3] == ["", "v1", "files"]:
            if request.method != "GET":
                return 405, ResponsesError(405, "method_not_allowed",
                                           "Use GET for this endpoint").body(), [
                    (b"allow", b"GET")]
            return 200, await service.get_file(principal, parts[3]), []
        if len(parts) == 5 and parts[:3] == ["", "v1", "files"] and parts[4] == "content":
            if request.method != "GET":
                return 405, ResponsesError(405, "method_not_allowed",
                                           "Use GET for this endpoint").body(), [
                    (b"allow", b"GET")]
            row, stream = await service.file_content(principal, parts[3])
            headers = [
                (b"content-type", b"application/octet-stream"),
                (b"content-length", str(int(row["byte_size"])).encode()),
                (b"x-content-type-options", b"nosniff"),
                (b"content-disposition", content_disposition(row.get("filename"),
                                                             row["id"])),
            ]
            return 200, stream, headers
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
        except ArchiveUnavailable:
            await respond(send, 503, ResponsesError(
                503, "history_unavailable",
                "Stored history is temporarily unavailable.", error_type="server_error").body())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("responses_request_failed", extra={
                "operation": "responses", "error_type": type(exc).__name__})
            await respond(send, 500, ResponsesError(
                500, "server_error", "The server could not process the request.",
                error_type="server_error").body())

    return app
