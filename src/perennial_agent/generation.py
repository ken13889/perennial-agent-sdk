"""Application hooks and structured usage records around each chat-generation attempt.

Four different things are easy to conflate here, so they are named once:

* **Logical generation** — "the model's reply to the transcript ending at message N".
  Its identity (``logical_generation_id``) is stable across retries, because retrying
  does not advance the transcript.
* **Physical model attempt** — one call to the chat model, with its own
  ``generation_id``. An overflow-recovery retry, a resumed run after a failure, or a
  re-run after a rejected pre-hook is a *new* attempt of the same logical generation. A
  transport-level HTTP retry inside the provider adapter is invisible and not counted.
* **Committed generation output** — the assistant message that was persisted. Not every
  attempt commits (an overflow rejection or a crash before commit leaves none); the
  durable ``model.generation.completed`` event marks the ones that did.
* **Reportable usage** — what the provider said an attempt consumed. It is attached to
  the *attempt*, whether or not its output was committed, and is ``None`` (never
  invented) when the endpoint reports nothing. The local token count is a separate,
  explicitly labelled estimate.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from . import telemetry
from .admission import (
    AdmissionBusy,
    AdmissionLease,
    AdmissionMisconfigured,
    AdmissionOutcome,
    AdmissionRequest,
    AdmissionUnavailable,
    QueueCoordinator,
    normalized_endpoint,
    owner_tenant,
    queue_key_for,
)
from .async_utils import bounded
from .config import EndpointConfig
from .errors import (
    GenerationDeferred,
    GenerationHookError,
    ProtocolError,
    ProviderConnectionError,
    ProviderContextOverflow,
    ProviderError,
    ProviderRateLimited,
)
from .routing import EndpointRouter
from .types import JSON, ChatModel, Completion, GenerationScope, TokenCounter, current_generation
from .usage import token_types

logger = logging.getLogger("perennial_agent")


# Rejection capability belongs to an endpoint, never a conversation.
_SYNTHETIC_REJECTED: set[tuple[str, str, str]] = set()


def prepare_endpoint_messages(messages: list[JSON], *, notice: bool) -> tuple[list[JSON], str | None]:
    if notice:
        prepare_endpoint_messages(messages, notice=False)
    prepared: list[JSON] = []
    form = None
    index = 0
    while index < len(messages):
        message = messages[index]
        metadata = message.get("_sdk_delivery")
        if metadata is not None:
            form = "notice" if notice else "tool_call"
            count = len(message.get("tool_calls", []))
            outputs = messages[index + 1:index + 1 + count]
            if len(outputs) != count or any(not m.get("_sdk_delivery_output") for m in outputs):
                raise ProtocolError("Incomplete synthetic tool delivery")
            if notice:
                lines = [f'Background job {code} ({tool}) finished with state {state}. '
                         f'Read the result with background_jobs (action status, ids ["{code}"]).'
                         for code, tool, state in zip(metadata["job_codes"], metadata["tools"], metadata["states"], strict=True)]
                prepared.append({"role": "user", "content": "\n".join(lines)})
                index += count + 1
                continue
        prepared.append({k: copy.deepcopy(v) for k, v in message.items() if not k.startswith("_sdk_")})
        index += 1
    # Validate the complete tool round before a provider sees it. No fallback can
    # conceal an SDK protocol bug, including duplicated or out-of-order outputs.
    pending: set[str] = set()
    for message in prepared:
        if message.get("role") == "tool":
            identifier = message.get("tool_call_id")
            if identifier not in pending:
                raise ProtocolError("Tool output has no matching unanswered call")
            pending.remove(identifier)
        else:
            if pending:
                raise ProtocolError("Unanswered tool call before the next message")
            for call in message.get("tool_calls", []):
                identifier = call.get("id")
                if not identifier or identifier in pending:
                    raise ProtocolError("Tool call ID must be unique")
                pending.add(identifier)
    if pending:
        raise ProtocolError("Tool call has no matching output")
    return prepared, form


@dataclass(frozen=True, slots=True)
class GenerationRequest:
    """Detached request snapshot. IDs correlate hooks; estimates are not billed usage."""

    generation_id: str
    conversation_id: str
    run_id: str
    request_id: str | None
    kind: Literal["agent", "summary", "tool_result_summary"]
    started_at: datetime
    configured_model: str
    configured_endpoint: str
    adapter: str
    model_is_injected: bool
    messages: list[JSON]
    tools: list[JSON] | None
    max_output_tokens: int
    estimated_input_tokens: int
    step: int | None
    attempt: int
    provider_options: JSON = field(default_factory=dict)
    details: JSON = field(default_factory=dict)
    metadata: JSON = field(default_factory=dict)
    correlation_id: str | None = None
    owner_id: str | None = None
    # Metadata only: id, kind, media_type, byte_size. Never bytes or base64.
    attachments: list[JSON] = field(default_factory=list)
    # The vendor label of the selected endpoint; "" outside the platform.
    vendor: str = ""


def _count(value: object) -> int | None:
    """A provider-reported token count, or ``None`` — unknown is not zero."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _nested(usage: JSON, *path: str) -> object:
    current: object = usage
    for key in path:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


@dataclass(frozen=True, slots=True)
class UsageRecord:
    """Structured, idempotently identifiable usage for one physical model attempt.

    ``usage_id`` is derived from ``generation_id``: delivering the same record twice gives
    a consumer the same key to deduplicate on, while a retry is a different attempt with
    a different key. Token fields are provider-reported or ``None``;
    ``estimated_input_tokens`` is the local counter's estimate, never a billing figure.
    """

    usage_id: str
    generation_id: str
    logical_generation_id: str
    conversation_id: str
    run_id: str
    correlation_id: str | None
    kind: str
    purpose: str
    model: str
    endpoint: str
    response_model: str | None
    provider_response_id: str | None
    attempt: int
    step: int | None
    status: Literal["success", "failure", "cancelled"]
    model_invoked: bool
    error_type: str | None
    finish_reason: str | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    cached_tokens: int | None
    reasoning_tokens: int | None
    usage_source: Literal["provider", "unavailable"]
    estimated_input_tokens: int
    started_at: str
    finished_at: str
    elapsed_seconds: float
    model_elapsed_seconds: float | None
    vendor: str = ""
    key: str = ""
    service_tier: str = ""
    cache_write_tokens: int | None = None
    # Non-overlapping counts by token type (usage.token_types).
    token_types: JSON = field(default_factory=dict)

    def to_json(self) -> JSON:
        return {name: getattr(self, name) for name in self.__slots__}


def _iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def build_usage_record(request: GenerationRequest, *, completion: Completion | None,
                       error: BaseException | None, model_invoked: bool, finished_at: datetime,
                       elapsed: float, model_elapsed: float | None) -> UsageRecord:
    """Normalise whatever the endpoint reported; never fill in what it did not."""
    usage: JSON = completion.usage if completion is not None and isinstance(
        completion.usage, dict) else {}
    input_tokens = _count(usage.get("prompt_tokens", usage.get("input_tokens")))
    output_tokens = _count(usage.get("completion_tokens", usage.get("output_tokens")))
    total_tokens = _count(usage.get("total_tokens"))
    cached = _count(_nested(usage, "prompt_tokens_details", "cached_tokens"))
    if cached is None:
        cached = _count(_nested(usage, "input_tokens_details", "cached_tokens"))
    if cached is None:
        cached = _count(usage.get("cached_tokens"))
    reasoning = _count(_nested(usage, "completion_tokens_details", "reasoning_tokens"))
    if reasoning is None:
        reasoning = _count(_nested(usage, "output_tokens_details", "reasoning_tokens"))
    written = _count(_nested(usage, "prompt_tokens_details", "cache_write_tokens"))
    if written is None:
        written = _count(usage.get("cache_creation_input_tokens"))
    reported = any(value is not None for value in (input_tokens, output_tokens, total_tokens))
    details = request.details
    if request.kind == "summary":
        purpose = "recovery" if details.get("refine") else "summary"
        reply_to = details.get("through_message_id")
    elif request.kind == "tool_result_summary":
        purpose = "tool_result_summary"
        reply_to = details.get("result_id")
    else:
        purpose = "normal"
        reply_to = details.get("reply_to_message_id")
    logical = hashlib.sha256(
        f"{request.conversation_id}\0{request.run_id}\0{request.kind}\0{reply_to}".encode()
    ).hexdigest()[:32] if reply_to is not None else request.generation_id
    raw = completion.raw if completion is not None and isinstance(completion.raw, dict) else {}
    cancelled = isinstance(error, asyncio.CancelledError)
    return UsageRecord(
        usage_id="usage_" + hashlib.sha256(request.generation_id.encode()).hexdigest()[:32],
        generation_id=request.generation_id, logical_generation_id="lgen_" + logical
        if reply_to is not None else logical,
        conversation_id=request.conversation_id, run_id=request.run_id,
        correlation_id=request.correlation_id, kind=request.kind, purpose=purpose,
        model=request.configured_model, endpoint=request.configured_endpoint,
        response_model=raw.get("model") if isinstance(raw.get("model"), str) else None,
        provider_response_id=raw.get("id") if isinstance(raw.get("id"), str) else None,
        attempt=request.attempt, step=request.step,
        status="success" if error is None else ("cancelled" if cancelled else "failure"),
        model_invoked=model_invoked,
        error_type=None if error is None else type(error).__name__,
        finish_reason=completion.finish_reason if completion is not None else None,
        input_tokens=input_tokens, output_tokens=output_tokens, total_tokens=total_tokens,
        cached_tokens=cached, reasoning_tokens=reasoning,
        usage_source="provider" if reported else "unavailable",
        estimated_input_tokens=request.estimated_input_tokens,
        started_at=_iso(request.started_at), finished_at=_iso(finished_at),
        elapsed_seconds=elapsed, model_elapsed_seconds=model_elapsed,
        vendor=request.vendor, key=completion.key if completion is not None else "",
        service_tier=tier[:32] if isinstance(tier := raw.get("service_tier"), str) else "",
        cache_write_tokens=written, token_types=token_types(usage))


@dataclass(frozen=True, slots=True)
class GenerationSuccess:
    """A model returned a completion, before transcript/summary validation or commit."""

    request: GenerationRequest
    completion: Completion
    finished_at: datetime
    elapsed_seconds: float
    model_elapsed_seconds: float
    usage: UsageRecord | None = None


@dataclass(frozen=True, slots=True)
class GenerationFailure:
    """A rejected pre-hook, model exception, or cancellation; usage may be unknown."""

    request: GenerationRequest
    error: BaseException
    phase: Literal["before_generation", "model"]
    model_invoked: bool
    cancelled: bool
    finished_at: datetime
    elapsed_seconds: float
    model_elapsed_seconds: float | None
    usage: UsageRecord | None = None


BeforeGeneration = Callable[[GenerationRequest], Awaitable[JSON | None]]
AfterGenerationSuccess = Callable[[GenerationSuccess], Awaitable[None]]
AfterGenerationFailure = Callable[[GenerationFailure], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class GenerationHooks:
    """Async hooks, with bounded waiting and application-owned delivery/deduplication.

    A pre-hook may reject by raising, or return metadata for its outcome hook. Post-hook
    failures are logged and never turn a received completion into a generation retry.
    """

    before_generation: BeforeGeneration | None = None
    after_generation_success: AfterGenerationSuccess | None = None
    after_generation_failure: AfterGenerationFailure | None = None
    timeout_seconds: float = 5.0
    metadata: JSON = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not math.isfinite(self.timeout_seconds) or self.timeout_seconds <= 0:
            raise ValueError("Generation hook timeout must be finite and positive")
        for hook in (self.before_generation, self.after_generation_success,
                     self.after_generation_failure):
            if hook is not None and not callable(hook):
                raise TypeError("Generation hooks must be async callables")


UsageSink = Callable[[UsageRecord], Awaitable[None]]


class GenerationLifecycle:
    """Shared by the agent and compactor; never owns or closes the model.

    ``usage_sink`` receives one :class:`UsageRecord` per physical attempt, independent of
    whether application hooks are configured. The SDK points it at the durable event log.
    """

    def __init__(self, model: ChatModel, counter: TokenCounter, endpoint: EndpointConfig,
                 hooks: GenerationHooks | None, *, model_is_injected: bool,
                 usage_sink: UsageSink | None = None, admission: QueueCoordinator | None = None,
                 rate_limit_requeues: int = 3, gate_retry_max_seconds: float = 300,
                 router: EndpointRouter, fair_by_owner: bool = True,
                 admission_namespace: str = "perennial:admission") -> None:
        self.delivery_event: Callable[..., Awaitable[object]] | None = None
        self.model, self.counter, self.endpoint = model, counter, endpoint
        self.hooks, self.model_is_injected = hooks, model_is_injected
        self.usage_sink = usage_sink
        self.admission = admission
        self.router = router
        self.rate_limit_requeues = rate_limit_requeues
        self.gate_retry_max_seconds = gate_retry_max_seconds
        self.fair_by_owner = fair_by_owner
        self.admission_namespace = admission_namespace

    @telemetry.traced('agent.generation', fields=('conversation_id', 'run_id', 'request_id', 'generation_id', 'correlation_id', 'kind', 'attempt'))
    async def complete(self, messages: list[JSON], *, tools: list[JSON] | None,
                       max_output_tokens: int, conversation_id: str, run_id: str,
                       request_id: str | None, kind: Literal["agent", "summary", "tool_result_summary"],
                       generation_id: str | None = None, step: int | None = None,
                       attempt: int = 1, details: JSON | None = None,
                       correlation_id: str | None = None,
                       estimated_input_tokens: int | None = None, owner_id: str | None = None,
                       hook_messages: list[JSON] | None = None,
                       attachments: list[JSON] | None = None) -> Completion:
        messages, tools = copy.deepcopy(messages), copy.deepcopy(tools)
        hooks = self.hooks
        sink = self.usage_sink
        endpoint_config = self.router.endpoints[self.router.index]
        model = self.router.models[self.router.index]
        endpoint_key = (endpoint_config.base_url, endpoint_config.model, endpoint_config.api_style)
        # Claude Code keeps its own session: it cannot accept an assistant tool call it
        # did not make, so background deliveries always reach it as a text notice.
        notice = (endpoint_config.synthetic_tool_calls == "never"
                  or endpoint_config.api_style == "claude_code"
                  or (endpoint_config.synthetic_tool_calls == "auto"
                      and endpoint_key in _SYNTHETIC_REJECTED))
        original_messages = messages
        messages, delivery_form = prepare_endpoint_messages(messages, notice=notice)
        prepared_hooks = (prepare_endpoint_messages(hook_messages, notice=notice)[0]
                          if hook_messages is not None else messages)
        if hooks is None and sink is None and self.admission is None:
            return await self._complete_endpoint(model, original_messages, messages, tools,
                max_output_tokens, kind, delivery_form, endpoint_config, endpoint_key,
                conversation_id, run_id)
        started = time.monotonic()
        request = GenerationRequest(
            generation_id or str(uuid4()), conversation_id, run_id, request_id, kind,
            datetime.now(UTC), endpoint_config.model,
            normalized_endpoint(endpoint_config.base_url),
            f"{type(model).__module__}.{type(model).__qualname__}",
            self.model_is_injected and self.router.index == 0,
            copy.deepcopy(prepared_hooks)
            if hooks is not None else [],
            copy.deepcopy(tools) if hooks is not None else None,
            max_output_tokens,
            estimated_input_tokens if estimated_input_tokens is not None
            else self.counter.count(prepare_endpoint_messages(original_messages, notice=False)[0], copy.deepcopy(tools)), step, attempt,
            {"extra_body": copy.deepcopy(endpoint_config.extra_body),
             "timeout_seconds": endpoint_config.timeout_seconds,
             "transport_retries": endpoint_config.retries,
             "retry_ambiguous_transport": endpoint_config.retry_ambiguous_transport},
            copy.deepcopy(details or {}),
            copy.deepcopy(hooks.metadata) if hooks is not None else {}, correlation_id, owner_id=owner_id,
            vendor=self.router.vendor_names[self.router.index],
            attachments=copy.deepcopy(attachments or []))
        phase: Literal["before_generation", "model"] = "before_generation"
        model_started: float | None = None
        try:
            if hooks is not None and hooks.before_generation is not None:
                try:
                    metadata = await bounded(hooks.before_generation(copy.deepcopy(request)),
                                             hooks.timeout_seconds)
                    if metadata is not None:
                        if not isinstance(metadata, dict):
                            raise TypeError("Pre-generation hook must return a dict or None")
                        request = replace(request, metadata={**request.metadata,
                                                            **copy.deepcopy(metadata)})
                except GenerationDeferred as exc:
                    exc.generation_id = request.generation_id
                    raise
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    raise GenerationHookError(request.generation_id) from exc
            for requeue in range(self.rate_limit_requeues + 1):
                lease: AdmissionLease | None = None
                try:
                    if self.admission is not None:
                        tenant = (owner_tenant(self.admission_namespace, owner_id)
                                  if self.fair_by_owner else None)
                        lease = await self.admission.acquire(AdmissionRequest(
                            queue_key_for(endpoint_config), request.estimated_input_tokens + max_output_tokens,
                            requeue > 0, request.generation_id, tenant=tenant), request)
                    phase = "model"
                    model_started = time.monotonic()
                    response = await self._complete_endpoint(model, original_messages, messages, tools,
                        max_output_tokens, kind, delivery_form, endpoint_config, endpoint_key,
                        conversation_id, run_id)
                    if response.raw.get("delivery_form") == "notice" and delivery_form == "tool_call":
                        request = replace(request, messages=prepare_endpoint_messages(
                            hook_messages if hook_messages is not None else original_messages, notice=True)[0])
                except AdmissionBusy as exc:
                    raise GenerationDeferred("provider_busy", min(self.gate_retry_max_seconds,
                        max(0, exc.eta_seconds))) from None
                except AdmissionMisconfigured:
                    raise GenerationDeferred("admission_misconfigured") from None
                except AdmissionUnavailable:
                    raise GenerationDeferred("admission_unavailable") from None
                except ProviderRateLimited as exc:
                    model_started = None
                    if lease is not None:
                        await self._complete_admission(lease, AdmissionOutcome("rate_limited",
                            retry_after_seconds=exc.retry_after_seconds))
                    if self.admission is None:
                        raise
                    if requeue >= self.rate_limit_requeues:
                        raise GenerationDeferred("provider_rate_limited") from None
                    continue
                except asyncio.CancelledError:
                    if lease is not None:
                        await self._complete_admission(lease, AdmissionOutcome("released"))
                    raise
                except BaseException:
                    if lease is not None:
                        await self._complete_admission(lease, AdmissionOutcome("error"))
                    raise
                else:
                    if lease is not None:
                        reported_usage = response.usage if isinstance(response.usage, dict) else {}
                        await self._complete_admission(lease, AdmissionOutcome("success",
                            total_tokens=_count(reported_usage.get("total_tokens")),
                            output_tokens=_count(reported_usage.get("completion_tokens", reported_usage.get("output_tokens"))),
                            elapsed_seconds=time.monotonic() - model_started))
                    break
        except BaseException as exc:
            if isinstance(exc, (GenerationDeferred, ProviderError)):
                exc.generation_id = request.generation_id
            if isinstance(exc, ProviderConnectionError):
                model_started = None
            finished = time.monotonic()
            usage = build_usage_record(
                request, completion=None, error=exc, model_invoked=model_started is not None,
                finished_at=datetime.now(UTC), elapsed=finished - started,
                model_elapsed=finished - model_started if model_started is not None else None)
            await self._record_usage(usage)
            failure_hook = hooks.after_generation_failure if hooks is not None else None
            if failure_hook is not None:
                failure = GenerationFailure(copy.deepcopy(request), exc, phase,
                    model_started is not None, isinstance(exc, asyncio.CancelledError),
                    datetime.now(UTC), finished - started,
                    finished - model_started if model_started is not None else None, usage)
                await self._notify(lambda: failure_hook(failure), request,
                                   "after_generation_failure")
            raise
        assert model_started is not None
        finished = time.monotonic()
        usage = build_usage_record(
            request, completion=response, error=None, model_invoked=True,
            finished_at=datetime.now(UTC), elapsed=finished - started,
            model_elapsed=finished - model_started)
        await self._record_usage(usage)
        success_hook = hooks.after_generation_success if hooks is not None else None
        if success_hook is not None:
            success = GenerationSuccess(copy.deepcopy(request), copy.deepcopy(response),
                datetime.now(UTC), finished - started, finished - model_started, usage)
            await self._notify(lambda: success_hook(success), request,
                               "after_generation_success")
        return response

    async def _complete_endpoint(self, model: ChatModel, original: list[JSON], messages: list[JSON],
                                  tools: list[JSON] | None, max_output_tokens: int, kind: str,
                                  form: str | None, endpoint: EndpointConfig,
                                  key: tuple[str, str, str], conversation_id: str, run_id: str) -> Completion:
        scope = current_generation.set(GenerationScope(conversation_id, run_id, kind))  # type: ignore[arg-type]
        try:
            return await self._complete_scoped(model, original, messages, tools,
                max_output_tokens, kind, form, endpoint, key, conversation_id, run_id)
        finally:
            current_generation.reset(scope)

    async def _complete_scoped(self, model: ChatModel, original: list[JSON], messages: list[JSON],
                               tools: list[JSON] | None, max_output_tokens: int, kind: str,
                               form: str | None, endpoint: EndpointConfig,
                               key: tuple[str, str, str], conversation_id: str,
                               run_id: str) -> Completion:
        try:
            response = await model.complete(messages, tools=tools,
                max_output_tokens=max_output_tokens, summarizing=kind != "agent")
        except ProviderError as original_error:
            if (form != "tool_call" or endpoint.synthetic_tool_calls != "auto" or
                    isinstance(original_error, ProviderContextOverflow) or
                    original_error.status_code != 400 or
                    original_error.error_type not in {None, "invalid_request_error"}):
                raise
            retry, _ = prepare_endpoint_messages(original, notice=True)
            try:
                response = await model.complete(retry, tools=tools,
                    max_output_tokens=max_output_tokens, summarizing=kind != "agent")
            except asyncio.CancelledError:
                raise
            except Exception:
                raise original_error from None
            _SYNTHETIC_REJECTED.add(key)
            form = "notice"
            logger.warning("synthetic_tool_calls_rejected", extra={"model": endpoint.model})
            if self.delivery_event is not None:
                try:
                    await bounded(self.delivery_event(conversation_id, "model.endpoint.synthetic_tool_calls_rejected",
                        {"model": endpoint.model, "api_style": endpoint.api_style}, run_id),
                        self.hooks.timeout_seconds if self.hooks is not None else 5.0)
                except Exception as exc:
                    logger.warning("synthetic_delivery_event_failed", extra={"error_type": type(exc).__name__})
        if form:
            response = replace(response, raw={**response.raw, "delivery_form": form})
        return response

    @staticmethod
    async def _complete_admission(lease: AdmissionLease, outcome: AdmissionOutcome) -> None:
        # Feedback failure cannot turn an already generated completion into a retry.
        try:
            await lease.complete(outcome)
        except Exception as exc:
            logger.warning("admission_feedback_failed", extra={"error_type": type(exc).__name__})

    async def _record_usage(self, usage: UsageRecord) -> None:
        """Deliver the usage record. Its failure never changes the generation outcome."""
        telemetry.usage(usage)
        sink = self.usage_sink
        if sink is None:
            return
        await self._deliver(lambda: sink(usage), usage.conversation_id, usage.run_id,
                            usage.generation_id, "usage_sink")

    async def _notify(self, factory: Callable[[], Awaitable[None]], request: GenerationRequest,
                      operation: str) -> None:
        await self._deliver(factory, request.conversation_id, request.run_id,
                            request.generation_id, operation)

    async def _deliver(self, factory: Callable[[], Awaitable[None]], conversation_id: str,
                       run_id: str, generation_id: str, operation: str) -> None:
        timeout = self.hooks.timeout_seconds if self.hooks is not None else 5.0
        # Shield the selected outcome delivery from caller cancellation, but preserve
        # that cancellation after bounded cleanup. No second outcome is emitted.
        async def deliver() -> None:
            await bounded(factory(), timeout)

        task = asyncio.create_task(deliver())
        task.add_done_callback(lambda future: future.cancelled() or future.exception())
        deferred: asyncio.CancelledError | None = None
        deadline = asyncio.get_running_loop().time() + timeout
        while not task.done():
            try:
                await asyncio.wait({task}, timeout=max(0.0,
                    deadline - asyncio.get_running_loop().time()))
            except asyncio.CancelledError as exc:
                deferred = exc
            if asyncio.get_running_loop().time() >= deadline:
                break
        if task.done() and not task.cancelled() and task.exception() is None:
            if deferred is not None:
                raise deferred
            return
        error_type = ("CancelledError" if task.cancelled() else
                      type(task.exception()).__name__ if task.done() else "HookTimeout")
        logger.warning("generation_hook_failed", extra={
            "operation": operation, "conversation_id": conversation_id,
            "run_id": run_id, "generation_id": generation_id,
            "error_type": error_type})
        if deferred is not None:
            raise deferred
